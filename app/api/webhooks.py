"""GitLab webhook handler.

Accepts Pipeline events, applies three filters:
  1. Only `Pipeline Hook` events.
  2. Only status=failed.
  3. Skip if the triggering commit message contains the heal-commit trailer
     (loop guard: don't react to our own pushes).
Then verifies the per-repo webhook secret, creates a HealAttempt with
unique(repo_id, pipeline_id) for idempotency, and enqueues the Celery task.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.db.models import HealAttempt, HealStatus, Repository
from app.db.session_sync import session_scope
from app.gitlab.git_ops import HEAL_COMMIT_TRAILER

router = APIRouter(prefix="/webhook", tags=["webhook"])
log = logging.getLogger(__name__)


@router.post("/gitlab", status_code=status.HTTP_202_ACCEPTED)
async def gitlab_webhook(
    request: Request,
    x_gitlab_event: str | None = Header(default=None),
    x_gitlab_token: str | None = Header(default=None),
) -> dict:
    payload = await request.json()
    attrs = payload.get("object_attributes") or {}
    project = payload.get("project") or {}
    commit = payload.get("commit") or {}

    summary = {
        "event": x_gitlab_event,
        "project_id": project.get("id"),
        "project_name": project.get("name"),
        "pipeline_id": attrs.get("id"),
        "pipeline_status": attrs.get("status"),
        "ref": attrs.get("ref"),
        "sha": (attrs.get("sha") or "")[:10],
        "commit_msg_preview": (commit.get("message") or "")[:80],
    }
    log.info("webhook received: %s", summary)

    if x_gitlab_event != "Pipeline Hook":
        log.info("ignored: unsupported event %r", x_gitlab_event)
        return {"ignored": True, "reason": f"unsupported event {x_gitlab_event!r}"}

    pipeline_status = attrs.get("status")
    if pipeline_status != "failed":
        log.info("ignored: pipeline status %r", pipeline_status)
        return {"ignored": True, "reason": f"pipeline status {pipeline_status!r}"}

    commit_message = commit.get("message") or ""
    if HEAL_COMMIT_TRAILER in commit_message:
        log.info("ignored: heal-commit loop guard")
        return {"ignored": True, "reason": "triggering commit is a heal-commit (loop guard)"}

    gitlab_project_id = project.get("id")
    pipeline_id = attrs.get("id")
    branch = attrs.get("ref")
    trigger_sha = attrs.get("sha")
    if not all([gitlab_project_id, pipeline_id, branch, trigger_sha]):
        log.warning("malformed payload, missing fields: %s", summary)
        raise HTTPException(400, "Malformed Pipeline Hook payload")

    with session_scope() as db:
        repo = db.execute(
            select(Repository).where(Repository.gitlab_project_id == gitlab_project_id)
        ).scalar_one_or_none()

        if repo is None or not repo.enabled:
            log.info(
                "ignored: repository not registered (gitlab_project_id=%s)",
                gitlab_project_id,
            )
            return {"ignored": True, "reason": "repository not registered or disabled"}

        if not x_gitlab_token or x_gitlab_token != repo.webhook_secret:
            log.warning("Webhook secret mismatch for project %s", gitlab_project_id)
            raise HTTPException(401, "Invalid webhook token")

        attempt = HealAttempt(
            repository_id=repo.id,
            gitlab_pipeline_id=pipeline_id,
            trigger_commit_sha=trigger_sha,
            original_branch_sha=trigger_sha,  # populated more accurately by the worker
            branch=branch,
            status=HealStatus.PENDING,
        )
        db.add(attempt)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            log.info("ignored: pipeline %s already has a HealAttempt", pipeline_id)
            return {"ignored": True, "reason": "pipeline already processed"}

        attempt_id = attempt.id
        log.info("created HealAttempt id=%s for pipeline=%s", attempt_id, pipeline_id)

    # Enqueue outside the DB scope so the row is visible to the worker.
    from app.workers.heal_task import run_heal

    run_heal.delay(attempt_id)
    return {"accepted": True, "attempt_id": attempt_id}
