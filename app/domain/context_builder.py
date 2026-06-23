"""Build the context that gets sent to the LLM for a fix attempt.

v1 strategy (kept deliberately cheap, see ADR-004):
  1. Project tree (capped).
  2. pom.xml contents.
  3. Files implicated by the parser + their direct imports (regex `^import`).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from app.llm.base import FileSnapshot

_IMPORT_RE = re.compile(r"^\s*import\s+(?:static\s+)?([\w.]+);", re.MULTILINE)
_PACKAGE_RE = re.compile(r"^\s*package\s+([\w.]+);", re.MULTILINE)

# Skip noise when walking the tree
_SKIP_DIRS = {".git", "target", "build", ".idea", ".vscode", "node_modules", ".mvn"}


@dataclass
class BuiltContext:
    project_tree: str
    pom_xml: str | None
    files: list[FileSnapshot]


def build_context(
    repo_root: Path,
    seed_files: list[str],
    *,
    tree_max_entries: int = 200,
    log_excerpt_size: int = 8000,  # noqa: ARG001 — kept for parity with callers
) -> BuiltContext:
    project_tree = _render_tree(repo_root, tree_max_entries)
    pom = _read_optional(repo_root / "pom.xml")

    collected: dict[str, FileSnapshot] = {}
    for rel in seed_files:
        _collect_with_imports(repo_root, rel, collected)

    return BuiltContext(
        project_tree=project_tree,
        pom_xml=pom,
        files=list(collected.values()),
    )


def _render_tree(root: Path, cap: int) -> str:
    entries: list[str] = []
    for path in sorted(root.rglob("*")):
        if any(part in _SKIP_DIRS for part in path.relative_to(root).parts):
            continue
        if path.is_file():
            entries.append(str(path.relative_to(root)).replace("\\", "/"))
            if len(entries) >= cap:
                entries.append(f"... (truncated at {cap} files)")
                break
    return "\n".join(entries)


def _read_optional(path: Path) -> str | None:
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8", errors="replace")


def _collect_with_imports(
    repo_root: Path, rel_path: str, out: dict[str, FileSnapshot]
) -> None:
    rel_path = rel_path.replace("\\", "/")
    if rel_path in out:
        return
    abs_path = repo_root / rel_path
    if not abs_path.is_file():
        return
    content = abs_path.read_text(encoding="utf-8", errors="replace")
    out[rel_path] = FileSnapshot(path=rel_path, content=content)

    # Resolve direct imports that point to files inside this repo
    for imp in _IMPORT_RE.findall(content):
        candidate = _java_import_to_path(repo_root, imp)
        if candidate and candidate not in out:
            out[candidate] = FileSnapshot(
                path=candidate,
                content=(repo_root / candidate).read_text(encoding="utf-8", errors="replace"),
            )


def _java_import_to_path(repo_root: Path, fqn: str) -> str | None:
    """Try `src/main/java/<...>.java` then `src/test/java/<...>.java`."""
    rel = fqn.replace(".", "/") + ".java"
    for prefix in ("src/main/java", "src/test/java"):
        candidate = repo_root / prefix / rel
        if candidate.is_file():
            return f"{prefix}/{rel}"
    return None
