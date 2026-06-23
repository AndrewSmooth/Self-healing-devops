"""Прямой доступ к DeepSeek API (не через AITunnel).

Зачем отдельный класс при наличии AITunnelProvider:
- AITunnel оказался нестабильным для DeepSeek V4-Pro (систематические
  таймауты при контексте 40k+ токенов). Прямой api.deepseek.com работает
  без посредников.
- DeepSeek биллит в USD, AITunnel — в рублях. Разные валюты в отчёте.
- У прямого API нет специфики "пустого body при 504" — поэтому retry-логика
  тут проще.

DeepSeek API доступен из РФ напрямую (api.deepseek.com открывается с
российских IP), оплата возможна через USDT, иностранные карты или
российские карты на некоторых reseller-сервисах.

Документация: https://api-docs.deepseek.com/
"""
from __future__ import annotations

import asyncio
import json

from openai import APIError, APIStatusError, APITimeoutError, AsyncOpenAI

from app.config import get_settings
from app.llm.base import FilePatch, FixRequest, FixResponse, LLMProvider
from app.llm.prompts import PROPOSE_PATCHES_TOOL, SYSTEM_PROMPT, build_user_content

# Тарифы DeepSeek в долларах США за 1 000 000 токенов (срез июнь 2026).
# Источник: https://api-docs.deepseek.com/quick_start/pricing
# Cache hit на input стоит в ~50 раз меньше cache miss — у нас retry
# отправляют почти тот же контекст, поэтому реальная цена ближе к hit.
_PRICING_USD: dict[str, dict[str, float]] = {
    "deepseek-v4-pro":   {"input": 0.435, "output": 0.87},
    "deepseek-v4-flash": {"input": 0.14,  "output": 0.28},
}

_TOOL_NAME = PROPOSE_PATCHES_TOOL["name"]
_HARD_TIMEOUT_SEC = 120  # прямой API стабильнее AITunnel, можно дать больше


class DeepSeekProvider(LLMProvider):
    """Прямой клиент DeepSeek API. Параметризуется именем модели и таймаутом.

    Args:
        model_id: точный идентификатор модели DeepSeek (например, "deepseek-v4-pro").
        provider_name: короткое имя в отчётах (например, "deepseek-direct-pro").
        hard_timeout: жёсткий таймаут на один HTTP-запрос в секундах.
            Дефолт 120с подходит для V4-Flash; для V4-Pro в thinking mode
            нужно 240с (передаётся из get_provider).
        disable_thinking: для V4-Flash имеет смысл отключить thinking-mode
            (он включён по умолчанию, ответ занимает 3-5 минут). Для V4-Pro
            отключить нельзя — thinking встроен в саму модель.
    """

    def __init__(
        self,
        model_id: str,
        provider_name: str,
        *,
        hard_timeout: float = 240.0,
        disable_thinking: bool = False,
    ) -> None:
        settings = get_settings()
        if not settings.deepseek_api_key:
            raise RuntimeError("DEEPSEEK_API_KEY is not set")
        self.model = model_id
        self.name = provider_name
        self._hard_timeout = hard_timeout
        self._disable_thinking = disable_thinking
        self._client = AsyncOpenAI(
            api_key=settings.deepseek_api_key,
            base_url=settings.deepseek_base_url,
            timeout=hard_timeout,
        )

    async def propose_fix(self, request: FixRequest) -> FixResponse:
        user_text = build_user_content(
            error_category=request.error_category,
            error_log=request.error_log,
            project_tree=request.project_tree,
            pom_xml=request.pom_xml,
            files=[(f.path, f.content) for f in request.files],
            extra_context=request.extra_context,
            previous_attempts=request.previous_attempts,
        )

        tool_schema = {
            "type": "function",
            "function": {
                "name": _TOOL_NAME,
                "description": PROPOSE_PATCHES_TOOL["description"],
                "parameters": PROPOSE_PATCHES_TOOL["input_schema"],
            },
        }

        # extra_body нужен для нестандартных параметров DeepSeek
        # (в openai SDK напрямую не поддерживается, кладётся в body запроса).
        # Для V4-Flash отключаем thinking — иначе модель тратит 3-5 минут
        # на reasoning chain даже на простых задачах.
        extra_body: dict = {}
        if self._disable_thinking:
            extra_body["thinking"] = {"type": "disabled"}

        # tool_choice выбор: если thinking отключён (V4-Flash) — можно
        # ставить "required" (модель обязана вызвать tool). Если включён
        # (V4-Pro) — только "auto", иначе DeepSeek возвращает 400.
        tool_choice = "required" if self._disable_thinking else "auto"

        response = await _create_with_retry(
            client=self._client,
            hard_timeout=self._hard_timeout,
            model=self.model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_text},
            ],
            tools=[tool_schema],
            tool_choice=tool_choice,
            max_tokens=16000,
            extra_body=extra_body,
        )

        usage = getattr(response, "usage", None)
        in_tok = (getattr(usage, "prompt_tokens", 0) or 0) if usage else 0
        out_tok = (getattr(usage, "completion_tokens", 0) or 0) if usage else 0
        cost_usd = _compute_cost_usd(self.model, in_tok, out_tok)

        try:
            tool_input = _extract_tool_input(response)
        except Exception as e:
            return FixResponse(
                patches=[],
                rationale=f"PARSE_ERROR: {e}",
                input_tokens=in_tok,
                output_tokens=out_tok,
                cost_usd=cost_usd,
                cost_rub=0.0,
                model=self.model,
            )

        patches = [
            FilePatch(
                path=p["path"],
                new_content=p["new_content"],
                rationale=p.get("rationale", ""),
            )
            for p in tool_input.get("patches", [])
        ]

        return FixResponse(
            patches=patches,
            rationale=tool_input.get("rationale", ""),
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=cost_usd,
            cost_rub=0.0,
            model=self.model,
        )


async def _create_with_retry(
    *,
    client: AsyncOpenAI,
    hard_timeout: float,
    max_retries: int = 1,
    **kwargs,
):
    """Один retry для транзитных 5xx/таймаутов. У DeepSeek прямого API почти
    не бывает пустых ответов в body, поэтому проверка choices упрощена."""
    delay = 2.0
    last_err: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            response = await asyncio.wait_for(
                client.chat.completions.create(**kwargs),
                timeout=hard_timeout,
            )
        except asyncio.TimeoutError as e:
            last_err = RuntimeError(
                f"DeepSeek hard timeout after {hard_timeout:.0f}s (попытка {attempt + 1})"
            )
            if attempt >= max_retries:
                raise last_err from e
            await asyncio.sleep(delay)
            continue
        except (APITimeoutError, APIStatusError, APIError) as e:
            last_err = e
            status = getattr(e, "status_code", None)
            if status in (401, 402, 403, 404):
                raise
            if attempt >= max_retries:
                raise
            await asyncio.sleep(delay)
            continue
        return response
    assert last_err is not None
    raise last_err


def _extract_tool_input(response) -> dict:  # noqa: ANN001
    choices = getattr(response, "choices", None) or []
    if not choices:
        raise RuntimeError(
            f"DeepSeek/{getattr(response, 'model', '?')}: пустой response.choices"
        )
    choice = choices[0]
    message = getattr(choice, "message", None)
    if message is None:
        raise RuntimeError(
            f"DeepSeek/{response.model}: choice без message. "
            f"finish_reason={getattr(choice, 'finish_reason', '?')}"
        )
    tool_calls = getattr(message, "tool_calls", None) or []
    for call in tool_calls:
        fn = getattr(call, "function", None)
        if fn is not None and fn.name == _TOOL_NAME:
            return _parse_arguments(fn.arguments or "{}")
    raise RuntimeError(
        f"DeepSeek/{response.model}: модель не вызвала {_TOOL_NAME}. "
        f"finish_reason={getattr(choice, 'finish_reason', '?')}"
    )


def _parse_arguments(raw: str) -> dict:
    """Та же логика что в AITunnelProvider — три уровня fallback."""
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e1:
        first_err = e1

    # Простая санация управляющих символов
    try:
        return json.loads(_escape_unescaped_newlines(raw))
    except json.JSONDecodeError:
        pass

    # Json-repair как агрессивный fallback
    try:
        from json_repair import repair_json
        repaired = repair_json(raw, return_objects=True)
        if isinstance(repaired, dict):
            return repaired
        if repaired:
            return {"patches": [], "rationale": str(repaired)[:500]}
    except Exception:  # noqa: BLE001
        pass

    pos = first_err.pos
    around = raw[max(0, pos - 80):pos + 80]
    raise RuntimeError(
        f"Не удалось распарсить JSON аргументы ({first_err.msg} @ char {pos}). "
        f"Контекст: ...{around!r}..."
    )


def _escape_unescaped_newlines(s: str) -> str:
    out: list[str] = []
    in_string = False
    escape = False
    for ch in s:
        if escape:
            out.append(ch)
            escape = False
            continue
        if ch == "\\":
            out.append(ch)
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            out.append(ch)
            continue
        if in_string and ch == "\n":
            out.append("\\n")
            continue
        if in_string and ch == "\r":
            out.append("\\r")
            continue
        if in_string and ch == "\t":
            out.append("\\t")
            continue
        out.append(ch)
    return "".join(out)


def _compute_cost_usd(model: str, in_tok: int, out_tok: int) -> float:
    p = _PRICING_USD.get(model)
    if p is None:
        return 0.0
    return (in_tok * p["input"] + out_tok * p["output"]) / 1_000_000
