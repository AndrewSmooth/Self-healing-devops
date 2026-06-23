"""Универсальный поставщик через российский агрегатор AITunnel.

AITunnel реализует OpenAI Chat Completions API, поэтому один класс покрывает
все модели каталога — DeepSeek, Claude, Gemini, GPT и Qwen. Конкретная
модель задаётся в конструкторе.

Тарифы в каталоге AITunnel указаны в рублях за миллион токенов и зашиты в
константу _PRICING_RUB ниже. У части моделей цена входа уже учитывает
кэш-скидку (отмечено в комментарии — это база при попадании в кэш). Для
наших трёх итераций с похожим контекстом это близко к реальной цене.

Документация: https://docs.aitunnel.ru/
"""
from __future__ import annotations

import asyncio
import json

from openai import APIError, APIStatusError, APITimeoutError, AsyncOpenAI

from app.config import get_settings
from app.llm.base import Edit, FilePatch, FixRequest, FixResponse, LLMProvider
from app.llm.prompts import (
    PROPOSE_PATCHES_TOOL,
    PROPOSE_PATCHES_TOOL_EDITS,
    READ_FILE_TOOL,
    SYSTEM_PROMPT,
    SYSTEM_PROMPT_AGENT,
    SYSTEM_PROMPT_EDITS,
    build_user_content,
    build_user_content_agent,
)

# Тарифы AITunnel в рублях за 1 000 000 токенов (срез июнь 2026).
# Источник: https://aitunnel.ru/models
# Для Claude и GPT цена входа — это тариф при попадании в кэш (Anthropic /
# OpenAI применяют 90% скидку для повторного префикса). Базовый тариф
# первой итерации выше, но обычно занимает <30% общего расхода.
_PRICING_RUB: dict[str, dict[str, float]] = {
    "deepseek-v4-pro":      {"input": 83.52,  "output": 167.04},
    "deepseek-v4-flash":    {"input": 19.20,  "output": 38.40},
    # Anthropic via AITunnel: cache hit = 57.60 ₽/M, без кэша = 576.00 ₽/M.
    # У нас cache_control не передаётся, значит платим без кэша.
    "claude-sonnet-4.6":    {"input": 576.00, "output": 2880.00},
    "gemini-2.5-flash":     {"input": 57.60,  "output": 480.00},
    # Дополнительные Gemini-кандидаты для замены Claude/Codex на финальной
    # итерации. Lite-модели дешевле в десятки раз, качество публично не
    # заявлено — проверяем эмпирически на нашей smoke-выборке.
    "gemini-2.5-flash-lite":{"input": 19.20,  "output":  76.80},
    "gemini-3.1-flash-lite":{"input": 48.00,  "output": 288.00},
    "gemini-3.5-flash":     {"input": 288.00, "output": 1728.00},
    # GPT через AITunnel: input — без кэша. Если в будущем включим
    # автоматическое кэширование OpenAI — это поле нужно будет умножить
    # на (1 - share_cached) или учитывать prompt_tokens_details.cached_tokens.
    "gpt-5.4-mini":         {"input": 144.00, "output": 864.00},
    # GPT 5.1 Codex Max: на сайте AITunnel "24 / 1920" — это input с
    # 90%-cache-скидкой; реальный без кэша = 240. Самая дешёвая
    # code-specialized модель OpenAI на данный момент.
    "gpt-5.1-codex-max":    {"input": 240.00, "output": 1920.00},
    # Qwen3-Coder (Plus tier) — параллель DeepSeek V4-Pro по cost-quality.
    # TODO: уточнить точные числа на странице AITunnel. Сейчас стоит оценка
    # из llm_analysis.md ($0.40/$1.60) × курс 95 × +30% наценка ≈ 50/200 ₽/M.
    "qwen3-coder":          {"input":  50.00, "output":  200.00},
}

# Стандартное имя tool у нас одно — propose_patches.
_TOOL_NAME = PROPOSE_PATCHES_TOOL["name"]


class AITunnelProvider(LLMProvider):
    """Универсальный OpenAI-совместимый клиент к AITunnel.

    Args:
        model_id: точный идентификатор модели в AITunnel (например, "deepseek-v4-pro").
        provider_name: короткое имя, под которым модель фигурирует в отчётах
            (например, "aitunnel-deepseek").
        hard_timeout: жёсткий лимит на один HTTP-запрос в секундах.
        edit_mode: если True, провайдер использует альтернативную tool schema,
            где модель возвращает search/replace edits вместо полного
            new_content. Экономит выходные токены в 5-10× на точечных правках.
            Старый путь сохранён по умолчанию (edit_mode=False).
    """

    def __init__(
        self,
        model_id: str,
        provider_name: str,
        *,
        hard_timeout: float = 90.0,
        edit_mode: bool = False,
        agent_mode: bool = False,
        agent_budget_rub: float = 25.0,
        agent_max_round_trips: int = 5,
        agent_max_files: int = 5,
        agent_max_file_tokens: int = 30000,
    ) -> None:
        settings = get_settings()
        if not settings.aitunnel_api_key:
            raise RuntimeError("AITUNNEL_API_KEY is not set")
        self.model = model_id
        self.name = provider_name
        self._edit_mode = edit_mode
        # Агент-режим: модель сама запрашивает файлы. Жёсткие лимиты ниже
        # защищают бюджет — без них даже один цикл с read_file может
        # отправить весь репозиторий и потратить сотни рублей.
        self._agent_mode = agent_mode
        self._agent_budget_rub = agent_budget_rub
        self._agent_max_round_trips = agent_max_round_trips
        self._agent_max_files = agent_max_files
        self._agent_max_file_tokens = agent_max_file_tokens
        # Явный таймаут на один HTTP-запрос. Без него openai SDK ждёт до
        # 600 секунд по умолчанию: при сетевых проблемах AITunnel это
        # вешает прогон на 30+ минут (с учётом наших retry).
        # Дефолт 90с подходит для DeepSeek/Gemini. Для Claude диагностикой
        # (scripts/diag_claude_timeout.py) замерено ~70с средний ответ при
        # 16k max_tokens — там нужен запас (передаётся через get_provider).
        self._hard_timeout = hard_timeout
        self._client = AsyncOpenAI(
            api_key=settings.aitunnel_api_key,
            base_url=settings.aitunnel_base_url,
            timeout=hard_timeout,
        )

    async def propose_fix(self, request: FixRequest) -> FixResponse:
        if self._agent_mode:
            return await self._propose_fix_agent(request)
        user_text = build_user_content(
            error_category=request.error_category,
            error_log=request.error_log,
            project_tree=request.project_tree,
            pom_xml=request.pom_xml,
            files=[(f.path, f.content) for f in request.files],
            extra_context=request.extra_context,
            previous_attempts=request.previous_attempts,
        )

        # Выбор schema/system_prompt: при edit_mode модель должна знать про
        # новый формат и видеть расширенную tool schema c полем `edits`.
        tool_def = PROPOSE_PATCHES_TOOL_EDITS if self._edit_mode else PROPOSE_PATCHES_TOOL
        system_prompt = SYSTEM_PROMPT_EDITS if self._edit_mode else SYSTEM_PROMPT
        tool_schema = {
            "type": "function",
            "function": {
                "name": _TOOL_NAME,
                "description": tool_def["description"],
                "parameters": tool_def["input_schema"],
            },
        }

        response = await _create_with_retry(
            client=self._client,
            hard_timeout=self._hard_timeout,
            model=self.model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_text},
            ],
            tools=[tool_schema],
            # "required" гарантирует, что модель обязана вызвать какой-то tool;
            # у нас он один, поэтому это эквивалентно явному выбору propose_patches.
            tool_choice="required",
            # 16k достаточно для большинства Java-файлов; меньше приводит к
            # finish_reason=length для reasoning-моделей (DeepSeek V4, Claude).
            max_tokens=16000,
        )

        # Сохраняем usage заранее: даже если разбор tool_call упадёт, мы
        # уже потратили токены и должны их учесть в бюджете.
        usage = getattr(response, "usage", None)
        in_tok = (getattr(usage, "prompt_tokens", 0) or 0) if usage else 0
        out_tok = (getattr(usage, "completion_tokens", 0) or 0) if usage else 0
        cost_rub = _compute_cost_rub(self.model, in_tok, out_tok)

        try:
            tool_input = _extract_tool_input(response)
        except Exception as e:
            # Возвращаем «пустой» ответ с учётом расхода токенов, чтобы
            # runner записал в IterationRecord корректную стоимость
            # вместо $0 (и потом цикл закончится с error=llm_returned_no_patches).
            return FixResponse(
                patches=[],
                rationale=f"PARSE_ERROR: {e}",
                input_tokens=in_tok,
                output_tokens=out_tok,
                cost_usd=0.0,
                cost_rub=cost_rub,
                model=self.model,
            )

        patches = [
            _build_file_patch(p) for p in tool_input.get("patches", [])
        ]
        # В edit_mode возможны "пустые" патчи — модель назвала файл, но не
        # дала ни edits, ни new_content. Отфильтровываем: если ничего
        # применить — это шум, который сломал бы runner на _resolve_new_content.
        patches = [p for p in patches if p.edits or p.new_content]

        return FixResponse(
            patches=patches,
            rationale=tool_input.get("rationale", ""),
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=0.0,
            cost_rub=cost_rub,
            model=self.model,
        )

    # ------------------------------------------------------------------
    # Агент-режим
    # ------------------------------------------------------------------

    async def _propose_fix_agent(self, request: FixRequest) -> FixResponse:
        """Multi-turn агент: модель сама запрашивает файлы через read_file.

        Защиты бюджета (см. конструктор):
        - max round-trips и max files отдельными лимитами;
        - резервирование части бюджета на финальный propose_patches (после
          каждого round-trip оцениваем стоимость финального вызова на
          накопленном контексте; если она превысит остаток — отбираем
          read_file из tools и форсируем финальный ответ);
        - per-file size cap (модель получает ошибку, не реальное содержимое);
        - все файлы должны быть в available_files (защита от рандомных путей).
        """
        available_map = {path: size for path, size in request.available_files}
        path_to_content = {f.path: f.content for f in request.files}
        # workspace_root нужен чтобы _serve_read_file мог подгружать файлы
        # которых нет в предзагруженном path_to_content. Для не-D4J категорий
        # ctx.files обычно пуст, а в available_files лежит scan workspace —
        # содержимое читается on-demand отсюда.
        from pathlib import Path as _Path
        workspace_root = _Path(request.workspace_root) if request.workspace_root else None

        # Стартовое user-сообщение: лог + tree + список доступных файлов,
        # но без их содержимого. Модель должна сама решить, что загружать.
        initial_user = build_user_content_agent(
            error_category=request.error_category,
            error_log=request.error_log,
            project_tree=request.project_tree,
            pom_xml=request.pom_xml,
            available_files=request.available_files,
            extra_context=request.extra_context,
            previous_attempts=request.previous_attempts,
        )

        messages: list[dict] = [
            {"role": "system", "content": SYSTEM_PROMPT_AGENT},
            {"role": "user", "content": initial_user},
        ]

        # OpenAI-формат tool schema
        read_tool_schema = {
            "type": "function",
            "function": {
                "name": READ_FILE_TOOL["name"],
                "description": READ_FILE_TOOL["description"],
                "parameters": READ_FILE_TOOL["input_schema"],
            },
        }
        propose_tool_schema = {
            "type": "function",
            "function": {
                "name": _TOOL_NAME,
                "description": PROPOSE_PATCHES_TOOL_EDITS["description"],
                "parameters": PROPOSE_PATCHES_TOOL_EDITS["input_schema"],
            },
        }

        total_in = 0
        total_out = 0
        files_read: list[str] = []
        rationale_trace: list[str] = []
        force_final_reason: str | None = None

        for round_no in range(1, self._agent_max_round_trips + 1):
            # Оценка бюджета. Через AITunnel каждый round-trip ПЕРЕСЫЛАЕТ
            # ВСЮ накопленную history заново (нет stateful conversation):
            # значит вход следующего вызова ~= размер уже отправленной
            # последней истории (доступен как in_tok последнего round-trip)
            # плюс небольшая дельта на новый assistant-ответ.
            #
            # На первом round-trip last_call_in == 0; используем оценку
            # самого стартового сообщения. На последующих — реальный размер
            # предыдущего вызова (это уже включает все tool_results).
            last_call_in = (
                in_tok if round_no > 1 else _approx_tokens(messages)
            )
            # Дельта на следующий вызов = ответ модели предыдущего round-trip
            # (read_file tool_calls маленькие, ~200-500 токенов) + если был
            # tool_result — он добавится в следующий запрос.
            next_call_in_est = last_call_in + 2000
            next_call_out_est = 2000  # типовой output edit-режима
            forecasted_next_cost = _compute_cost_rub(
                self.model,
                in_tok=next_call_in_est,
                out_tok=next_call_out_est,
            )
            spent_so_far = _compute_cost_rub(self.model, total_in, total_out)
            budget_left = self._agent_budget_rub - spent_so_far

            should_force = (
                forecasted_next_cost > budget_left
                or len(files_read) >= self._agent_max_files
                or round_no == self._agent_max_round_trips
            )
            if should_force and force_final_reason is None:
                force_final_reason = (
                    f"budget guard: spent {spent_so_far:.2f}₽ of "
                    f"{self._agent_budget_rub}₽, projected next ~{forecasted_next_cost:.2f}₽; "
                    f"files_read={len(files_read)}/{self._agent_max_files}; "
                    f"round={round_no}/{self._agent_max_round_trips}"
                )
                # Добавляем подсказку модели — она должна понять, что
                # read_file больше нельзя и нужен propose_patches с тем
                # что уже есть.
                messages.append({
                    "role": "user",
                    "content": (
                        "Budget/limit reached. The `read_file` tool is now "
                        "removed. You MUST call `propose_patches` in this "
                        "turn with the best fix you can produce from the "
                        "files you've already read."
                    ),
                })

            tools = [read_tool_schema, propose_tool_schema] if not should_force else [propose_tool_schema]

            response = await _create_with_retry(
                client=self._client,
                hard_timeout=self._hard_timeout,
                model=self.model,
                messages=messages,
                tools=tools,
                tool_choice="required",
                max_tokens=16000,
            )

            usage = getattr(response, "usage", None)
            in_tok = (getattr(usage, "prompt_tokens", 0) or 0) if usage else 0
            out_tok = (getattr(usage, "completion_tokens", 0) or 0) if usage else 0
            total_in += in_tok
            total_out += out_tok

            choices = getattr(response, "choices", None) or []
            if not choices:
                # Транзитный сбой апстрима — сдаёмся без фикса, но честно
                # списываем то что уже потратили.
                return FixResponse(
                    patches=[],
                    rationale=(
                        "AGENT_ERROR: пустой response.choices от AITunnel; "
                        + "; ".join(rationale_trace)
                    ),
                    input_tokens=total_in,
                    output_tokens=total_out,
                    cost_usd=0.0,
                    cost_rub=_compute_cost_rub(self.model, total_in, total_out),
                    model=self.model,
                )

            message = choices[0].message
            tool_calls = getattr(message, "tool_calls", None) or []

            # Ищем propose_patches — это финал
            propose_call = next(
                (tc for tc in tool_calls if tc.function.name == _TOOL_NAME),
                None,
            )
            if propose_call is not None:
                try:
                    tool_input = _parse_arguments_safe(propose_call.function.arguments or "{}")
                except Exception as e:
                    return FixResponse(
                        patches=[],
                        rationale=f"AGENT_PARSE_ERROR: {e}",
                        input_tokens=total_in,
                        output_tokens=total_out,
                        cost_usd=0.0,
                        cost_rub=_compute_cost_rub(self.model, total_in, total_out),
                        model=self.model,
                    )
                patches = [
                    _build_file_patch(p) for p in tool_input.get("patches", [])
                ]
                patches = [p for p in patches if p.edits or p.new_content]
                # Фильтр против галлюцинаций: patches на файлах, которые
                # модель НЕ прочитала через read_file в этой сессии. Из
                # обучающей выборки она «помнит» популярные классы (commons-*,
                # joda-time) и пытается их патчить вслепую — search-блок
                # составлен по памяти и не находится в реальном файле.
                # Откидываем такие patches до apply_patches.
                rejected_paths: list[str] = []
                accepted: list = []
                for p in patches:
                    if p.path in files_read:
                        accepted.append(p)
                    else:
                        rejected_paths.append(p.path)
                patches = accepted

                final_rationale = tool_input.get("rationale", "")
                if force_final_reason:
                    final_rationale = (
                        f"[forced final by runner: {force_final_reason}] "
                        f"{final_rationale}"
                    )
                if rejected_paths:
                    final_rationale = (
                        f"{final_rationale} | rejected_unread_patches="
                        f"{rejected_paths}"
                    )
                trace = "; ".join(rationale_trace)
                if trace:
                    final_rationale = f"{final_rationale} | trace: {trace}"
                return FixResponse(
                    patches=patches,
                    rationale=final_rationale,
                    input_tokens=total_in,
                    output_tokens=total_out,
                    cost_usd=0.0,
                    cost_rub=_compute_cost_rub(self.model, total_in, total_out),
                    model=self.model,
                )

            # Если propose_patches не вызван, значит модель попросила
            # read_file. Кладём её сообщение в history как есть и
            # обрабатываем каждый tool_call.
            messages.append({
                "role": "assistant",
                "content": message.content or "",
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        },
                    }
                    for tc in tool_calls
                ],
            })

            if not tool_calls:
                # Модель ничего не вызвала — должно быть невозможно при
                # tool_choice="required", но на всякий случай форсируем
                # на следующем round-trip.
                messages.append({
                    "role": "user",
                    "content": "You did not call any tool. Call propose_patches now with your best fix.",
                })
                rationale_trace.append(f"round {round_no}: no tool_calls")
                continue

            for tc in tool_calls:
                if tc.function.name != READ_FILE_TOOL["name"]:
                    # Неожиданный tool — отвечаем ошибкой
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": f"ERROR: unknown tool {tc.function.name}",
                    })
                    continue
                try:
                    args = json.loads(tc.function.arguments or "{}")
                    path = args.get("path", "")
                except json.JSONDecodeError:
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": "ERROR: could not parse arguments JSON",
                    })
                    continue
                content = self._serve_read_file(
                    path=path,
                    available_map=available_map,
                    path_to_content=path_to_content,
                    files_read=files_read,
                    workspace_root=workspace_root,
                )
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": content,
                })
                rationale_trace.append(
                    f"round {round_no}: read_file({path})="
                    + ("ok" if path in files_read else "rejected")
                )

        # Сюда не должны попадать — последний round-trip всегда форсирует
        # propose_patches. Но если попали, возвращаем пустой ответ.
        return FixResponse(
            patches=[],
            rationale=(
                "AGENT_EXHAUSTED: исчерпан лимит round-trips без propose_patches. "
                + "; ".join(rationale_trace)
            ),
            input_tokens=total_in,
            output_tokens=total_out,
            cost_usd=0.0,
            cost_rub=_compute_cost_rub(self.model, total_in, total_out),
            model=self.model,
        )

    def _serve_read_file(
        self,
        *,
        path: str,
        available_map: dict[str, int],
        path_to_content: dict[str, str],
        files_read: list[str],
        workspace_root=None,
    ) -> str:
        """Контролируемое чтение файла для агента.

        Возвращает либо содержимое (если все проверки пройдены), либо
        строку ошибки, которую модель увидит как результат tool-вызова.
        Ошибки сформулированы так, чтобы модель могла переориентироваться:
        выбрать другой файл, перейти к propose_patches и т.д.

        Источников содержимого два:
        1. path_to_content — предзагруженные seed-файлы (для D4J).
        2. workspace_root — fallback на чтение с диска, для путей которые
           в available_map есть (значит scan-workspace их разрешил), но
           заранее не загружались.
        """
        if path not in available_map:
            return (
                f"ERROR: '{path}' is not in the available files list. "
                "Pick one of the listed paths or call propose_patches."
            )
        if path in files_read:
            return (
                f"ERROR: '{path}' was already read in this session. "
                "Do not re-request files; use propose_patches if you have enough."
            )
        if len(files_read) >= self._agent_max_files:
            return (
                f"ERROR: reached max files limit ({self._agent_max_files}). "
                "Call propose_patches now."
            )
        size_chars = available_map[path]
        approx_tokens = size_chars // 4
        if approx_tokens > self._agent_max_file_tokens:
            return (
                f"ERROR: '{path}' is too large (~{approx_tokens} tokens > "
                f"limit {self._agent_max_file_tokens}). Pick a smaller file."
            )
        content = path_to_content.get(path)
        if content is None and workspace_root is not None:
            # Fallback: подгружаем on-demand. Защищаемся от path-traversal
            # (resolve и сравнение с workspace_root).
            try:
                full = (workspace_root / path).resolve()
                ws_resolved = workspace_root.resolve()
                if not str(full).startswith(str(ws_resolved)):
                    return f"ERROR: '{path}' resolves outside the workspace."
                if not full.is_file():
                    return f"ERROR: '{path}' not found in workspace at read time."
                content = full.read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                return f"ERROR: failed to read '{path}': {e}"
        if content is None:
            return f"ERROR: '{path}' is in the list but not loadable from workspace."
        files_read.append(path)
        return content


def _approx_tokens(messages: list[dict]) -> int:
    """Грубая оценка размера messages в токенах (на первом round-trip-е,
    когда у нас ещё нет usage.prompt_tokens от API). Считаем как chars // 4
    по всему JSON-сериализуемому содержимому — это даёт ±20% от реальной
    оценки токенизатора Claude, чего достаточно для бюджет-форкаста."""
    total_chars = 0
    for m in messages:
        c = m.get("content")
        if isinstance(c, str):
            total_chars += len(c)
        elif isinstance(c, list):
            for part in c:
                if isinstance(part, dict):
                    total_chars += len(str(part.get("text", "")))
    return total_chars // 4


def _parse_arguments_safe(raw: str) -> dict:
    """Парсер JSON-аргументов с тремя уровнями fallback (как в DeepSeek-провайдере).

    Дублирует логику deepseek_provider._parse_arguments, чтобы не вводить
    cross-module зависимость между двумя клиентами OpenAI-совместимых API."""
    try:
        return json.loads(raw)
    except json.JSONDecodeError as first_err:
        pass
    # Иногда модель шлёт буквальные \n в строках. json-repair умеет вытащить
    # реальный объект; если не получится — пробрасываем исходную ошибку.
    try:
        from json_repair import repair_json
        repaired = repair_json(raw, return_objects=True)
        if isinstance(repaired, dict):
            return repaired
    except Exception:  # noqa: BLE001
        pass
    raise first_err


async def _create_with_retry(
    *,
    client: AsyncOpenAI,
    hard_timeout: float,
    max_retries: int = 1,
    **kwargs,
):
    """Вызов chat.completions.create с повторами для временных сбоев AITunnel.

    AITunnel периодически возвращает:
    - 400 "Provider returned error" — транзитный сбой апстрима (видно как
      исключение APIStatusError);
    - 200 OK с пустым телом и полем error в body (status_code апстрима — 504
      или похожий таймаут) — это НЕ исключение, openai SDK возвращает объект
      с choices=None. Распознаём это отдельно и тоже повторяем.
    - "Полуоткрытое" TCP-соединение: SDK-таймаут (timeout=...) иногда не
      обрубает его. Накрываем сверху жёстким asyncio.wait_for на hard_timeout.

    Не повторяем для явно фатальных ошибок (401/402/403/404).
    """
    delay = 2.0
    last_err: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            # asyncio.wait_for ОБЯЗАТЕЛЬНО завершает корутину через N секунд,
            # даже если внутренний httpx таймаут не сработал.
            response = await asyncio.wait_for(
                client.chat.completions.create(**kwargs),
                timeout=hard_timeout,
            )
        except asyncio.TimeoutError as e:
            last_err = RuntimeError(
                f"AITunnel hard timeout after {hard_timeout:.0f}s (попытка {attempt + 1})"
            )
            if attempt >= max_retries:
                raise last_err from e
            await asyncio.sleep(delay)
            delay *= 2
            continue
        except (APITimeoutError, APIStatusError, APIError) as e:
            last_err = e
            status = getattr(e, "status_code", None)
            if status in (401, 402, 403, 404):
                raise
            if attempt >= max_retries:
                raise
            await asyncio.sleep(delay)
            delay *= 2
            continue

        # HTTP 200, но тело пустое и есть error → апстрим вернул ошибку в body.
        choices = getattr(response, "choices", None)
        if not choices:
            if attempt >= max_retries:
                return response  # отдадим выше, там _extract_tool_input даст осмысленное сообщение
            await asyncio.sleep(delay)
            delay *= 2
            continue
        return response
    # Недостижимо, но успокаивает type checker.
    assert last_err is not None
    raise last_err


def _build_file_patch(p: dict) -> FilePatch:
    """Развернуть сырое JSON-описание патча в типизированный FilePatch.

    Поддерживает оба формата ответа модели: full-file (new_content) и
    edit-mode (edits). Если модель прислала оба — приоритет edits
    (это явное намерение модели на точечную правку).
    """
    raw_edits = p.get("edits") or []
    edits = [
        Edit(search=e.get("search", ""), replace=e.get("replace", ""))
        for e in raw_edits
        if isinstance(e, dict)
    ]
    # Отбрасываем edits с пустым search — это шум от модели, дальше
    # apply_edits_to_text всё равно бы упал на «пустой блок search».
    edits = [e for e in edits if e.search]
    return FilePatch(
        path=p["path"],
        rationale=p.get("rationale", ""),
        new_content=p.get("new_content", "") if not edits else "",
        edits=edits,
    )


def _extract_tool_input(response) -> dict:  # noqa: ANN001 — openai stream types
    choices = getattr(response, "choices", None) or []
    if not choices:
        # AITunnel иногда возвращает пустой объект — проще понять причину,
        # если показать модельный id и всё что вообще есть.
        raise RuntimeError(
            f"AITunnel/{getattr(response, 'model', '?')}: пустой response.choices. "
            f"raw={getattr(response, 'model_dump', lambda: response)()}"
        )
    choice = choices[0]
    message = getattr(choice, "message", None)
    if message is None:
        raise RuntimeError(
            f"AITunnel/{response.model}: choice без message. "
            f"finish_reason={getattr(choice, 'finish_reason', '?')}"
        )
    tool_calls = getattr(message, "tool_calls", None) or []
    for call in tool_calls:
        fn = getattr(call, "function", None)
        if fn is not None and fn.name == _TOOL_NAME:
            return _parse_arguments(fn.arguments or "{}")
    raise RuntimeError(
        f"AITunnel/{response.model}: модель не вызвала {_TOOL_NAME}. "
        f"finish_reason={getattr(choice, 'finish_reason', '?')}"
    )


def _parse_arguments(raw: str) -> dict:
    """JSON-аргументы tool call с тремя уровнями fallback.

    Модели регулярно возвращают невалидный JSON в больших Java-патчах:
    - непроэкранированные \\n / \\t / \\r;
    - голые двойные кавычки внутри строковых значений (например
      `String s = "hello"` без \\");
    - обрезание на лимите токенов.

    Стратегия:
    1) обычный json.loads;
    2) минимальная санация управляющих символов (наш _escape_unescaped_newlines);
    3) json-repair как third-party восстановитель (умеет балансировать кавычки
       и скобки, исправлять trailing запятые, восстанавливать обрывы).

    Если все три не сработали — даём контекст вокруг места ошибки, чтобы
    можно было понять что именно сломалось.
    """
    # Уровень 1: как есть
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e1:
        first_err = e1

    # Уровень 2: наша простая санация
    try:
        return json.loads(_escape_unescaped_newlines(raw))
    except json.JSONDecodeError:
        pass

    # Уровень 3: json-repair (более агрессивный восстановитель)
    try:
        from json_repair import repair_json
        repaired = repair_json(raw, return_objects=True)
        if isinstance(repaired, dict):
            return repaired
        # repair_json может вернуть пустую строку если не смог починить
        if repaired:
            return {"patches": [], "rationale": str(repaired)[:500]}
    except Exception:  # noqa: BLE001 — fallback shouldn't crash the run
        pass

    # Контекст вокруг места ошибки для диагностики
    pos = first_err.pos
    around = raw[max(0, pos - 80):pos + 80]
    raise RuntimeError(
        f"Не удалось распарсить JSON аргументы ({first_err.msg} @ char {pos}). "
        f"Контекст: ...{around!r}..."
    )


def _escape_unescaped_newlines(s: str) -> str:
    """Экранировать \\n и \\r внутри JSON-строк (между неэкранированными кавычками)."""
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


def _compute_cost_rub(model: str, in_tok: int, out_tok: int) -> float:
    p = _PRICING_RUB.get(model)
    if p is None:
        return 0.0
    return (in_tok * p["input"] + out_tok * p["output"]) / 1_000_000
