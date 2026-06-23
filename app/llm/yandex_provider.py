"""Поставщик YandexGPT через REST API Yandex Cloud Foundation Models.

YandexGPT использует собственный формат запроса (не OpenAI-совместимый),
поэтому реализован отдельный клиент через httpx. Function calling
поддерживается с конца 2025 года; формат tool_call отличается от
OpenAI — мы конвертируем его в наш FilePatch.

Документация:
- Общее: https://yandex.cloud/ru/docs/foundation-models/
- Tools: https://yandex.cloud/ru/docs/foundation-models/operations/yandexgpt/function-call
- Тарифы: https://yandex.cloud/ru/docs/foundation-models/pricing

Аутентификация: API-ключ сервисного аккаунта (Api-Key, не IAM-токен —
у API-ключа нет срока действия, удобнее для batch-прогона).
"""
from __future__ import annotations

import json
from typing import Any

import httpx

from app.config import get_settings
from app.llm.base import FilePatch, FixRequest, FixResponse, LLMProvider
from app.llm.prompts import PROPOSE_PATCHES_TOOL, SYSTEM_PROMPT, build_user_content

# Тариф YandexGPT 5.1 Pro: ~0,40 ₽ за 1000 токенов и на вход, и на выход.
# Источник: yandex.cloud/ru/services/yandexgpt#pricing (срез июнь 2026).
_PRICING_RUB_PER_1M = {
    "yandexgpt/latest": {"input": 400.0, "output": 400.0},
}

_TOOL_NAME = PROPOSE_PATCHES_TOOL["name"]
_API_URL = (
    "https://llm.api.cloud.yandex.net/foundationModels/v1/completion"
)


class YandexProvider(LLMProvider):
    """Клиент YandexGPT 5.1 Pro через Yandex Cloud Foundation Models API."""

    name = "yandex"

    def __init__(self) -> None:
        settings = get_settings()
        if not settings.yandex_api_key:
            raise RuntimeError("YANDEX_API_KEY is not set")
        if not settings.yandex_folder_id:
            raise RuntimeError("YANDEX_FOLDER_ID is not set")
        self._api_key = settings.yandex_api_key
        self._folder_id = settings.yandex_folder_id
        # Формат: gpt://<folder_id>/yandexgpt/latest
        # "yandexgpt" = YandexGPT Pro; "yandexgpt-lite" = Lite-вариант.
        self._model_name = settings.yandex_model  # например "yandexgpt/latest"
        self.model = self._model_name
        self._model_uri = f"gpt://{self._folder_id}/{self._model_name}"

    async def propose_fix(self, request: FixRequest) -> FixResponse:
        user_text = build_user_content(
            error_category=request.error_category,
            error_log=request.error_log,
            project_tree=request.project_tree,
            pom_xml=request.pom_xml,
            files=[(f.path, f.content) for f in request.files],
            extra_context=request.extra_context,
        )

        body = {
            "modelUri": self._model_uri,
            "completionOptions": {
                "stream": False,
                "temperature": 0,
                "maxTokens": "8000",
            },
            "messages": [
                {"role": "system", "text": SYSTEM_PROMPT},
                {"role": "user", "text": user_text},
            ],
            "tools": [
                {
                    "function": {
                        "name": _TOOL_NAME,
                        "description": PROPOSE_PATCHES_TOOL["description"],
                        "parameters": PROPOSE_PATCHES_TOOL["input_schema"],
                    }
                }
            ],
        }
        headers = {
            "Authorization": f"Api-Key {self._api_key}",
            "Content-Type": "application/json",
        }

        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(_API_URL, headers=headers, json=body)
            if resp.status_code != 200:
                # Yandex кладёт диагностику в body (грубо: "text too long",
                # "unknown model uri", "validation error на tools" и т.п.).
                # raise_for_status() её прячет — а без неё непонятно что чинить.
                body_text = resp.text[:1000]
                raise RuntimeError(
                    f"YandexGPT HTTP {resp.status_code}: {body_text}"
                )
            data = resp.json()

        tool_input = _extract_tool_input(data)
        patches = [
            FilePatch(
                path=p["path"],
                new_content=p["new_content"],
                rationale=p.get("rationale", ""),
            )
            for p in tool_input.get("patches", [])
        ]

        usage = data.get("result", {}).get("usage", {})
        in_tok = int(usage.get("inputTextTokens", 0))
        out_tok = int(usage.get("completionTokens", 0))
        cost_rub = _compute_cost_rub(self._model_name, in_tok, out_tok)

        return FixResponse(
            patches=patches,
            rationale=tool_input.get("rationale", ""),
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=0.0,
            cost_rub=cost_rub,
            model=self._model_name,
        )


def _extract_tool_input(data: dict[str, Any]) -> dict:
    """YandexGPT возвращает tool calls в message.toolCallList.toolCalls.

    Аргументы могут приходить либо dict (если JSON), либо строкой —
    поддерживаем оба случая.
    """
    alts = data.get("result", {}).get("alternatives", [])
    if not alts:
        raise RuntimeError(f"YandexGPT: пустой alternatives. raw={data}")

    message = alts[0].get("message", {})
    tool_calls = (
        message.get("toolCallList", {}).get("toolCalls", [])
        or message.get("tool_call_list", {}).get("tool_calls", [])
    )
    for call in tool_calls:
        fn = call.get("functionCall") or call.get("function_call") or {}
        if fn.get("name") == _TOOL_NAME:
            args = fn.get("arguments", {})
            if isinstance(args, str):
                args = json.loads(args)
            return dict(args)

    raise RuntimeError(
        f"YandexGPT: модель не вызвала {_TOOL_NAME}. "
        f"status={alts[0].get('status')}, raw_message={message}"
    )


def _compute_cost_rub(model: str, in_tok: int, out_tok: int) -> float:
    p = _PRICING_RUB_PER_1M.get(model)
    if p is None:
        return 0.0
    return (in_tok * p["input"] + out_tok * p["output"]) / 1_000_000
