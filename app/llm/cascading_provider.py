"""Каскадный провайдер: эскалация дешёвой модели на более сильную.

Используется как итоговая логика приложения. На вход — список пар
(делегат, квота вызовов). Первые `quota` обращений идут к первому делегату,
следующие — ко второму и так далее. Когда план исчерпан, последующие вызовы
повторно адресуются последнему делегату.

Архитектурно это обычный `LLMProvider`: вызывающий код (`run_case`, рабочий
heal-цикл) не знает о каскаде и продолжает работать с единым объектом.
Делегаты сами решают, как именно сходить в свой API — параметры таймаутов,
тарификации и режима рассуждений остаются их собственными.

Типовое применение: первые две итерации — дешёвая модель (DeepSeek V4-Flash),
третья — более сильная (Claude Sonnet 4.6). Цель — снизить среднюю стоимость
восстановления, не теряя качества на сложных случаях, где дешёвой модели
не хватает.
"""
from __future__ import annotations

from app.llm.base import FixRequest, FixResponse, LLMProvider


class CascadingProvider(LLMProvider):
    """План эскалации — список (provider, max_calls).

    Args:
        plan: упорядоченный список делегатов с квотой вызовов каждому.
            Например, [(flash, 2), (claude, 1)] — первые два вызова уйдут
            к flash, третий и все последующие — к claude.
        name: короткое имя каскада для отчётов (`CaseResult.provider`).
    """

    def __init__(self, plan: list[tuple[LLMProvider, int]], *, name: str) -> None:
        if not plan:
            raise ValueError("CascadingProvider: plan не может быть пустым")
        if any(quota <= 0 for _, quota in plan):
            raise ValueError("CascadingProvider: все квоты должны быть > 0")
        self._plan = plan
        self._call_no = 0
        self.name = name
        # Сводный лейбл модели — конкатенация делегатов через "+".
        # В каждой итерации фактически использованная модель доезжает до
        # отчёта через FixResponse.model (см. propose_fix ниже).
        self.model = "+".join(p.model for p, _ in plan)

    def _pick(self) -> LLMProvider:
        """Выбрать делегата для текущего номера вызова (нумерация с 0)."""
        n = self._call_no
        for provider, quota in self._plan:
            if n < quota:
                return provider
            n -= quota
        # План исчерпан — продолжаем последним делегатом (фолбэк).
        return self._plan[-1][0]

    async def propose_fix(self, request: FixRequest) -> FixResponse:
        delegate = self._pick()
        self._call_no += 1
        response = await delegate.propose_fix(request)
        # Подмешиваем имя делегата к model, чтобы в отчёте было видно,
        # какая модель реально отвечала на каждой итерации (а не сводный
        # лейбл каскада). Формат "<provider_name>/<model_id>" уже принят
        # в run-логах раннера.
        response.model = f"{delegate.name}/{response.model}"
        return response

    def reset(self) -> None:
        """Сбрасывает счётчик вызовов. Runner вызывает в начале каждого кейса:
        иначе один экземпляр CascadingProvider, переживающий несколько кейсов,
        насчитает вызовы поверх первого кейса и эскалирует Claude уже на
        первой итерации следующего."""
        self._call_no = 0
        # Делегаты тоже могут хранить per-case state — пробрасываем.
        for delegate, _ in self._plan:
            delegate.reset()
