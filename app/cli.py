"""CLI for testing the heal pipeline locally, without GitLab.

Usage:
    python -m app.cli fix --log path/to/build.log --repo path/to/repo
    python -m app.cli fix --log build.log --repo ./repo --apply
    python -m app.cli fix --log build.log --repo ./repo --provider gemini
"""
from __future__ import annotations

import asyncio
import difflib
from pathlib import Path

import typer
from rich.console import Console
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table

from app.db.models import ErrorCategory
from app.domain.classifier import classify
from app.domain.context_builder import build_context
from app.domain.parser.dependency import parse_dependency_errors
from app.domain.parser.maven import parse_compile_errors
from app.domain.parser.surefire import parse_test_failures, resolve_test_seed_files
from app.llm import get_provider
from app.llm.base import FixRequest

app = typer.Typer(help="Self-healing CI/CD local tools", no_args_is_help=True)
console = Console()


@app.command()
def parse(
    log: Path = typer.Option(..., exists=True, readable=True, help="Path to a Maven build log"),
    repo: Path = typer.Option(None, help="Optional repo root to compute relative paths"),
) -> None:
    """Parse + classify a build log without calling any LLM (cheap debug)."""
    log_text = log.read_text(encoding="utf-8", errors="replace")
    category = classify(log_text)
    console.print(f"[bold]Error category:[/] {category.value}")

    if category == ErrorCategory.DEPENDENCY_CONFLICT:
        issues = parse_dependency_errors(log_text)
        if not issues:
            console.print("[yellow]No dependency issues parsed.[/]")
            return
        table = Table(title="Parsed dependency issues")
        table.add_column("Kind")
        table.add_column("Coordinate")
        table.add_column("Detail")
        for i in issues:
            table.add_row(i.kind.value, i.coordinate, i.detail)
        console.print(table)
        return

    if category == ErrorCategory.TEST_FAILURE:
        failures = parse_test_failures(log_text)
        if not failures:
            console.print("[yellow]No test failures parsed.[/]")
            return
        table = Table(title="Parsed test failures")
        table.add_column("Kind")
        table.add_column("Test FQN")
        table.add_column("Method")
        table.add_column("Message")
        for f in failures:
            table.add_row(f.kind.value, f.test_fqn, f.method, f.message)
        console.print(table)
        if repo:
            seeds = resolve_test_seed_files(repo, failures)
            console.print(f"[dim]Resolved seed files in repo: {seeds}[/]")
        return

    errors = parse_compile_errors(log_text, repo_root=str(repo) if repo else None)
    if not errors:
        console.print("[yellow]No compile errors parsed.[/]")
        return
    table = Table(title="Parsed compile errors")
    table.add_column("File")
    table.add_column("Line", justify="right")
    table.add_column("Message")
    for e in errors:
        table.add_row(e.file_rel_path, str(e.line), e.message)
    console.print(table)


@app.command()
def fix(
    log: Path = typer.Option(..., exists=True, readable=True, help="Path to a Maven build log"),
    repo: Path = typer.Option(..., exists=True, file_okay=False, help="Path to the Java repo"),
    provider: str = typer.Option(
        None, help="Override LLM provider (anthropic | gemini)"
    ),
    apply: bool = typer.Option(False, help="Write patches to disk (default: dry-run)"),
    log_excerpt: int = typer.Option(
        8000, help="Max characters of the log to send to the LLM"
    ),
) -> None:
    """End-to-end PoC: parse log → build context → call LLM → print/apply patches."""
    log_text = log.read_text(encoding="utf-8", errors="replace")
    repo = repo.resolve()

    category = classify(log_text)
    console.print(Panel.fit(f"[bold]Error category:[/] {category.value}"))

    seed_files: list[str] = []
    extra_context: dict = {}

    if category == ErrorCategory.COMPILE_ERROR:
        errors = parse_compile_errors(log_text, repo_root=str(repo))
        if errors:
            table = Table(title="Parsed compile errors")
            table.add_column("File")
            table.add_column("Line", justify="right")
            table.add_column("Message")
            for e in errors:
                table.add_row(e.file_rel_path, str(e.line), e.message)
            console.print(table)
        seed_files = sorted({e.file_rel_path for e in errors})
        if not seed_files:
            console.print("[red]No compile errors parsed; aborting.[/]")
            raise typer.Exit(1)
    elif category == ErrorCategory.DEPENDENCY_CONFLICT:
        issues = parse_dependency_errors(log_text)
        if issues:
            table = Table(title="Parsed dependency issues")
            table.add_column("Kind")
            table.add_column("Coordinate")
            table.add_column("Detail")
            for i in issues:
                table.add_row(i.kind.value, i.coordinate, i.detail)
            console.print(table)
        else:
            console.print("[yellow]No structured issues parsed; sending pom.xml + log only.[/]")
        extra_context = {
            "dependency_issues": [
                {"kind": i.kind.value, "coordinate": i.coordinate, "detail": i.detail}
                for i in issues
            ]
        }
    elif category == ErrorCategory.TEST_FAILURE:
        failures = parse_test_failures(log_text)
        if failures:
            table = Table(title="Parsed test failures")
            table.add_column("Test FQN")
            table.add_column("Method")
            table.add_column("Kind")
            for f in failures:
                table.add_row(f.test_fqn, f.method, f.kind.value)
            console.print(table)
        seed_files = resolve_test_seed_files(repo, failures)
        if not seed_files:
            console.print("[red]No test seed files resolved in repo; aborting.[/]")
            raise typer.Exit(1)
        extra_context = {
            "test_failures": [
                {
                    "test_fqn": f.test_fqn,
                    "method": f.method,
                    "kind": f.kind.value,
                    "message": f.message,
                }
                for f in failures
            ]
        }
    else:
        console.print(f"[red]Category {category.value} is not handled in this CLI yet.[/]")
        raise typer.Exit(1)

    ctx = build_context(repo, seed_files)
    console.print(
        f"[dim]Context: {len(ctx.files)} files, "
        f"pom.xml {'present' if ctx.pom_xml else 'missing'}, "
        f"tree {len(ctx.project_tree.splitlines())} entries.[/]"
    )

    req = FixRequest(
        error_category=category.value,
        error_log=log_text[-log_excerpt:],
        files=ctx.files,
        project_tree=ctx.project_tree,
        pom_xml=ctx.pom_xml,
        extra_context=extra_context,
    )

    llm = get_provider(provider)
    console.print(f"[dim]Calling {llm.name} ({llm.model})...[/]")
    response = asyncio.run(llm.propose_fix(req))

    console.print(
        Panel(
            response.rationale or "(no rationale)",
            title=f"LLM rationale · "
            f"in={response.input_tokens} out={response.output_tokens} "
            f"cost=${response.cost_usd:.4f}",
        )
    )

    if not response.patches:
        console.print("[yellow]Model proposed no patches.[/]")
        raise typer.Exit(0)

    for patch in response.patches:
        target = repo / patch.path
        original = target.read_text(encoding="utf-8") if target.is_file() else ""
        diff = difflib.unified_diff(
            original.splitlines(keepends=True),
            patch.new_content.splitlines(keepends=True),
            fromfile=f"a/{patch.path}",
            tofile=f"b/{patch.path}",
        )
        diff_text = "".join(diff) or "(identical contents)"
        console.print(Panel(Syntax(diff_text, "diff", theme="ansi_dark"), title=patch.path))
        if patch.rationale:
            console.print(f"[dim]↳ {patch.rationale}[/]")

        if apply:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(patch.new_content, encoding="utf-8")
            console.print(f"[green]wrote {patch.path}[/]")

    if not apply:
        console.print("\n[dim]Dry-run. Re-run with --apply to write changes to disk.[/]")


if __name__ == "__main__":
    app()
