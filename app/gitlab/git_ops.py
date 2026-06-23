import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from git import Repo

HEAL_COMMIT_TRAILER = "X-Self-Healer: true"


@contextmanager
def shallow_clone(url: str, branch: str) -> Iterator[tuple[Path, Repo]]:
    """Shallow-clone repo into a tmpdir; cleans up on exit."""
    tmp = Path(tempfile.mkdtemp(prefix="healer-"))
    try:
        repo = Repo.clone_from(url, tmp, branch=branch, depth=1)
        yield tmp, repo
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@contextmanager
def deep_clone(url: str, branch: str, depth: int = 20) -> Iterator[tuple[Path, Repo]]:
    """Clone with enough history to reset back to a pre-heal commit.

    Default depth=20 leaves plenty of room for MAX_HEAL_ATTEMPTS (3) + parallel
    pushes that may have happened, while staying much smaller than a full clone.
    """
    tmp = Path(tempfile.mkdtemp(prefix="healer-deep-"))
    try:
        repo = Repo.clone_from(url, tmp, branch=branch, depth=depth)
        yield tmp, repo
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def rollback_branch(
    url: str, branch: str, target_sha: str, expected_remote_sha: str
) -> None:
    """Reset `branch` to `target_sha`, refusing if upstream tip != expected_remote_sha.

    Uses --force-with-lease so a parallel push from a human is detected.
    """
    with deep_clone(url, branch) as (_tmp, repo):
        # Make sure target_sha is reachable locally (deep_clone with depth=20 usually
        # covers it; if not, fetch it explicitly).
        try:
            repo.git.cat_file("-e", f"{target_sha}^{{commit}}")
        except Exception:
            repo.git.fetch("origin", target_sha, depth=1)

        repo.git.reset("--hard", target_sha)
        repo.git.push(
            "origin",
            branch,
            f"--force-with-lease={branch}:{expected_remote_sha}",
        )


def commit_all(repo: Repo, message: str, author_name: str, author_email: str) -> str:
    repo.git.add(A=True)
    full_message = f"{message}\n\n{HEAL_COMMIT_TRAILER}"
    repo.index.commit(
        full_message,
        author=_make_actor(repo, author_name, author_email),
        committer=_make_actor(repo, author_name, author_email),
    )
    return repo.head.commit.hexsha


def push_with_lease(repo: Repo, branch: str, expected_remote_sha: str) -> None:
    """Push with --force-with-lease=<branch>:<expected_remote_sha>.

    Fails (and we should mark attempt ABANDONED) if upstream moved.
    """
    repo.git.push(
        "origin",
        branch,
        f"--force-with-lease={branch}:{expected_remote_sha}",
    )


def reset_to_sha(repo: Repo, sha: str) -> None:
    repo.git.reset("--hard", sha)


def is_heal_commit(commit_message: str) -> bool:
    return HEAL_COMMIT_TRAILER in commit_message


def _make_actor(repo: Repo, name: str, email: str):  # noqa: ANN001
    from git import Actor

    return Actor(name, email)
