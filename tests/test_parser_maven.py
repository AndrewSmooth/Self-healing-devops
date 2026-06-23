from pathlib import Path

from app.domain.parser.maven import parse_compile_errors

FIXTURE_LOG = Path(__file__).parent / "fixtures" / "broken-java" / "build.log"


def test_parses_bracket_format() -> None:
    errors = parse_compile_errors(FIXTURE_LOG.read_text())
    assert len(errors) == 1
    e = errors[0]
    assert e.file_rel_path.endswith("Calculator.java")
    assert e.line == 11
    assert e.column == 36
    assert "';'" in e.message


def test_deduplicates_repeated_lines() -> None:
    log = (
        "[ERROR] /x/Calculator.java:[11,36] ';' expected\n"
        "[ERROR] /x/Calculator.java:[11,36] ';' expected\n"
    )
    assert len(parse_compile_errors(log)) == 1


def test_legacy_format() -> None:
    log = "[ERROR] /repo/src/main/java/A.java:42: error: cannot find symbol\n"
    errors = parse_compile_errors(log)
    assert len(errors) == 1
    assert errors[0].line == 42
    assert "cannot find symbol" in errors[0].message


def test_repo_root_relative_path() -> None:
    log = "[ERROR] /home/build/proj/src/main/java/A.java:[5,1] x\n"
    errors = parse_compile_errors(log, repo_root="/home/build/proj")
    assert errors[0].file_rel_path == "src/main/java/A.java"
