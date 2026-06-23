"""Lightweight error classification based on raw build log text.

The strategy is intentionally heuristic for v1 — keyword + section matching.
On v2 we can promote this to an LLM-driven classifier if needed.
"""
from __future__ import annotations

from app.db.models import ErrorCategory


_DEPENDENCY_MARKERS = (
    "Could not resolve dependencies",
    "Failed to collect dependencies",
    "Dependency convergence error",
    "[ERROR] Failed to execute goal on project",
    "Could not find artifact",
    "Non-resolvable parent POM",
    # POM-validation сбои до фазы dependency-resolution. Сюда попадают:
    # - unresolved property в version (например <version>${junit.version}</version>);
    # - malformed groupId/artifactId/scope;
    # - missing required fields.
    # Все они касаются конфигурации зависимостей в pom.xml → DEPENDENCY_CONFLICT.
    "Some problems were encountered while processing the POMs",
    "The build could not read",
    "must be a valid version but is",
)

_TEST_MARKERS = (
    "Failed tests:",
    "Tests in error:",
    "[ERROR] Tests run:",
    "There are test failures.",
    # "surefire" alone false-positives on any Maven log that references the
    # plugin in a goal descriptor. Require the goal-execution phrasing.
    "maven-surefire-plugin:",
)

_QUALITY_MARKERS = (
    "maven-checkstyle-plugin",
    "Checkstyle violation",
    "Checkstyle violations",
    "maven-spotbugs-plugin",
    "SpotBugs Bug",
    "spotbugs:check",
    "license-maven-plugin",
)

_COMPILE_MARKERS = (
    "COMPILATION ERROR",
    "Failed to execute goal org.apache.maven.plugins:maven-compiler-plugin",
    "cannot find symbol",
    "';' expected",
    "class, interface, enum, or record expected",
    "incompatible types",
    "package does not exist",
)


def classify(log: str) -> ErrorCategory:
    """Best-effort classification. Order: deps > quality > compile > test.

    Quality plugins (Checkstyle/SpotBugs/license) log many `[ERROR]` lines that
    visually look like compile errors; we don't support fixing those in v1, so
    we mark them UNKNOWN before the compile/test heuristics can grab them.
    """
    if any(marker in log for marker in _DEPENDENCY_MARKERS):
        return ErrorCategory.DEPENDENCY_CONFLICT
    if any(marker in log for marker in _QUALITY_MARKERS):
        # Out of scope for v1; treat as UNKNOWN so the runner abandons rather than
        # asking the LLM to "fix" style issues it shouldn't touch.
        return ErrorCategory.UNKNOWN
    if any(marker in log for marker in _COMPILE_MARKERS):
        return ErrorCategory.COMPILE_ERROR
    if any(marker in log for marker in _TEST_MARKERS):
        return ErrorCategory.TEST_FAILURE
    return ErrorCategory.UNKNOWN
