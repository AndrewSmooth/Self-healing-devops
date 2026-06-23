from pathlib import Path

from app.domain.parser.surefire import (
    FailureKind,
    parse_test_failures,
    patches_touch_tests,
    resolve_test_seed_files,
)

FIXTURE = Path(__file__).parent / "fixtures" / "broken-tests"


def test_parses_failure_from_fixture() -> None:
    failures = parse_test_failures((FIXTURE / "build.log").read_text())
    assert len(failures) == 1
    f = failures[0]
    assert f.test_fqn == "com.example.CalculatorTest"
    assert f.method == "squareReturnsXSquared"
    assert f.kind == FailureKind.FAILURE
    assert "expected" in f.message.lower()


def test_parses_old_surefire_format() -> None:
    log = (
        "[ERROR] squareReturnsXSquared(com.example.CalculatorTest)  "
        "Time elapsed: 0.005 s  <<< FAILURE!\n"
    )
    failures = parse_test_failures(log)
    assert len(failures) == 1
    assert failures[0].test_fqn == "com.example.CalculatorTest"
    assert failures[0].method == "squareReturnsXSquared"


def test_parses_error_kind() -> None:
    log = (
        "[ERROR] com.example.FooTest.bar  Time elapsed: 0.01 s  <<< ERROR!\n"
        "java.lang.NullPointerException\n"
    )
    failures = parse_test_failures(log)
    assert len(failures) == 1
    assert failures[0].kind == FailureKind.ERROR
    assert "NullPointer" in failures[0].message


def test_deduplicates_within_one_log() -> None:
    one = "[ERROR] com.x.YT.m  Time elapsed: 0.0 s  <<< FAILURE!\n"
    log = one + one
    assert len(parse_test_failures(log)) == 1


def test_resolve_seed_files_picks_test_and_prod() -> None:
    failures = parse_test_failures((FIXTURE / "build.log").read_text())
    seeds = resolve_test_seed_files(FIXTURE, failures)
    assert "src/test/java/com/example/CalculatorTest.java" in seeds
    assert "src/main/java/com/example/Calculator.java" in seeds


def test_patches_touch_tests() -> None:
    assert patches_touch_tests(["src/test/java/X.java"]) is True
    assert patches_touch_tests(["src/main/java/X.java"]) is False
    assert patches_touch_tests(["src/main/java/X.java", "src/test/java/Y.java"]) is True
    assert patches_touch_tests([]) is False
