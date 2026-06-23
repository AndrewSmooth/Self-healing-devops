"""Parse Maven dependency-resolution failures.

Covers the patterns produced by maven-resolver / maven-enforcer when:
  - an artifact cannot be found (404 in repos, wrong version, typo);
  - a parent POM cannot be resolved;
  - dependency convergence fails (enforcer rule).

We extract structured `DependencyIssue` items so the LLM gets a tidy summary
on top of the raw log slice.
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass

if sys.version_info >= (3, 11):
    from enum import StrEnum
else:
    from enum import Enum

    class StrEnum(str, Enum):
        def __new__(cls, value):
            obj = str.__new__(cls, value)
            obj._value_ = value
            return obj

        def __str__(self) -> str:
            return str(self.value)


class DependencyIssueKind(StrEnum):
    ARTIFACT_NOT_FOUND = "ARTIFACT_NOT_FOUND"
    UNRESOLVABLE_PARENT = "UNRESOLVABLE_PARENT"
    CONVERGENCE = "CONVERGENCE"
    GENERIC_RESOLUTION = "GENERIC_RESOLUTION"


@dataclass(frozen=True)
class DependencyIssue:
    kind: DependencyIssueKind
    coordinate: str         # e.g. "com.foo:bar:jar:1.2.3" or as printed by Maven
    detail: str             # short human-readable detail


# Maven prints "Could not find artifact <groupId>:<artifactId>:<type>:<version> in <repo>"
_NOT_FOUND_RE = re.compile(
    r"Could not find artifact\s+(?P<coord>[\w\-.]+:[\w\-.]+:[\w\-.]+:[\w\-.+]+)"
    r"(?:\s+in\s+(?P<repo>\S+))?"
)

# "Non-resolvable parent POM for <groupId>:<artifactId>:<version>: ..."
_PARENT_RE = re.compile(
    r"Non-resolvable parent POM for\s+(?P<coord>[\w\-.]+:[\w\-.]+:[\w\-.+]+)"
)

# Enforcer dependency convergence:
# "Failed while enforcing releasability. The error(s) are [\nDependency convergence error for ..."
_CONVERGENCE_RE = re.compile(
    r"Dependency convergence error for\s+(?P<coord>[\w\-.]+:[\w\-.]+:[\w\-.+]+)"
)

# Generic fallback: "Could not resolve dependencies for project ..."
_GENERIC_RE = re.compile(
    r"Could not resolve dependencies for project\s+(?P<coord>\S+)"
)


def parse_dependency_errors(log: str) -> list[DependencyIssue]:
    """Best-effort extraction. More-specific patterns win; generic only fires
    when nothing else matches."""
    issues: list[DependencyIssue] = []
    seen: set[tuple[str, str]] = set()

    for m in _NOT_FOUND_RE.finditer(log):
        coord = m.group("coord")
        repo = m.group("repo") or "default"
        key = (DependencyIssueKind.ARTIFACT_NOT_FOUND.value, coord)
        if key in seen:
            continue
        seen.add(key)
        issues.append(
            DependencyIssue(
                kind=DependencyIssueKind.ARTIFACT_NOT_FOUND,
                coordinate=coord,
                detail=f"artifact missing in {repo}",
            )
        )

    for m in _PARENT_RE.finditer(log):
        coord = m.group("coord")
        key = (DependencyIssueKind.UNRESOLVABLE_PARENT.value, coord)
        if key in seen:
            continue
        seen.add(key)
        issues.append(
            DependencyIssue(
                kind=DependencyIssueKind.UNRESOLVABLE_PARENT,
                coordinate=coord,
                detail="parent POM cannot be resolved",
            )
        )

    for m in _CONVERGENCE_RE.finditer(log):
        coord = m.group("coord")
        key = (DependencyIssueKind.CONVERGENCE.value, coord)
        if key in seen:
            continue
        seen.add(key)
        issues.append(
            DependencyIssue(
                kind=DependencyIssueKind.CONVERGENCE,
                coordinate=coord,
                detail="version convergence violation (enforcer)",
            )
        )

    if not issues:
        for m in _GENERIC_RE.finditer(log):
            coord = m.group("coord")
            key = (DependencyIssueKind.GENERIC_RESOLUTION.value, coord)
            if key in seen:
                continue
            seen.add(key)
            issues.append(
                DependencyIssue(
                    kind=DependencyIssueKind.GENERIC_RESOLUTION,
                    coordinate=coord,
                    detail="generic resolution failure (see log)",
                )
            )

    return issues
