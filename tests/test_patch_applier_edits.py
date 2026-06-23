"""Тесты Aider-style search/replace edits в patch_applier.

Главные инварианты, которые проверяются:
- search должен встречаться РОВНО один раз. 0 → ошибка, >1 → ошибка.
- Несколько edits в одном файле применяются по очереди (последующий ищет
  в уже изменённом содержимом).
- Пустой replace = удаление участка.
- Полная замена через new_content по-прежнему работает (обратная совместимость).
- Когда patch содержит и edits, и new_content — приоритет у edits.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.domain.patch_applier import (
    PatchApplyError,
    apply_edits_to_text,
    apply_patches,
)
from app.llm.base import Edit, FilePatch


def test_simple_unique_search_replaced() -> None:
    original = "int x = 1;\nint y = 2;\n"
    edits = [Edit(search="int x = 1;", replace="int x = 42;")]
    out = apply_edits_to_text(original, edits, path="Foo.java")
    assert out == "int x = 42;\nint y = 2;\n"


def test_search_not_found_raises() -> None:
    with pytest.raises(PatchApplyError) as ei:
        apply_edits_to_text(
            "int x = 1;\n",
            [Edit(search="int z = 9;", replace="int z = 10;")],
            path="Foo.java",
        )
    assert "не найден" in str(ei.value)
    assert "Foo.java" in str(ei.value)


def test_search_non_unique_raises() -> None:
    original = "int x = 1;\nint x = 1;\n"
    with pytest.raises(PatchApplyError) as ei:
        apply_edits_to_text(
            original,
            [Edit(search="int x = 1;", replace="int x = 42;")],
            path="Foo.java",
        )
    assert "найден 2 раз" in str(ei.value)


def test_empty_search_raises() -> None:
    with pytest.raises(PatchApplyError):
        apply_edits_to_text(
            "any",
            [Edit(search="", replace="x")],
            path="Foo.java",
        )


def test_empty_replace_deletes_block() -> None:
    out = apply_edits_to_text(
        "int x = 1;\nint y = 2;\n",
        [Edit(search="int x = 1;\n", replace="")],
        path="Foo.java",
    )
    assert out == "int y = 2;\n"


def test_multiple_edits_applied_in_order() -> None:
    """Второй edit ищет уже в изменённом тексте — проверяем явно."""
    original = "A\nB\nC\n"
    edits = [
        Edit(search="A\nB\n", replace="A1\nB\n"),  # после: A1\nB\nC\n
        Edit(search="B\nC\n", replace="B1\nC1\n"),  # после: A1\nB1\nC1\n
    ]
    out = apply_edits_to_text(original, edits, path="x")
    assert out == "A1\nB1\nC1\n"


def test_whitespace_must_match_exactly() -> None:
    """Подмена табов на пробелы или лишний хвостовой пробел = search not found."""
    # Tab в исходнике, пробелы в search — не должно совпасть.
    original = "\tif (x) return 1;\n"
    with pytest.raises(PatchApplyError):
        apply_edits_to_text(
            original,
            [Edit(search="    if (x) return 1;", replace="    if (x) return 2;")],
            path="Foo.java",
        )


def test_full_apply_patches_with_edits(tmp_path: Path) -> None:
    """Интеграционный путь: apply_patches пишет файл и возвращает diff."""
    src = tmp_path / "Foo.java"
    src.write_text("int x = 1;\nint y = 2;\n", encoding="utf-8")
    patches = [
        FilePatch(
            path="Foo.java",
            rationale="t",
            edits=[Edit(search="int x = 1;", replace="int x = 42;")],
        )
    ]
    applied = apply_patches(tmp_path, patches)
    assert len(applied) == 1
    assert "int x = 42;" in src.read_text(encoding="utf-8")
    assert applied[0].diff  # должен быть непустой unified diff


def test_full_apply_patches_falls_back_to_new_content(tmp_path: Path) -> None:
    """Если edits пуст — работает старый new_content путь (обратная совместимость)."""
    src = tmp_path / "Foo.java"
    src.write_text("OLD\n", encoding="utf-8")
    patches = [FilePatch(path="Foo.java", rationale="t", new_content="NEW\n")]
    applied = apply_patches(tmp_path, patches)
    assert src.read_text(encoding="utf-8") == "NEW\n"
    assert applied[0].diff


def test_edits_take_priority_over_new_content(tmp_path: Path) -> None:
    """При обоих заполненных полях приоритет у edits (явное намерение модели)."""
    src = tmp_path / "Foo.java"
    src.write_text("int x = 1;\n", encoding="utf-8")
    patches = [
        FilePatch(
            path="Foo.java",
            rationale="t",
            new_content="ENTIRELY DIFFERENT\n",
            edits=[Edit(search="int x = 1;", replace="int x = 99;")],
        )
    ]
    apply_patches(tmp_path, patches)
    # Победил edits, а не new_content.
    assert src.read_text(encoding="utf-8") == "int x = 99;\n"


def test_apply_error_propagates_through_apply_patches(tmp_path: Path) -> None:
    """Ошибка в одном edit-блоке должна подниматься как PatchApplyError."""
    src = tmp_path / "Foo.java"
    src.write_text("ORIGINAL\n", encoding="utf-8")
    patches = [
        FilePatch(
            path="Foo.java",
            rationale="t",
            edits=[Edit(search="MISSING", replace="x")],
        )
    ]
    with pytest.raises(PatchApplyError):
        apply_patches(tmp_path, patches)
