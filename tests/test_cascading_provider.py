"""Тесты CascadingProvider.

Главная проверка — что reset() корректно сбрасывает per-case счётчик. Без
этого один экземпляр CascadingProvider, переживающий несколько кейсов в
рамках одного benchmark-прогона, начинает эскалировать со второго кейса
на самой первой итерации (фактический инцидент в
results/20260607-094927-cascade-flash-claude.json).
"""
from __future__ import annotations

import asyncio

import pytest

from app.llm.base import FixRequest, FixResponse, LLMProvider
from app.llm.cascading_provider import CascadingProvider


class _Stub(LLMProvider):
    """Имитация провайдера: запоминает количество принятых вызовов."""

    def __init__(self, name: str, model: str) -> None:
        self.name = name
        self.model = model
        self.calls = 0

    async def propose_fix(self, request: FixRequest) -> FixResponse:
        self.calls += 1
        return FixResponse(
            patches=[],
            rationale="",
            input_tokens=10,
            output_tokens=5,
            cost_usd=0.0,
            model=self.model,
        )


def _dummy_request() -> FixRequest:
    return FixRequest(
        error_category="TEST_FAILURE",
        error_log="",
        files=[],
        project_tree="",
    )


def test_plan_dispatches_first_two_to_primary_then_secondary() -> None:
    primary = _Stub("flash", "deepseek-v4-flash")
    secondary = _Stub("claude", "claude-sonnet-4.6")
    cascade = CascadingProvider(
        plan=[(primary, 2), (secondary, 1)],
        name="cascade-test",
    )

    for _ in range(3):
        asyncio.run(cascade.propose_fix(_dummy_request()))

    assert primary.calls == 2
    assert secondary.calls == 1


def test_dispatch_falls_back_to_last_delegate_after_plan_exhausted() -> None:
    primary = _Stub("flash", "deepseek-v4-flash")
    secondary = _Stub("claude", "claude-sonnet-4.6")
    cascade = CascadingProvider(plan=[(primary, 1), (secondary, 1)], name="x")

    # План: 1 primary + 1 secondary; 5 вызовов = 1 primary + 4 secondary.
    for _ in range(5):
        asyncio.run(cascade.propose_fix(_dummy_request()))

    assert primary.calls == 1
    assert secondary.calls == 4


def test_reset_restores_dispatch_to_primary() -> None:
    """Регрессия: без reset() второй "кейс" сразу шёл бы в secondary."""
    primary = _Stub("flash", "deepseek-v4-flash")
    secondary = _Stub("claude", "claude-sonnet-4.6")
    cascade = CascadingProvider(plan=[(primary, 2), (secondary, 1)], name="x")

    # Первый "кейс": исчерпали план до конца — 2 primary + 1 secondary.
    for _ in range(3):
        asyncio.run(cascade.propose_fix(_dummy_request()))
    assert primary.calls == 2 and secondary.calls == 1
    cascade.reset()

    # Второй "кейс": первая итерация ОБЯЗАНА снова уйти к primary.
    asyncio.run(cascade.propose_fix(_dummy_request()))

    assert primary.calls == 3, (
        "После reset() первая итерация второго кейса должна была попасть "
        "к primary, но она ушла к secondary — счётчик не сбросился."
    )
    assert secondary.calls == 1


def test_response_model_carries_delegate_name() -> None:
    """В отчёте видно, какая модель отвечала на каждой итерации."""
    primary = _Stub("flash", "deepseek-v4-flash")
    secondary = _Stub("claude", "claude-sonnet-4.6")
    cascade = CascadingProvider(plan=[(primary, 1), (secondary, 1)], name="x")

    r1 = asyncio.run(cascade.propose_fix(_dummy_request()))
    r2 = asyncio.run(cascade.propose_fix(_dummy_request()))

    assert r1.model == "flash/deepseek-v4-flash"
    assert r2.model == "claude/claude-sonnet-4.6"


def test_empty_plan_rejected() -> None:
    with pytest.raises(ValueError):
        CascadingProvider(plan=[], name="x")


def test_zero_quota_rejected() -> None:
    p = _Stub("flash", "m")
    with pytest.raises(ValueError):
        CascadingProvider(plan=[(p, 0)], name="x")
