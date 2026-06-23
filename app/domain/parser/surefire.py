"""Parse JUnit/Surefire test failures from the raw `mvn test` log.

We avoid relying on the XML reports (TARGET/surefire-reports/*.xml) because in CI we
only get stdout/stderr. Surefire prints a stable summary block we can match against.
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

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


class FailureKind(StrEnum):
    FAILURE = "FAILURE"   # assertion failed
    ERROR = "ERROR"       # exception thrown


@dataclass(frozen=True)
class TestFailure:
    test_fqn: str          # com.example.CalculatorTest
    method: str            # squareReturnsXSquared
    kind: FailureKind
    message: str           # short detail (e.g. "expected: <9> but was: <6>")


# Surefire prints failures as:
#   [ERROR] com.example.CalculatorTest.squareReturnsXSquared  Time elapsed: 0.005 s  <<< FAILURE!
# (older format)
#   [ERROR] squareReturnsXSquared(com.example.CalculatorTest)  Time elapsed: 0.005 s  <<< FAILURE!
_HEADER_RE = re.compile(
    r"\[ERROR\]\s+"
    r"(?:"
    r"(?P<fqn1>[\w.]+)\.(?P<method1>\w+)"             # new format: FQN.method
    r"|"
    r"(?P<method2>\w+)\((?P<fqn2>[\w.]+)\)"            # old format: method(FQN)
    r")"
    r"\s+Time elapsed:.*?<<<\s+(?P<kind>FAILURE|ERROR)!"
)


def parse_test_failures(log: str) -> list[TestFailure]:
    """Best-effort extraction. Deduplicates by (fqn, method)."""
    results: list[TestFailure] = []
    seen: set[tuple[str, str]] = set()
    lines = log.splitlines()

    for idx, line in enumerate(lines):
        m = _HEADER_RE.search(line)
        if not m:
            continue
        fqn = m.group("fqn1") or m.group("fqn2")
        method = m.group("method1") or m.group("method2")
        key = (fqn, method)
        if key in seen:
            continue
        seen.add(key)

        kind = FailureKind(m.group("kind"))
        message = _first_message_after(lines, idx)
        results.append(
            TestFailure(test_fqn=fqn, method=method, kind=kind, message=message)
        )

    return results


def _first_message_after(lines: list[str], idx: int) -> str:
    """Pull the first non-trivial detail line after a Surefire failure header."""
    for j in range(idx + 1, min(idx + 8, len(lines))):
        s = lines[j].strip()
        if not s:
            continue
        # Skip stacktrace frames; we want the assertion message itself.
        if s.startswith("at "):
            continue
        # Trim "[ERROR] " prefix if Surefire prepended it
        if s.startswith("[ERROR]"):
            s = s[len("[ERROR]") :].strip()
        return s[:300]
    return ""


def resolve_test_seed_files(repo_root: Path, failures: list[TestFailure]) -> list[str]:
    """Map test failures to repo-relative paths the LLM should see.

    For each failure we include:
      - the test file itself: src/test/java/<fqn>.java
      - the production class under test (heuristic: strip trailing `Test`/`Tests`)
        if such a file exists: src/main/java/<prod-fqn>.java
    """
    out: list[str] = []
    seen: set[str] = set()

    def maybe_add(rel: str) -> None:
        if rel in seen:
            return
        if (repo_root / rel).is_file():
            seen.add(rel)
            out.append(rel)

    for f in failures:
        test_rel = "src/test/java/" + f.test_fqn.replace(".", "/") + ".java"
        maybe_add(test_rel)

        prod_fqn = re.sub(r"Tests?$", "", f.test_fqn)
        if prod_fqn and prod_fqn != f.test_fqn:
            prod_rel = "src/main/java/" + prod_fqn.replace(".", "/") + ".java"
            maybe_add(prod_rel)

    return sorted(out)


def patches_touch_tests(paths: list[str]) -> bool:
    """True if any patch is to a test source file (Maven convention)."""
    return any(p.startswith("src/test/") for p in paths)
