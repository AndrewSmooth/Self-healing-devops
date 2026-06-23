from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import HealAttempt, HealIteration, HealStatus
from app.db.session import get_db

router = APIRouter(prefix="/api/attempts", tags=["attempts"])


class IterationOut(BaseModel):
    iteration_no: int
    pipeline_id: int | None
    llm_provider: str
    llm_model: str
    llm_input_tokens: int
    llm_output_tokens: int
    llm_cost_usd: float
    patch_diff: str | None
    commit_sha: str | None
    build_status: str | None

    model_config = {"from_attributes": True}


class AttemptOut(BaseModel):
    id: int
    repository_id: int
    gitlab_pipeline_id: int
    status: str
    error_category: str
    branch: str
    iterations: list[IterationOut]

    model_config = {"from_attributes": True}


@router.get("/{attempt_id}", response_model=AttemptOut)
async def get_attempt(attempt_id: int, db: AsyncSession = Depends(get_db)) -> AttemptOut:
    stmt = (
        select(HealAttempt)
        .where(HealAttempt.id == attempt_id)
        .options(selectinload(HealAttempt.iterations))
    )
    attempt = (await db.execute(stmt)).scalar_one_or_none()
    if attempt is None:
        raise HTTPException(404, "Attempt not found")
    return AttemptOut.model_validate(attempt)


@router.post("/{attempt_id}/approve", status_code=202)
async def approve_attempt(attempt_id: int, db: AsyncSession = Depends(get_db)) -> dict:
    attempt = await db.get(HealAttempt, attempt_id)
    if attempt is None:
        raise HTTPException(404, "Attempt not found")
    if attempt.status != HealStatus.AWAITING_APPROVAL:
        raise HTTPException(409, f"Attempt status is {attempt.status}, cannot approve")

    from app.workers.heal_task import apply_approved

    apply_approved.delay(attempt_id)
    return {"queued": True, "task": "heal.apply_approved"}


@router.post("/{attempt_id}/reject", status_code=202)
async def reject_attempt(attempt_id: int, db: AsyncSession = Depends(get_db)) -> dict:
    attempt = await db.get(HealAttempt, attempt_id)
    if attempt is None:
        raise HTTPException(404, "Attempt not found")
    if attempt.status != HealStatus.AWAITING_APPROVAL:
        raise HTTPException(409, f"Attempt status is {attempt.status}, cannot reject")

    from app.workers.heal_task import reject

    reject.delay(attempt_id)
    return {"queued": True, "task": "heal.reject"}
