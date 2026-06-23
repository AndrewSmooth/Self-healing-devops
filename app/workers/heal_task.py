"""Heal orchestration task (multi-iteration loop, step 4c).

Flow:
  run_heal(attempt_id, iteration_no=1)
    -> do iteration:
       - on iter 1: fetch logs from the webhook pipeline; expected_remote = trigger_sha
       - on iter N>1: fetch logs from previous iteration's failed pipeline;
         expected_remote = previous iteration's commit_sha
    -> push --force-with-lease, persist HealIteration
    -> enqueue poll_pipeline(attempt_id, iter_no, pushed_sha, polling_started_ts)
  poll_pipeline(...)
    -> find pipeline for pushed_sha
       - missing/pending/running: reschedule self
       - success: mark attempt SUCCESS, iteration build_status=SUCCESS
       - failed:  iteration build_status=FAILED + remember pipeline_id;
                  if iter_no < MAX -> enqueue run_heal(iter_no+1)
                  else            -> attempt FAILED (rollback in step 4d)
       - timeout exceeded: attempt FAILED
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import func, select

from app.config import get_settings
from app.db.models import (
    AuditLog,
    BuildStatus,
    ErrorCategory,
    HealAttempt,
    HealIteration,
    HealStatus,
    Repository,
)
from app.db.session_sync import session_scope
from app.domain.classifier import classify
from app.domain.context_builder import build_context
from app.domain.parser.dependency import parse_dependency_errors
from app.domain.parser.maven import parse_compile_errors
from app.domain.parser.surefire import (
    parse_test_failures,
    patches_touch_tests,
    resolve_test_seed_files,
)
from app.domain.patch_applier import (
    apply_patches,
    combined_diff,
    preview_patches,
)
from app.gitlab.client import GitLabClient
from app.gitlab.git_ops import (
    commit_all,
    push_with_lease,
    rollback_branch,
    shallow_clone,
)
from app.llm import get_provider
from app.llm.base import FilePatch, FixRequest
from app.security import decrypt
from app.workers.celery_app import celery_app

log = logging.getLogger(__name__)


# --- Public Celery tasks ---------------------------------------------------


@celery_app.task(name="heal.run", bind=True, max_retries=0)
def run_heal(self, attempt_id: int, iteration_no: int = 1) -> dict:
    settings = get_settings()
    snap = _start(attempt_id, iteration_no, celery_task_id=self.request.id)
    if snap is None:
        return {"error": "attempt_not_found"}

    try:
        return _do_iteration(attempt_id, iteration_no, snap, settings)
    except _HealAbort as e:
        # ABANDONED situations leave whatever is upstream alone; only FAILED triggers rollback.
        _terminate(
            attempt_id,
            e.status,
            e.event,
            e.payload,
            then_rollback=(e.status == HealStatus.FAILED),
        )
        return {"attempt_id": attempt_id, "status": e.status.value}
    except Exception as e:
        log.exception("heal failed for attempt %s iter %s", attempt_id, iteration_no)
        _terminate(
            attempt_id,
            HealStatus.FAILED,
            "exception",
            {"error": type(e).__name__, "message": str(e), "iteration": iteration_no},
            then_rollback=True,
        )
        raise


@celery_app.task(name="heal.poll_pipeline", bind=True, max_retries=0)
def poll_pipeline(
    self,
    attempt_id: int,
    iteration_no: int,
    pushed_sha: str,
    polling_started_ts: float,
) -> dict:
    settings = get_settings()
    elapsed = time.time() - polling_started_ts
    if elapsed > settings.pipeline_poll_timeout_sec:
        _audit(attempt_id, "polling_timeout", {"iteration": iteration_no, "elapsed": elapsed})
        _terminate(
            attempt_id,
            HealStatus.FAILED,
            "polling_timeout",
            {"iteration": iteration_no, "elapsed_sec": int(elapsed)},
            then_rollback=True,
        )
        return {"status": "timeout"}

    with session_scope() as db:
        attempt = db.get(HealAttempt, attempt_id)
        if attempt is None or attempt.status not in {HealStatus.RUNNING}:
            return {"status": "stopped", "reason": "attempt no longer running"}
        repo: Repository = attempt.repository
        token = decrypt(repo.gitlab_token_encrypted)
        gitlab_project_id = repo.gitlab_project_id

    gl = GitLabClient(token)
    info = gl.get_latest_pipeline_for_sha(gitlab_project_id, pushed_sha)

    if info is None or info.status in {
        "created",
        "waiting_for_resource",
        "preparing",
        "pending",
        "running",
        "scheduled",
        "manual",
    }:
        # Not finished yet — reschedule.
        poll_pipeline.apply_async(
            args=[attempt_id, iteration_no, pushed_sha, polling_started_ts],
            countdown=settings.pipeline_poll_interval_sec,
        )
        return {"status": "still_running", "pipeline_status": info.status if info else None}

    pipeline_id = info.id
    pipeline_status = info.status
    _audit(
        attempt_id,
        "pipeline_finished",
        {"iteration": iteration_no, "pipeline_id": pipeline_id, "status": pipeline_status},
    )
    _attach_pipeline_to_iteration(attempt_id, iteration_no, pipeline_id, pipeline_status)

    if pipeline_status == "success":
        _terminate(attempt_id, HealStatus.SUCCESS, "healed", {"iteration": iteration_no})
        return {"status": "success", "pipeline_id": pipeline_id}

    # failed / canceled / skipped → try next iteration if budget allows
    if iteration_no >= settings.max_heal_attempts:
        _terminate(
            attempt_id,
            HealStatus.FAILED,
            "max_iterations_reached",
            {"iteration": iteration_no, "pipeline_status": pipeline_status},
            then_rollback=True,
        )
        return {"status": "exhausted", "pipeline_id": pipeline_id}

    _audit(
        attempt_id, "scheduling_next_iteration", {"next_iteration": iteration_no + 1}
    )
    run_heal.delay(attempt_id, iteration_no + 1)
    return {"status": "next_iteration_scheduled", "pipeline_id": pipeline_id}


# --- Internal helpers ------------------------------------------------------


class _Snapshot:
    """Plain data the orchestrator needs across long operations."""

    __slots__ = (
        "repo_id",
        "gitlab_project_id",
        "gitlab_token",
        "branch",
        "pipeline_id_to_heal",   # which pipeline's logs to fetch for this iteration
        "expected_remote_sha",   # for push --force-with-lease=<branch>:<this>
        "llm_provider",
    )

    def __init__(
        self,
        repo_id: int,
        gitlab_project_id: int,
        gitlab_token: str,
        branch: str,
        pipeline_id_to_heal: int,
        expected_remote_sha: str | None,
        llm_provider: str,
    ) -> None:
        self.repo_id = repo_id
        self.gitlab_project_id = gitlab_project_id
        self.gitlab_token = gitlab_token
        self.branch = branch
        self.pipeline_id_to_heal = pipeline_id_to_heal
        self.expected_remote_sha = expected_remote_sha
        self.llm_provider = llm_provider


class _HealAbort(Exception):
    def __init__(self, status: HealStatus, event: str, payload: dict | None = None) -> None:
        self.status = status
        self.event = event
        self.payload = payload or {}


def _start(attempt_id: int, iteration_no: int, celery_task_id: str) -> _Snapshot | None:
    with session_scope() as db:
        attempt = db.get(HealAttempt, attempt_id)
        if attempt is None:
            log.error("HealAttempt %s not found", attempt_id)
            return None

        repo: Repository = attempt.repository

        if iteration_no == 1:
            attempt.status = HealStatus.RUNNING
            pipeline_id_to_heal = attempt.gitlab_pipeline_id
            # Left as None on purpose: _do_iteration will query GitLab for the *current*
            # branch HEAD and use that. Using attempt.trigger_commit_sha here would race
            # with developers who pushed more commits between webhook arrival and now,
            # which causes --force-with-lease to fail spuriously → ABANDONED.
            expected_remote_sha = None
        else:
            prev_iter = db.execute(
                select(HealIteration)
                .where(
                    HealIteration.attempt_id == attempt_id,
                    HealIteration.iteration_no == iteration_no - 1,
                )
            ).scalar_one()
            if prev_iter.pipeline_id is None or prev_iter.commit_sha is None:
                raise RuntimeError(
                    f"Iteration {iteration_no - 1} is missing pipeline_id or commit_sha"
                )
            pipeline_id_to_heal = prev_iter.pipeline_id
            expected_remote_sha = prev_iter.commit_sha

        db.add(
            AuditLog(
                attempt_id=attempt.id,
                event="iteration_started",
                payload={
                    "iteration": iteration_no,
                    "celery_task_id": celery_task_id,
                    "pipeline_to_heal": pipeline_id_to_heal,
                    "expected_remote_sha": expected_remote_sha,
                },
            )
        )

        return _Snapshot(
            repo_id=repo.id,
            gitlab_project_id=repo.gitlab_project_id,
            gitlab_token=decrypt(repo.gitlab_token_encrypted),
            branch=attempt.branch,
            pipeline_id_to_heal=pipeline_id_to_heal,
            expected_remote_sha=expected_remote_sha,
            llm_provider=repo.llm_provider,
        )


def _do_iteration(attempt_id: int, iteration_no: int, snap: _Snapshot, settings) -> dict:
    gl = GitLabClient(snap.gitlab_token)

    failed_jobs = gl.get_pipeline_failed_jobs(
        snap.gitlab_project_id, snap.pipeline_id_to_heal
    )
    combined_log = "\n\n".join(j.trace for j in failed_jobs)
    _audit(
        attempt_id,
        "fetched_logs",
        {"iteration": iteration_no, "failed_jobs": [j.name for j in failed_jobs]},
    )

    category = classify(combined_log)
    if iteration_no == 1:
        # Capture the live branch HEAD: this is both our rollback target AND the SHA
        # the upcoming push will lease against.
        original_sha = gl.get_branch_head_sha(snap.gitlab_project_id, snap.branch)
        snap.expected_remote_sha = original_sha
        with session_scope() as db:
            attempt = db.get(HealAttempt, attempt_id)
            attempt.error_category = category
            attempt.original_branch_sha = original_sha
        _audit(
            attempt_id,
            "classified",
            {"category": category.value, "original_sha": original_sha},
        )
    else:
        with session_scope() as db:
            attempt = db.get(HealAttempt, attempt_id)
            attempt.error_category = category
        _audit(attempt_id, "classified", {"category": category.value, "iteration": iteration_no})

    clone_url = gl.get_repo_clone_url(snap.gitlab_project_id, snap.gitlab_token)
    with shallow_clone(clone_url, snap.branch) as (repo_root, git_repo):
        seed_files, extra_context, parsed_audit = _build_strategy(
            category, combined_log, repo_root
        )
        if seed_files is None:
            raise _HealAbort(
                HealStatus.FAILED,
                "unsupported_category",
                {"category": category.value, "iteration": iteration_no},
            )
        _audit(
            attempt_id,
            "parsed_errors",
            {"iteration": iteration_no, **parsed_audit},
        )

        ctx = build_context(repo_root, seed_files)
        _audit(
            attempt_id,
            "context_built",
            {
                "iteration": iteration_no,
                "files": [f.path for f in ctx.files],
                "has_pom": ctx.pom_xml is not None,
            },
        )

        req = FixRequest(
            error_category=category.value,
            error_log=combined_log[-settings.llm_log_excerpt_chars :],
            files=ctx.files,
            project_tree=ctx.project_tree,
            pom_xml=ctx.pom_xml,
            extra_context=extra_context,
        )

        llm = get_provider(snap.llm_provider)
        response = asyncio.run(llm.propose_fix(req))
        _audit(
            attempt_id,
            "llm_responded",
            {
                "iteration": iteration_no,
                "model": response.model,
                "input_tokens": response.input_tokens,
                "output_tokens": response.output_tokens,
                "cost_usd": response.cost_usd,
                "patches": len(response.patches),
            },
        )

        if not response.patches:
            _persist_iteration(
                attempt_id,
                iteration_no=iteration_no,
                llm=llm,
                response=response,
                patch_diff=None,
                commit_sha=None,
                build_status=None,
            )
            raise _HealAbort(
                HealStatus.FAILED,
                "llm_returned_no_patches",
                {"iteration": iteration_no, "rationale": response.rationale[:300]},
            )

        # Human-in-the-loop: any patch touching src/test/** requires explicit approval
        # before we push it. We persist the proposal, mark AWAITING_APPROVAL, and stop.
        # The poller / next iteration is started later by the approve endpoint.
        proposed_paths = [p.path for p in response.patches]
        if patches_touch_tests(proposed_paths):
            # НФТ-5: лимит одновременно открытых для подтверждения исправлений.
            # Считаем чужие AWAITING_APPROVAL в этом же репозитории (текущая
            # попытка ещё не в этом статусе). Если квота исчерпана — обрываем
            # цикл, чтобы не плодить однотипные уведомления разработчику.
            with session_scope() as db:
                open_approvals = db.execute(
                    select(func.count(HealAttempt.id)).where(
                        HealAttempt.repository_id == snap.repo_id,
                        HealAttempt.status == HealStatus.AWAITING_APPROVAL,
                        HealAttempt.id != attempt_id,
                    )
                ).scalar_one()
            if open_approvals >= settings.max_open_approvals_per_repo:
                raise _HealAbort(
                    HealStatus.FAILED,
                    "approval_queue_full",
                    {
                        "iteration": iteration_no,
                        "open_approvals": open_approvals,
                        "limit": settings.max_open_approvals_per_repo,
                    },
                )

            preview = preview_patches(repo_root, response.patches)
            diff_text = combined_diff(preview)
            _persist_iteration(
                attempt_id,
                iteration_no=iteration_no,
                llm=llm,
                response=response,
                patch_diff=diff_text,
                commit_sha=None,
                build_status=None,
                proposed_patches=[
                    {
                        "path": p.path,
                        "new_content": p.new_content,
                        "rationale": p.rationale,
                    }
                    for p in response.patches
                ],
            )
            _audit(
                attempt_id,
                "awaiting_approval",
                {
                    "iteration": iteration_no,
                    "proposed_paths": proposed_paths,
                    "touches_tests": True,
                },
            )
            with session_scope() as db:
                attempt = db.get(HealAttempt, attempt_id)
                attempt.status = HealStatus.AWAITING_APPROVAL
            return {
                "attempt_id": attempt_id,
                "iteration": iteration_no,
                "status": "awaiting_approval",
            }

        applied = apply_patches(repo_root, response.patches)
        diff_text = combined_diff(applied)

        commit_sha = commit_all(
            git_repo,
            message=f"auto-fix (iter {iteration_no}): {response.rationale[:60]}".strip(),
            author_name=settings.heal_author_name,
            author_email=settings.heal_author_email,
        )

        try:
            push_with_lease(git_repo, snap.branch, snap.expected_remote_sha)
        except Exception as e:
            raise _HealAbort(
                HealStatus.ABANDONED,
                "push_rejected",
                {
                    "iteration": iteration_no,
                    "error": str(e),
                    "expected_remote_sha": snap.expected_remote_sha,
                },
            ) from e

        _persist_iteration(
            attempt_id,
            iteration_no=iteration_no,
            llm=llm,
            response=response,
            patch_diff=diff_text,
            commit_sha=commit_sha,
            build_status=BuildStatus.PENDING,
        )

    _audit(
        attempt_id,
        "pushed",
        {"iteration": iteration_no, "commit_sha": commit_sha},
    )
    poll_pipeline.apply_async(
        args=[attempt_id, iteration_no, commit_sha, time.time()],
        countdown=settings.pipeline_poll_interval_sec,
    )
    return {
        "attempt_id": attempt_id,
        "iteration": iteration_no,
        "commit_sha": commit_sha,
        "next": "polling",
    }


def _build_strategy(
    category: ErrorCategory, combined_log: str, repo_root
) -> tuple[list[str] | None, dict, dict]:
    """Pick what files the LLM should see and what extra structured context to attach.

    Returns:
        seed_files: list of repo-relative paths to inline as full text (or None if the
            category is unsupported — caller raises _HealAbort with that information).
        extra_context: dict serialised into the LLM prompt as auxiliary structured info.
        parsed_audit: dict added into the `parsed_errors` audit payload.
    """
    if category == ErrorCategory.COMPILE_ERROR:
        errors = parse_compile_errors(combined_log, repo_root=str(repo_root))
        seed_files = sorted({e.file_rel_path for e in errors})
        return (
            seed_files,
            {},
            {
                "seed_files": seed_files,
                "count": len(errors),
                "strategy": "compile",
            },
        )

    if category == ErrorCategory.DEPENDENCY_CONFLICT:
        issues = parse_dependency_errors(combined_log)
        # pom.xml is already inlined via BuiltContext.pom_xml — no need to repeat it
        # in `files`. Provide structured issues in extra_context for the prompt.
        return (
            [],
            {
                "dependency_issues": [
                    {
                        "kind": i.kind.value,
                        "coordinate": i.coordinate,
                        "detail": i.detail,
                    }
                    for i in issues
                ]
            },
            {
                "issues": [i.coordinate for i in issues],
                "count": len(issues),
                "strategy": "dependency",
            },
        )

    if category == ErrorCategory.TEST_FAILURE:
        failures = parse_test_failures(combined_log)
        seed_files = resolve_test_seed_files(repo_root, failures)
        return (
            seed_files,
            {
                "test_failures": [
                    {
                        "test_fqn": f.test_fqn,
                        "method": f.method,
                        "kind": f.kind.value,
                        "message": f.message,
                    }
                    for f in failures
                ]
            },
            {
                "tests": [f"{f.test_fqn}.{f.method}" for f in failures],
                "seed_files": seed_files,
                "strategy": "test",
            },
        )

    return None, {}, {"strategy": "unsupported"}


def _persist_iteration(
    attempt_id: int,
    *,
    iteration_no: int,
    llm,  # noqa: ANN001
    response,  # noqa: ANN001
    patch_diff: str | None,
    commit_sha: str | None,
    build_status: BuildStatus | None,
    proposed_patches: list[dict] | None = None,
) -> None:
    with session_scope() as db:
        db.add(
            HealIteration(
                attempt_id=attempt_id,
                iteration_no=iteration_no,
                llm_provider=llm.name,
                llm_model=response.model,
                llm_input_tokens=response.input_tokens,
                llm_output_tokens=response.output_tokens,
                llm_cost_usd=response.cost_usd,
                patch_diff=patch_diff,
                commit_sha=commit_sha,
                build_status=build_status,
                proposed_patches=proposed_patches,
            )
        )


def _attach_pipeline_to_iteration(
    attempt_id: int, iteration_no: int, pipeline_id: int, pipeline_status: str
) -> None:
    with session_scope() as db:
        it = db.execute(
            select(HealIteration)
            .where(
                HealIteration.attempt_id == attempt_id,
                HealIteration.iteration_no == iteration_no,
            )
        ).scalar_one_or_none()
        if it is None:
            return
        it.pipeline_id = pipeline_id
        it.build_status = (
            BuildStatus.SUCCESS if pipeline_status == "success" else BuildStatus.FAILED
        )


def _audit(attempt_id: int, event: str, payload: dict | None = None) -> None:
    with session_scope() as db:
        db.add(
            AuditLog(
                attempt_id=attempt_id,
                event=event,
                payload=payload or {},
            )
        )


def _terminate(
    attempt_id: int,
    status: HealStatus,
    event: str,
    payload: dict | None = None,
    *,
    then_rollback: bool = False,
) -> None:
    with session_scope() as db:
        attempt = db.get(HealAttempt, attempt_id)
        if attempt is None:
            return
        attempt.status = status
        attempt.finished_at = datetime.now(timezone.utc)
        db.add(
            AuditLog(
                attempt_id=attempt.id,
                level="INFO" if status == HealStatus.SUCCESS else "WARNING",
                event=event,
                payload=payload or {},
            )
        )

    if then_rollback:
        rollback.delay(attempt_id)


# --- Rollback task ---------------------------------------------------------


@dataclass
class _RollbackPlan:
    target_sha: str
    expected_remote_sha: str | None
    branch: str
    gitlab_project_id: int
    token: str


def _load_rollback_plan(attempt_id: int) -> _RollbackPlan | None:
    with session_scope() as db:
        attempt = db.get(HealAttempt, attempt_id)
        if attempt is None:
            return None
        if attempt.status in {
            HealStatus.ROLLED_BACK,
            HealStatus.ABANDONED,
            HealStatus.SUCCESS,
        }:
            return None
        last_pushed = db.execute(
            select(HealIteration)
            .where(
                HealIteration.attempt_id == attempt_id,
                HealIteration.commit_sha.is_not(None),
            )
            .order_by(HealIteration.iteration_no.desc())
        ).scalars().first()
        repo: Repository = attempt.repository
        return _RollbackPlan(
            target_sha=attempt.original_branch_sha,
            expected_remote_sha=last_pushed.commit_sha if last_pushed else None,
            branch=attempt.branch,
            gitlab_project_id=repo.gitlab_project_id,
            token=decrypt(repo.gitlab_token_encrypted),
        )


@celery_app.task(name="heal.apply_approved", bind=True, max_retries=0)
def apply_approved(self, attempt_id: int) -> dict:
    """Resume a paused iteration after a human approval (test-touching patch).

    Re-clones the repo, applies the previously stored proposed patches, commits with
    the heal trailer, pushes --force-with-lease, and schedules pipeline polling.
    """
    settings = get_settings()
    with session_scope() as db:
        attempt = db.get(HealAttempt, attempt_id)
        if attempt is None:
            return {"status": "missing"}
        if attempt.status != HealStatus.AWAITING_APPROVAL:
            return {"status": "skip", "reason": f"status is {attempt.status.value}"}

        # latest iteration with patches but no commit yet
        iteration: HealIteration | None = db.execute(
            select(HealIteration)
            .where(
                HealIteration.attempt_id == attempt_id,
                HealIteration.commit_sha.is_(None),
            )
            .order_by(HealIteration.iteration_no.desc())
        ).scalars().first()
        if iteration is None or not iteration.proposed_patches:
            _terminate(
                attempt_id,
                HealStatus.FAILED,
                "approve_without_proposal",
                {"detail": "no AWAITING_APPROVAL iteration with proposed_patches"},
            )
            return {"status": "no_proposal"}

        iteration_no = iteration.iteration_no
        proposed = list(iteration.proposed_patches)
        iter_id = iteration.id

        if iteration_no == 1:
            # original_branch_sha was captured at the start of iter 1 as the live
            # branch HEAD. That's what upstream still points to (we never pushed),
            # so it's the correct lease target.
            expected_remote_sha = attempt.original_branch_sha
        else:
            prev = db.execute(
                select(HealIteration).where(
                    HealIteration.attempt_id == attempt_id,
                    HealIteration.iteration_no == iteration_no - 1,
                )
            ).scalar_one()
            if prev.commit_sha is None:
                _terminate(
                    attempt_id,
                    HealStatus.FAILED,
                    "approve_without_prev_commit",
                    {"iteration": iteration_no},
                )
                return {"status": "no_prev_commit"}
            expected_remote_sha = prev.commit_sha

        repo: Repository = attempt.repository
        token = decrypt(repo.gitlab_token_encrypted)
        gitlab_project_id = repo.gitlab_project_id
        branch = attempt.branch
        attempt.status = HealStatus.RUNNING

    _audit(
        attempt_id,
        "approved_by_user",
        {"iteration": iteration_no, "patches": len(proposed)},
    )

    try:
        gl = GitLabClient(token)
        clone_url = gl.get_repo_clone_url(gitlab_project_id, token)

        patches = [
            FilePatch(
                path=p["path"],
                new_content=p["new_content"],
                rationale=p.get("rationale", ""),
            )
            for p in proposed
        ]

        with shallow_clone(clone_url, branch) as (repo_root, git_repo):
            applied = apply_patches(repo_root, patches)
            diff_text = combined_diff(applied)
            commit_sha = commit_all(
                git_repo,
                message=f"auto-fix approved (iter {iteration_no})",
                author_name=settings.heal_author_name,
                author_email=settings.heal_author_email,
            )
            try:
                push_with_lease(git_repo, branch, expected_remote_sha)
            except Exception as e:
                _terminate(
                    attempt_id,
                    HealStatus.ABANDONED,
                    "push_rejected",
                    {
                        "iteration": iteration_no,
                        "error": str(e),
                        "expected_remote_sha": expected_remote_sha,
                        "stage": "approved_push",
                    },
                )
                return {"status": "abandoned", "error": str(e)}
    except Exception as e:
        # Transient errors (network, GitLab API outage) — return to AWAITING_APPROVAL
        # so the user can click Approve again once the environment is healthy.
        log.exception("apply_approved transient failure for attempt %s", attempt_id)
        with session_scope() as db:
            attempt = db.get(HealAttempt, attempt_id)
            if attempt is not None:
                attempt.status = HealStatus.AWAITING_APPROVAL
        _audit(
            attempt_id,
            "approval_apply_failed",
            {
                "iteration": iteration_no,
                "error": type(e).__name__,
                "message": str(e)[:300],
            },
        )
        return {"status": "transient_failure", "error": str(e)}

    with session_scope() as db:
        it = db.get(HealIteration, iter_id)
        it.patch_diff = diff_text
        it.commit_sha = commit_sha
        it.build_status = BuildStatus.PENDING

    _audit(
        attempt_id,
        "pushed",
        {"iteration": iteration_no, "commit_sha": commit_sha, "via": "approval"},
    )
    poll_pipeline.apply_async(
        args=[attempt_id, iteration_no, commit_sha, time.time()],
        countdown=settings.pipeline_poll_interval_sec,
    )
    return {"status": "pushed", "commit_sha": commit_sha}


@celery_app.task(name="heal.reject", bind=True, max_retries=0)
def reject(self, attempt_id: int) -> dict:
    """User rejected the proposed (test-touching) fix.

    Terminate as FAILED + schedule rollback so any earlier heal-commits in the branch
    are wiped, returning the branch to its pre-heal state.
    """
    with session_scope() as db:
        attempt = db.get(HealAttempt, attempt_id)
        if attempt is None:
            return {"status": "missing"}
        if attempt.status != HealStatus.AWAITING_APPROVAL:
            return {"status": "skip", "reason": f"status is {attempt.status.value}"}

    _audit(attempt_id, "rejected_by_user", {})
    _terminate(
        attempt_id,
        HealStatus.FAILED,
        "user_rejected",
        {"reason": "human-in-the-loop rejected the test-touching patch"},
        then_rollback=True,
    )
    return {"status": "rejected"}


@celery_app.task(name="heal.rollback", bind=True, max_retries=0)
def rollback(self, attempt_id: int) -> dict:
    """Reset branch to original_branch_sha, refusing if upstream moved.

    - No-op if no heal commits were ever pushed (status stays FAILED).
    - On success: status = ROLLED_BACK.
    - On --force-with-lease rejection (someone else pushed in parallel): status = ABANDONED.
    """
    plan = _load_rollback_plan(attempt_id)
    if plan is None:
        return {"status": "skip", "reason": "missing_or_already_finalized"}

    if plan.expected_remote_sha is None:
        _audit(attempt_id, "rollback_skipped", {"reason": "no_commits_pushed"})
        return {"status": "nothing_to_rollback"}

    if plan.target_sha == plan.expected_remote_sha:
        _audit(attempt_id, "rollback_noop", {"sha": plan.target_sha})
        return {"status": "noop"}

    gl = GitLabClient(plan.token)
    clone_url = gl.get_repo_clone_url(plan.gitlab_project_id, plan.token)

    try:
        rollback_branch(
            clone_url, plan.branch, plan.target_sha, plan.expected_remote_sha
        )
    except Exception as e:
        log.warning("rollback failed for attempt %s: %s", attempt_id, e)
        _terminate(
            attempt_id,
            HealStatus.ABANDONED,
            "rollback_rejected",
            {
                "error": str(e),
                "expected_remote_sha": plan.expected_remote_sha,
                "target_sha": plan.target_sha,
            },
        )
        return {"status": "abandoned", "error": str(e)}

    _terminate(
        attempt_id,
        HealStatus.ROLLED_BACK,
        "rolled_back",
        {
            "target_sha": plan.target_sha,
            "expected_remote_sha": plan.expected_remote_sha,
        },
    )
    return {"status": "rolled_back"}
