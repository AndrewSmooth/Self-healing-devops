from app.db.models import ErrorCategory
from app.domain.classifier import classify


def test_compile_error() -> None:
    log = "[ERROR] COMPILATION ERROR :\n[ERROR] /x/A.java:[1,1] ';' expected"
    assert classify(log) == ErrorCategory.COMPILE_ERROR


def test_dependency_conflict() -> None:
    log = "[ERROR] Failed to execute goal on project x: Could not resolve dependencies for ..."
    assert classify(log) == ErrorCategory.DEPENDENCY_CONFLICT


def test_test_failure() -> None:
    log = "[ERROR] Tests run: 5, Failures: 1\nFailed tests:\n  shouldDoX(...)"
    assert classify(log) == ErrorCategory.TEST_FAILURE


def test_unknown() -> None:
    assert classify("some unrelated output") == ErrorCategory.UNKNOWN


def test_deps_takes_priority_over_compile() -> None:
    log = "Could not resolve dependencies\n... cannot find symbol ..."
    assert classify(log) == ErrorCategory.DEPENDENCY_CONFLICT


def test_dependency_unresolved_property_in_version() -> None:
    """Регрессия на deps_06_unresolvable_property: Maven падает на этапе
    POM-validation с явной фразой 'must be a valid version but is', и до
    этого фикса classifier возвращал UNKNOWN → runner ставил UNSUPPORTED."""
    log = (
        "[ERROR] [ERROR] Some problems were encountered while processing the POMs:\n"
        "[ERROR] 'dependencies.dependency.version' for "
        "org.junit.jupiter:junit-jupiter:jar must be a valid version "
        "but is '${junit.version}'. @ line 17, column 22\n"
        "[ERROR] The build could not read 1 project -> [Help 1]"
    )
    assert classify(log) == ErrorCategory.DEPENDENCY_CONFLICT


def test_dependency_pom_validation_generic() -> None:
    """Любой POM-validation сбой ловится широким маркером."""
    log = (
        "Some problems were encountered while processing the POMs:\n"
        "  some pom problem"
    )
    assert classify(log) == ErrorCategory.DEPENDENCY_CONFLICT
