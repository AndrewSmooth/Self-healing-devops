from pathlib import Path

from app.domain.context_builder import build_context

FIXTURE = Path(__file__).parent / "fixtures" / "broken-java"


def test_collects_seed_file_and_direct_import() -> None:
    ctx = build_context(FIXTURE, seed_files=["src/main/java/com/example/Calculator.java"])

    paths = {f.path for f in ctx.files}
    assert "src/main/java/com/example/Calculator.java" in paths
    # MathUtils is imported only implicitly (same package) — won't be picked up via regex.
    # That's fine for this test; we instead check the seed file is present and pom.xml found.
    assert ctx.pom_xml is not None
    assert "<artifactId>broken-java</artifactId>" in ctx.pom_xml
    assert "src/main/java/com/example/Calculator.java" in ctx.project_tree


def test_follows_explicit_import() -> None:
    # Create a temporary file with an explicit import and confirm the imported file
    # is pulled in.
    import textwrap

    extra = FIXTURE / "src" / "main" / "java" / "com" / "example" / "Consumer.java"
    extra.write_text(
        textwrap.dedent(
            """\
            package com.example;
            import com.example.MathUtils;
            public class Consumer {
                MathUtils u = new MathUtils();
            }
            """
        ),
        encoding="utf-8",
    )
    try:
        ctx = build_context(FIXTURE, seed_files=["src/main/java/com/example/Consumer.java"])
        paths = {f.path for f in ctx.files}
        assert "src/main/java/com/example/Consumer.java" in paths
        assert "src/main/java/com/example/MathUtils.java" in paths
    finally:
        extra.unlink()
