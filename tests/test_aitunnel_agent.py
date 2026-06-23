"""Unit-тесты агент-режима в AITunnelProvider.

Проверяем не сам сетевой вызов (его мокаем), а логику лимитов:
- read_file отдаёт ошибку для путей вне available_files;
- max files перестаёт пускать после N файлов;
- слишком большой файл получает отказ;
- повторный запрос того же файла отвергается.

Сам agent loop здесь не гоняем — он сетевой; интеграцию проверим живым
прогоном на 1-2 кейсах.
"""
from __future__ import annotations

import pytest

from app.llm.aitunnel_provider import AITunnelProvider


@pytest.fixture
def provider(monkeypatch):
    # AITUNNEL_API_KEY проверяется в конструкторе. Мокаем настройки чтобы
    # не требовать .env при unit-тестах.
    from app.config import Settings

    def _fake_settings(*a, **kw):
        return Settings(
            database_url="postgresql://x",
            database_url_async="postgresql+asyncpg://x",
            aitunnel_api_key="dummy",
        )

    monkeypatch.setattr("app.llm.aitunnel_provider.get_settings", _fake_settings)
    return AITunnelProvider(
        model_id="claude-sonnet-4.6",
        provider_name="aitunnel-claude-agent",
        agent_mode=True,
        agent_max_files=2,
        agent_max_file_tokens=1000,  # 4000 chars
    )


def test_serve_read_file_returns_content_for_valid_path(provider) -> None:
    available = {"a.java": 100}
    contents = {"a.java": "class A {}"}
    files_read: list[str] = []
    out = provider._serve_read_file(
        path="a.java",
        available_map=available,
        path_to_content=contents,
        files_read=files_read,
    )
    assert out == "class A {}"
    assert files_read == ["a.java"]


def test_serve_read_file_rejects_unknown_path(provider) -> None:
    out = provider._serve_read_file(
        path="not-here.java",
        available_map={"a.java": 100},
        path_to_content={"a.java": "x"},
        files_read=[],
    )
    assert "not in the available files list" in out


def test_serve_read_file_rejects_duplicate_path(provider) -> None:
    out = provider._serve_read_file(
        path="a.java",
        available_map={"a.java": 100},
        path_to_content={"a.java": "x"},
        files_read=["a.java"],
    )
    assert "already read" in out


def test_serve_read_file_rejects_when_max_files_reached(provider) -> None:
    out = provider._serve_read_file(
        path="c.java",
        available_map={"a.java": 1, "b.java": 1, "c.java": 1},
        path_to_content={"a.java": "x", "b.java": "y", "c.java": "z"},
        files_read=["a.java", "b.java"],  # уже 2 = max
    )
    assert "max files limit" in out


def test_serve_read_file_rejects_too_large_file(provider) -> None:
    # agent_max_file_tokens=1000 → 4000 chars порог
    huge_chars = 5000
    out = provider._serve_read_file(
        path="huge.java",
        available_map={"huge.java": huge_chars},
        path_to_content={"huge.java": "x" * huge_chars},
        files_read=[],
    )
    assert "too large" in out


def test_serve_read_file_handles_missing_content(provider) -> None:
    """Файл есть в available_map, но не передан в path_to_content."""
    out = provider._serve_read_file(
        path="ghost.java",
        available_map={"ghost.java": 100},
        path_to_content={},
        files_read=[],
    )
    assert "not loadable" in out


def test_serve_read_file_falls_back_to_workspace(provider, tmp_path) -> None:
    """Файл в available_map, нет в path_to_content, но есть на диске —
    должен подгрузиться через workspace_root."""
    src = tmp_path / "src" / "Foo.java"
    src.parent.mkdir(parents=True)
    src.write_text("class Foo {}", encoding="utf-8")
    out = provider._serve_read_file(
        path="src/Foo.java",
        available_map={"src/Foo.java": 100},
        path_to_content={},  # не предзагружен
        files_read=[],
        workspace_root=tmp_path,
    )
    assert out == "class Foo {}"


def test_serve_read_file_rejects_path_outside_workspace(provider, tmp_path) -> None:
    """Защита от path traversal: '../something' не должен читаться."""
    out = provider._serve_read_file(
        path="../etc/passwd",
        available_map={"../etc/passwd": 100},
        path_to_content={},
        files_read=[],
        workspace_root=tmp_path,
    )
    assert "outside the workspace" in out


def test_serve_read_file_missing_on_disk_returns_error(provider, tmp_path) -> None:
    """Файл в available_map но не существует на диске → понятная ошибка,
    не silent None."""
    out = provider._serve_read_file(
        path="src/Ghost.java",
        available_map={"src/Ghost.java": 100},
        path_to_content={},
        files_read=[],
        workspace_root=tmp_path,
    )
    assert "not found in workspace" in out


def test_approx_tokens_estimates_message_size() -> None:
    """Базовая оценка размера messages: chars // 4 по контенту всех сообщений."""
    from app.llm.aitunnel_provider import _approx_tokens

    messages = [
        {"role": "system", "content": "x" * 400},   # ~100 токенов
        {"role": "user", "content": "y" * 800},     # ~200 токенов
    ]
    assert _approx_tokens(messages) == 300
    # Также покрытие edge case: пустые messages → 0
    assert _approx_tokens([]) == 0
    # И content=None в одном из сообщений — не должен ронять
    assert _approx_tokens([{"role": "assistant"}]) == 0
