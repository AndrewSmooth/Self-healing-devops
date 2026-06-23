"""Apply FilePatches to a working tree and compute a combined unified diff.

Поддерживается два формата изменения файла:

- **full-file (старый)**: `FilePatch.new_content` содержит полное новое
  содержимое файла; оно записывается поверх. Простой и надёжный путь.

- **edits (новый, Aider-style)**: `FilePatch.edits` — список пар
  (search, replace), которые применяются по очереди как точные подстроки.
  Экономит выходные токены LLM в 5-10× на точечных правках. Требование
  уникальности search в файле защищает от случайной замены не того места.

Выбор делается per-patch: если у `FilePatch` непустой `edits`, идёт по новому
пути; иначе используется `new_content` как раньше. Это полная обратная
совместимость со старыми провайдерами.
"""
from __future__ import annotations

import difflib
from dataclasses import dataclass
from pathlib import Path

from app.llm.base import Edit, FilePatch


class PatchApplyError(ValueError):
    """Не удалось применить патч: search не найден, не уникален и т.п.

    Отдельный класс ошибки, чтобы runner мог отличить «модель вернула что-то
    неприменимое» (PatchApplyError) от иных проблем (FileNotFoundError и т.д.)
    и записать понятную причину в IterationRecord.rationale."""


@dataclass
class AppliedPatch:
    path: str
    diff: str
    created: bool  # True if the file didn't exist before


def apply_patches(repo_root: Path, patches: list[FilePatch]) -> list[AppliedPatch]:
    applied: list[AppliedPatch] = []
    for p in patches:
        target = repo_root / p.path
        existed = target.is_file()
        original = target.read_text(encoding="utf-8") if existed else ""
        new_content = _resolve_new_content(p, original)
        diff = _diff(original, new_content, p.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(new_content, encoding="utf-8")
        applied.append(AppliedPatch(path=p.path, diff=diff, created=not existed))
    return applied


def preview_patches(repo_root: Path, patches: list[FilePatch]) -> list[AppliedPatch]:
    """Compute diffs without writing anything to disk."""
    out: list[AppliedPatch] = []
    for p in patches:
        target = repo_root / p.path
        existed = target.is_file()
        original = target.read_text(encoding="utf-8") if existed else ""
        new_content = _resolve_new_content(p, original)
        diff = _diff(original, new_content, p.path)
        out.append(AppliedPatch(path=p.path, diff=diff, created=not existed))
    return out


def _resolve_new_content(p: FilePatch, original: str) -> str:
    """Развёртывает FilePatch в итоговое содержимое файла.

    Приоритет: если edits непуст — применяем search/replace последовательно;
    иначе используем new_content. Это позволяет провайдеру в edit-режиме
    отдавать смешанные ответы (часть файлов через edits, часть — полностью).
    """
    if p.edits:
        return apply_edits_to_text(original, p.edits, path=p.path)
    return p.new_content


def apply_edits_to_text(original: str, edits: list[Edit], *, path: str) -> str:
    """Применить последовательность search/replace к тексту.

    Каждый search должен встречаться в текущем (уже частично изменённом)
    тексте ровно один раз. Защита от случайной замены не того места —
    основной критерий надёжности этого формата.

    Raises:
        PatchApplyError: если search не найден или встречается больше одного
            раза. Сообщение содержит первые ~200 символов проблемного
            search, чтобы было видно, что именно модель пыталась найти.
    """
    current = original
    for idx, edit in enumerate(edits, start=1):
        if not edit.search:
            raise PatchApplyError(
                f"{path}: edit {idx}: пустой блок search. Модель должна "
                "указать существующий код, который нужно заменить."
            )
        count = current.count(edit.search)
        if count == 0:
            preview = edit.search if len(edit.search) <= 200 else edit.search[:200] + "…"
            raise PatchApplyError(
                f"{path}: edit {idx}: search не найден в файле. "
                "Возможная причина — модель скопировала фрагмент с ошибкой "
                "в отступах, переносах строк или пробелах. "
                f"Первые символы search: {preview!r}"
            )
        if count > 1:
            preview = edit.search if len(edit.search) <= 200 else edit.search[:200] + "…"
            raise PatchApplyError(
                f"{path}: edit {idx}: search найден {count} раз. "
                "Модель должна была расширить контекст search до уникального. "
                f"Первые символы search: {preview!r}"
            )
        current = current.replace(edit.search, edit.replace, 1)
    return current


def _diff(original: str, new_content: str, path: str) -> str:
    return "".join(
        difflib.unified_diff(
            original.splitlines(keepends=True),
            new_content.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
    )


def combined_diff(applied: list[AppliedPatch]) -> str:
    return "\n".join(a.diff for a in applied if a.diff)
