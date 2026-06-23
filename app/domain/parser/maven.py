"""Parse Maven build logs.

Targets two patterns produced by maven-compiler-plugin (3.x and 4.x):

  [ERROR] /abs/path/to/File.java:[23,17] cannot find symbol
  [ERROR] /abs/path/to/File.java:[23,17] ';' expected

and the older format without brackets:

  [ERROR] /abs/path/to/File.java:23: error: cannot find symbol
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath


@dataclass(frozen=True)
class CompileError:
    file_abs_path: str          # path as it appears in the log
    file_rel_path: str          # path relative to repo root (if known)
    line: int
    column: int | None
    message: str


_BRACKET_RE = re.compile(
    r"\[ERROR\]\s+(?P<path>[^:\s]+\.java):\[(?P<line>\d+),(?P<col>\d+)\]\s+(?P<msg>.+)"
)
_LEGACY_RE = re.compile(
    r"\[ERROR\]\s+(?P<path>[^:\s]+\.java):(?P<line>\d+):(?:\d+:)?\s*(?:error:\s*)?(?P<msg>.+)"
)


def parse_compile_errors(log: str, repo_root: str | None = None) -> list[CompileError]:
    """Extract compile errors from a Maven log.

    `repo_root` is used to compute the file path relative to the repo. If not
    provided or the file is not under it, file_rel_path falls back to the basename.
    """
    errors: list[CompileError] = []
    seen: set[tuple[str, int, str]] = set()

    for line in log.splitlines():
        m = _BRACKET_RE.search(line) or _LEGACY_RE.search(line)
        if not m:
            continue

        path = m.group("path")
        line_no = int(m.group("line"))
        col = int(m.group("col")) if "col" in m.groupdict() and m.group("col") else None
        msg = m.group("msg").strip()

        key = (path, line_no, msg)
        if key in seen:
            continue
        seen.add(key)

        rel = _to_relative(path, repo_root)
        errors.append(
            CompileError(
                file_abs_path=path,
                file_rel_path=rel,
                line=line_no,
                column=col,
                message=msg,
            )
        )

    return errors


def _to_relative(abs_path: str, repo_root: str | None) -> str:
    # Normalise to forward slashes for cross-platform comparison
    p = PurePosixPath(abs_path.replace("\\", "/"))
    if repo_root:
        root = PurePosixPath(repo_root.replace("\\", "/"))
        try:
            return str(p.relative_to(root))
        except ValueError:
            pass
    # Fallback: strip everything up to "src/" if present (typical Maven layout)
    parts = p.parts
    if "src" in parts:
        idx = parts.index("src")
        return "/".join(parts[idx:])
    return p.name
