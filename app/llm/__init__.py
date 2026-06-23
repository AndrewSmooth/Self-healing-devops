from app.config import get_settings
from app.llm.aitunnel_provider import AITunnelProvider
from app.llm.anthropic_provider import AnthropicProvider
from app.llm.base import LLMProvider
from app.llm.cascading_provider import CascadingProvider
from app.llm.deepseek_provider import DeepSeekProvider
from app.llm.gemini_provider import GeminiProvider
from app.llm.mock_provider import MockProvider
from app.llm.yandex_provider import YandexProvider

# Соответствие коротких имён CLI/env реальным model ID в AITunnel.
# Имя слева — то, что пользователь ставит в LLM_PROVIDER или --provider.
#
# ВАЖНО: AITunnel в URL каталога использует kebab-case (точки → дефисы для
# совместимости с URL), но API ожидает родной формат поставщика — с точками
# для Anthropic/Google/OpenAI/Alibaba. Поэтому aitunnel-claude → "claude-sonnet-4.6"
# (НЕ "claude-sonnet-4-6") и т.п. У DeepSeek точек нет — там URL == API id.
_AITUNNEL_MAP: dict[str, str] = {
    "aitunnel-deepseek":       "deepseek-v4-pro",
    "aitunnel-deepseek-flash": "deepseek-v4-flash",
    "aitunnel-claude":         "claude-sonnet-4.6",
    "aitunnel-gemini":         "gemini-2.5-flash",
    "aitunnel-gpt-mini":       "gpt-5.4-mini",
    "aitunnel-qwen":           "qwen3-coder",
    # GPT 5.1 Codex Max в агент-режиме — для standalone-теста на лёгких
    # кейсах. Тариф ~2.4x дешевле Claude (240/1920 vs 576/2880).
    "aitunnel-codex-agent":    "gpt-5.1-codex-max",
    # Gemini-кандидаты для замены Codex/Claude на финальной итерации.
    # Цены см. _PRICING_RUB; качество публично не подтверждено для
    # Lite-моделей — проверяется эмпирически.
    "aitunnel-gemini-25-lite-agent":  "gemini-2.5-flash-lite",
    "aitunnel-gemini-31-lite-agent":  "gemini-3.1-flash-lite",
    "aitunnel-gemini-35-flash-agent": "gemini-3.5-flash",
}

# Per-model оверрайды жёсткого таймаута на один LLM-вызов. Дефолт у провайдера
# 90с — этого хватает быстрым моделям (DeepSeek, Gemini), но Claude на 16k
# max_tokens с ~55k prompt отвечает 60-75с (замер: scripts/diag_claude_timeout.py)
# и при джиттере на стороне AITunnel легко вылетает за 90с — отсюда timeout в
# реальных прогонах. 240с даёт ~3x запас.
_AITUNNEL_HARD_TIMEOUT_SEC: dict[str, float] = {
    "aitunnel-claude": 240.0,
    # Qwen3-Coder в smoke отдал ответ за 123с на 16k max_tokens — впритык к
    # 90с дефолту. Без оверрайда первая попытка молча тайм-аутит, retry
    # отдаёт ответ, но AITunnel списывает обе попытки.
    "aitunnel-qwen": 240.0,
    # Codex с reasoning может думать дольше; в агент-режиме несколько
    # round-trips суммарно тоже долго. 240 с — комфортный запас.
    "aitunnel-codex-agent": 240.0,
    # Gemini в агент-режиме тоже многошаговый — даём общий запас 240с.
    "aitunnel-gemini-25-lite-agent": 240.0,
    "aitunnel-gemini-31-lite-agent": 240.0,
    "aitunnel-gemini-35-flash-agent": 240.0,
}


# Какие AITunnel-провайдеры включают edit_mode (search/replace вместо full-file)
# и/или agent_mode (multi-turn с read_file). Логика выбора в get_provider ниже.
_AITUNNEL_AGENT_MODE: set[str] = {
    "aitunnel-codex-agent",
    "aitunnel-gemini-25-lite-agent",
    "aitunnel-gemini-31-lite-agent",
    "aitunnel-gemini-35-flash-agent",
}


# Per-provider бюджет в рублях на ОДИН агент-вызов. Считается из тарифа
# и типового профиля кейса (~75k cumulative input + ~5k output):
#   2.5 Flash Lite (19.2/76.8)  → ~2 ₽,  ставим 5 ₽ запас
#   3.1 Flash Lite (48/288)     → ~5 ₽,  ставим 10 ₽ запас
#   3.5 Flash (288/1728)        → ~30 ₽, ставим 25 ₽ (как Codex; force-final
#                                 на грани — это часть эксперимента)
#   Codex Max (240/1920)        → ~30 ₽, 25 ₽ (как сейчас)
_AITUNNEL_AGENT_BUDGET_RUB: dict[str, float] = {
    "aitunnel-codex-agent": 25.0,
    "aitunnel-gemini-25-lite-agent": 5.0,
    "aitunnel-gemini-31-lite-agent": 10.0,
    "aitunnel-gemini-35-flash-agent": 25.0,
}

# Прямой DeepSeek API (api.deepseek.com). Нужен когда AITunnel таймаутит
# V4-Pro на больших контекстах.
_DEEPSEEK_DIRECT_MAP: dict[str, str] = {
    "deepseek-direct-pro":   "deepseek-v4-pro",
    "deepseek-direct-flash": "deepseek-v4-flash",
}

# Per-model оверрайды таймаута для прямого DeepSeek API. V4-Pro работает в
# thinking mode и тратит 150-200 секунд только на reasoning chain — нужен
# запас. V4-Flash быстрее (дефолт 120с хватит).
_DEEPSEEK_HARD_TIMEOUT_SEC: dict[str, float] = {
    "deepseek-direct-pro": 240.0,
}

# У V4-Flash thinking-mode ВКЛЮЧЁН по умолчанию (одно из самых неожиданных
# поведений API). Это превращает быструю модель в 3-5 минут на запрос. Явно
# отключаем через параметр thinking={"type": "disabled"} — ответ становится
# ~15-30 секунд. Для V4-Pro отключение не имеет смысла: thinking — суть
# модели, без него это другая (более слабая) модель.
_DEEPSEEK_DISABLE_THINKING: set[str] = {
    "deepseek-direct-flash",
}


def _build_cascade_flash_claude() -> LLMProvider:
    """Итоговая рабочая логика приложения: первые две итерации — дешёвый
    DeepSeek V4-Flash (без режима рассуждений) с накапливающейся историей
    предыдущих попыток, третья (если build всё ещё не зелёный) —
    Claude Sonnet 4.6 через AITunnel.

    Логика обоснована эмпирически (results/final_results/
    20260606-233208-aitunnel-claude.json): Claude фиксит ~50% кейсов с одной
    попытки, но стоит в десятки раз дороже flash. Блок PREVIOUS ATTEMPTS в
    промпте даёт модели контекст «что уже пробовали» — это позволяет не
    зацикливаться на втором заходе flash и иногда вытягивать тот кейс,
    который иначе бы дошёл до эскалации.
    """
    flash = DeepSeekProvider(
        model_id=_DEEPSEEK_DIRECT_MAP["deepseek-direct-flash"],
        provider_name="deepseek-direct-flash",
        disable_thinking=True,
    )
    claude = AITunnelProvider(
        model_id=_AITUNNEL_MAP["aitunnel-claude"],
        provider_name="aitunnel-claude",
        hard_timeout=_AITUNNEL_HARD_TIMEOUT_SEC["aitunnel-claude"],
    )
    return CascadingProvider(
        plan=[(flash, 2), (claude, 1)],
        name="cascade-flash-claude",
    )


def _build_cascade_flash_claude_edits() -> LLMProvider:
    """То же, что cascade-flash-claude, но эскалирующий Claude работает в
    режиме search/replace edits (edit_mode=True). Выходные токены Claude
    падают в 5-10x на точечных правках, что снижает основную статью
    расхода каскада. Старый каскад полностью сохранён в `cascade-flash-claude`
    для контрольного сравнения.
    """
    flash = DeepSeekProvider(
        model_id=_DEEPSEEK_DIRECT_MAP["deepseek-direct-flash"],
        provider_name="deepseek-direct-flash",
        disable_thinking=True,
    )
    claude_edits = AITunnelProvider(
        model_id=_AITUNNEL_MAP["aitunnel-claude"],
        provider_name="aitunnel-claude-edits",
        hard_timeout=_AITUNNEL_HARD_TIMEOUT_SEC["aitunnel-claude"],
        edit_mode=True,
    )
    return CascadingProvider(
        plan=[(flash, 2), (claude_edits, 1)],
        name="cascade-flash-claude-edits",
    )


def _build_cascade_flash_codex_agent() -> LLMProvider:
    """Каскад: 2 попытки flash + 1 попытка GPT 5.1 Codex Max в агент-режиме.

    Финальная архитектура по результатам сравнения трёх замыкающих моделей:
    - Claude Sonnet 4.6 фиксит ~50% за 1 заход, но стоит ~50 ₽;
    - Codex Max фиксит ~67% (2 из 3 smoke), стоит ~30 ₽;
    - Gemini Flash Lite дёшев (~5 ₽), но физически слишком слабый для
      structured edit-формата (0 из 3 smoke).

    Codex выбран как лучший баланс цена/качество для замыкающей итерации.
    Параметры агент-режима (бюджет, лимиты round-trips и файлов) задаются
    в _AITUNNEL_AGENT_BUDGET_RUB и _AITUNNEL_HARD_TIMEOUT_SEC.
    """
    flash = DeepSeekProvider(
        model_id=_DEEPSEEK_DIRECT_MAP["deepseek-direct-flash"],
        provider_name="deepseek-direct-flash",
        disable_thinking=True,
    )
    codex_agent = AITunnelProvider(
        model_id=_AITUNNEL_MAP["aitunnel-codex-agent"],
        provider_name="aitunnel-codex-agent",
        hard_timeout=_AITUNNEL_HARD_TIMEOUT_SEC["aitunnel-codex-agent"],
        agent_mode=True,
        # На тяжёлых кейсах (Lang_1 ~170k input) даже Codex выйдет за 25 ₽.
        # 40 ₽ — реалистичный потолок: лёгкие закроются под 15-20 ₽, тяжёлые
        # — под 35-40 ₽. Всё ещё в ~1.3× дешевле Claude (50-55 ₽).
        agent_budget_rub=40.0,
        agent_max_round_trips=5,
        agent_max_files=5,
        agent_max_file_tokens=30000,
    )
    return CascadingProvider(
        plan=[(flash, 2), (codex_agent, 1)],
        name="cascade-flash-codex-agent",
    )


def _build_cascade_flash_claude_agent() -> LLMProvider:
    """Каскад с агентным Claude на 3-й итерации.

    На 1-2 итерациях — обычный flash. На 3-й Claude переходит в режим
    самостоятельного выбора файлов через tool `read_file`. Стартовый
    контекст модели — только лог + tree + список доступных файлов с
    размерами; содержимое модель запрашивает на месте.

    Целевая экономия по input: 2-4x на тяжёлых кейсах (Lang_1, Codec_3),
    где input доминирует над output. Защиты бюджета — параметры
    `agent_budget_rub` и набора max-лимитов в AITunnelProvider:
    Claude не превышает 25 ₽ за один вызов, что бы ни делала.
    """
    flash = DeepSeekProvider(
        model_id=_DEEPSEEK_DIRECT_MAP["deepseek-direct-flash"],
        provider_name="deepseek-direct-flash",
        disable_thinking=True,
    )
    claude_agent = AITunnelProvider(
        model_id=_AITUNNEL_MAP["aitunnel-claude"],
        provider_name="aitunnel-claude-agent",
        hard_timeout=_AITUNNEL_HARD_TIMEOUT_SEC["aitunnel-claude"],
        agent_mode=True,
        # Минимальная цена «идеального» агентского вызова через AITunnel
        # без prompt-caching ≈ 25-30 ₽ (две передачи ~30k input). 35 ₽
        # даёт скромный запас на форсированный final-call.
        agent_budget_rub=35.0,
        agent_max_round_trips=5,
        agent_max_files=5,
        agent_max_file_tokens=30000,
    )
    return CascadingProvider(
        plan=[(flash, 2), (claude_agent, 1)],
        name="cascade-flash-claude-agent",
    )


def get_provider(name: str | None = None) -> LLMProvider:
    settings = get_settings()
    # Env-level override beats the per-repo choice. Lets you switch to the mock
    # provider for a demo run without touching the DB.
    if settings.llm_provider == "mock":
        return MockProvider()
    name = name or settings.llm_provider
    if name == "anthropic":
        return AnthropicProvider()
    if name == "gemini":
        return GeminiProvider()
    if name == "mock":
        return MockProvider()
    if name == "yandex":
        return YandexProvider()
    if name == "cascade-flash-claude":
        return _build_cascade_flash_claude()
    if name == "cascade-flash-claude-edits":
        return _build_cascade_flash_claude_edits()
    if name == "cascade-flash-claude-agent":
        return _build_cascade_flash_claude_agent()
    if name == "cascade-flash-codex-agent":
        return _build_cascade_flash_codex_agent()
    if name in _AITUNNEL_MAP:
        kwargs: dict = {}
        if name in _AITUNNEL_HARD_TIMEOUT_SEC:
            kwargs["hard_timeout"] = _AITUNNEL_HARD_TIMEOUT_SEC[name]
        if name in _AITUNNEL_AGENT_MODE:
            # Агент-режим: модель сама запрашивает файлы. См. AITunnelProvider
            # для значений лимитов и стратегии форс-финала. Бюджет —
            # per-provider (см. _AITUNNEL_AGENT_BUDGET_RUB); дефолт 25 ₽.
            kwargs["agent_mode"] = True
            kwargs["agent_budget_rub"] = _AITUNNEL_AGENT_BUDGET_RUB.get(name, 25.0)
            kwargs["agent_max_round_trips"] = 5
            kwargs["agent_max_files"] = 5
            kwargs["agent_max_file_tokens"] = 30000
        return AITunnelProvider(
            model_id=_AITUNNEL_MAP[name],
            provider_name=name,
            **kwargs,
        )
    if name in _DEEPSEEK_DIRECT_MAP:
        kwargs: dict = {}
        if name in _DEEPSEEK_HARD_TIMEOUT_SEC:
            kwargs["hard_timeout"] = _DEEPSEEK_HARD_TIMEOUT_SEC[name]
        if name in _DEEPSEEK_DISABLE_THINKING:
            kwargs["disable_thinking"] = True
        return DeepSeekProvider(
            model_id=_DEEPSEEK_DIRECT_MAP[name],
            provider_name=name,
            **kwargs,
        )
    raise ValueError(f"Unknown LLM provider: {name}")


__all__ = [
    "LLMProvider",
    "AITunnelProvider",
    "AnthropicProvider",
    "CascadingProvider",
    "DeepSeekProvider",
    "GeminiProvider",
    "MockProvider",
    "YandexProvider",
    "get_provider",
]
