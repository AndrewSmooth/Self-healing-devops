from pathlib import Path

from app.domain.patch_applier import apply_patches, combined_diff
from app.llm.base import FilePatch


def test_overwrites_existing_file(tmp_path: Path) -> None:
    target = tmp_path / "a.txt"
    target.write_text("hello\nold line\n")
    [applied] = apply_patches(
        tmp_path,
        [FilePatch(path="a.txt", new_content="hello\nnew line\n", rationale="x")],
    )
    assert applied.created is False
    assert "new line" in applied.diff
    assert target.read_text() == "hello\nnew line\n"


def test_creates_new_file_under_nested_dir(tmp_path: Path) -> None:
    [applied] = apply_patches(
        tmp_path,
        [FilePatch(path="src/main/java/X.java", new_content="class X{}\n", rationale="y")],
    )
    assert applied.created is True
    assert (tmp_path / "src/main/java/X.java").read_text() == "class X{}\n"


def test_combined_diff_skips_empty(tmp_path: Path) -> None:
    target = tmp_path / "same.txt"
    target.write_text("identical\n")
    applied = apply_patches(
        tmp_path,
        [
            FilePatch(path="same.txt", new_content="identical\n", rationale=""),
            FilePatch(path="new.txt", new_content="content\n", rationale=""),
        ],
    )
    combined = combined_diff(applied)
    assert "same.txt" not in combined
    assert "new.txt" in combined
