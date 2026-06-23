from pathlib import Path

from app.domain.parser.dependency import (
    DependencyIssueKind,
    parse_dependency_errors,
)

FIXTURE_LOG = Path(__file__).parent / "fixtures" / "broken-deps" / "build.log"


def test_parses_artifact_not_found_from_fixture() -> None:
    issues = parse_dependency_errors(FIXTURE_LOG.read_text())
    assert len(issues) == 1
    i = issues[0]
    assert i.kind == DependencyIssueKind.ARTIFACT_NOT_FOUND
    assert i.coordinate == "org.junit.jupiter:junit-jupiter:jar:99.99.99"
    assert "central" in i.detail


def test_deduplicates_repeated_lines() -> None:
    log = (
        "[ERROR] Could not find artifact org.foo:bar:jar:1.0 in central\n"
        "[ERROR] Could not find artifact org.foo:bar:jar:1.0 in central\n"
    )
    assert len(parse_dependency_errors(log)) == 1


def test_unresolvable_parent_pom() -> None:
    log = "[FATAL] Non-resolvable parent POM for com.x:y:1.2.3: Could not find artifact..."
    issues = parse_dependency_errors(log)
    assert len(issues) == 1
    assert issues[0].kind == DependencyIssueKind.UNRESOLVABLE_PARENT
    assert issues[0].coordinate == "com.x:y:1.2.3"


def test_convergence_error() -> None:
    log = "Dependency convergence error for org.foo:bar:1.0 paths to dependency are..."
    issues = parse_dependency_errors(log)
    assert len(issues) == 1
    assert issues[0].kind == DependencyIssueKind.CONVERGENCE


def test_generic_fallback_only_when_no_specific_match() -> None:
    log = "[ERROR] Could not resolve dependencies for project com.x:y:jar:1.0: <stuff>"
    issues = parse_dependency_errors(log)
    assert len(issues) == 1
    assert issues[0].kind == DependencyIssueKind.GENERIC_RESOLUTION


def test_specific_match_suppresses_generic() -> None:
    log = (
        "[ERROR] Could not resolve dependencies for project com.x:y:jar:1.0: "
        "Could not find artifact com.foo:bar:jar:9.9.9 in central (https://repo1.maven.org)"
    )
    issues = parse_dependency_errors(log)
    assert len(issues) == 1
    assert issues[0].kind == DependencyIssueKind.ARTIFACT_NOT_FOUND
