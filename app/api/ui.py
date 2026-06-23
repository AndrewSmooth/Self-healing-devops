from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import (
    BuildStatus,
    HealAttempt,
    HealIteration,
    HealStatus,
    Repository,
)
from app.db.session import get_db

router = APIRouter(tags=["ui"])

templates = Jinja2Templates(directory=Path(__file__).resolve().parent.parent / "templates")


@router.get("/", response_class=HTMLResponse)
async def index(request: Request, db: AsyncSession = Depends(get_db)) -> HTMLResponse:
    repos = (await db.execute(select(Repository))).scalars().all()
    recent = (
        await db.execute(
            select(HealAttempt)
            .options(selectinload(HealAttempt.repository))
            .order_by(HealAttempt.started_at.desc())
            .limit(20)
        )
    ).scalars().all()

    in_flight_statuses = (
        HealStatus.PENDING,
        HealStatus.RUNNING,
        HealStatus.AWAITING_APPROVAL,
    )
    in_flight = (
        await db.execute(
            select(func.count(HealAttempt.id)).where(
                HealAttempt.status.in_(in_flight_statuses)
            )
        )
    ).scalar_one()

    counts = dict(
        (
            await db.execute(
                select(HealAttempt.status, func.count(HealAttempt.id)).group_by(
                    HealAttempt.status
                )
            )
        ).all()
    )
    counts = {(k.value if hasattr(k, "value") else k): v for k, v in counts.items()}
    terminal = sum(
        counts.get(s.value, 0)
        for s in (
            HealStatus.SUCCESS,
            HealStatus.FAILED,
            HealStatus.ROLLED_BACK,
            HealStatus.ABANDONED,
        )
    )
    success_rate = counts.get(HealStatus.SUCCESS.value, 0) / terminal if terminal else 0

    summary = {
        "repos_total": len(repos),
        "in_flight": in_flight,
        "success_rate": success_rate,
        "terminal": terminal,
    }
    return templates.TemplateResponse(
        request,
        "index.html",
        {"repos": repos, "recent": recent, "summary": summary},
    )


@router.get("/repos/{repo_id}/history", response_class=HTMLResponse)
async def repo_history(
    repo_id: int, request: Request, db: AsyncSession = Depends(get_db)
) -> HTMLResponse:
    repo = await db.get(Repository, repo_id)
    attempts = (
        await db.execute(
            select(HealAttempt)
            .where(HealAttempt.repository_id == repo_id)
            .order_by(HealAttempt.started_at.desc())
        )
    ).scalars().all()
    return templates.TemplateResponse(
        request, "history.html", {"repo": repo, "attempts": attempts}
    )


@router.get("/attempts/{attempt_id}", response_class=HTMLResponse)
async def attempt_detail(
    attempt_id: int, request: Request, db: AsyncSession = Depends(get_db)
) -> HTMLResponse:
    stmt = (
        select(HealAttempt)
        .where(HealAttempt.id == attempt_id)
        .options(
            selectinload(HealAttempt.iterations),
            selectinload(HealAttempt.audit_logs),
            selectinload(HealAttempt.repository),
        )
    )
    attempt = (await db.execute(stmt)).scalar_one_or_none()
    return templates.TemplateResponse(request, "attempt.html", {"attempt": attempt})


_TERMINAL_STATUSES = (
    HealStatus.SUCCESS,
    HealStatus.FAILED,
    HealStatus.ROLLED_BACK,
    HealStatus.ABANDONED,
)


@router.get("/metrics", response_class=HTMLResponse)
async def metrics(request: Request, db: AsyncSession = Depends(get_db)) -> HTMLResponse:
    now = datetime.now(timezone.utc)
    window_start = now - timedelta(days=14)

    # Outcome counts (over all attempts, all time)
    status_rows = (
        await db.execute(
            select(HealAttempt.status, func.count(HealAttempt.id)).group_by(
                HealAttempt.status
            )
        )
    ).all()
    by_status: dict[str, int] = {s.value: 0 for s in HealStatus}
    for status, n in status_rows:
        by_status[status.value if hasattr(status, "value") else status] = n

    total_attempts = sum(by_status.values())
    terminal_total = sum(by_status[s.value] for s in _TERMINAL_STATUSES)
    success_rate = (
        by_status[HealStatus.SUCCESS.value] / terminal_total if terminal_total else 0.0
    )

    # MTTR (mean time to recovery) over SUCCESS attempts — average over (finished - started)
    mttr_row = (
        await db.execute(
            select(
                func.avg(HealAttempt.finished_at - HealAttempt.started_at)
            ).where(
                HealAttempt.status == HealStatus.SUCCESS,
                HealAttempt.finished_at.is_not(None),
            )
        )
    ).scalar_one_or_none()
    mttr_sec = int(mttr_row.total_seconds()) if mttr_row else 0

    # Successes by iteration_no (which iteration's commit went green)
    by_iter_rows = (
        await db.execute(
            select(HealIteration.iteration_no, func.count())
            .join(HealAttempt, HealAttempt.id == HealIteration.attempt_id)
            .where(
                HealAttempt.status == HealStatus.SUCCESS,
                HealIteration.build_status == BuildStatus.SUCCESS,
            )
            .group_by(HealIteration.iteration_no)
            .order_by(HealIteration.iteration_no)
        )
    ).all()
    by_iter: dict[int, int] = {1: 0, 2: 0, 3: 0}
    for n, count in by_iter_rows:
        by_iter[n] = count

    # Error category distribution (all time)
    by_category_rows = (
        await db.execute(
            select(HealAttempt.error_category, func.count()).group_by(
                HealAttempt.error_category
            )
        )
    ).all()
    by_category = {
        (c.value if hasattr(c, "value") else c): n for c, n in by_category_rows
    }

    # Daily attempt count, last 14 days
    daily_rows = (
        await db.execute(
            select(
                func.date(HealAttempt.started_at).label("day"),
                func.count(),
            )
            .where(HealAttempt.started_at >= window_start)
            .group_by("day")
            .order_by("day")
        )
    ).all()
    daily_attempts = {str(day): n for day, n in daily_rows}

    # Daily LLM cost USD, last 14 days
    cost_rows = (
        await db.execute(
            select(
                func.date(HealIteration.created_at).label("day"),
                func.coalesce(func.sum(HealIteration.llm_cost_usd), 0.0),
            )
            .where(HealIteration.created_at >= window_start)
            .group_by("day")
            .order_by("day")
        )
    ).all()
    daily_cost = {str(day): float(usd) for day, usd in cost_rows}

    # Total cost & token usage
    totals_row = (
        await db.execute(
            select(
                func.coalesce(func.sum(HealIteration.llm_cost_usd), 0.0),
                func.coalesce(func.sum(HealIteration.llm_input_tokens), 0),
                func.coalesce(func.sum(HealIteration.llm_output_tokens), 0),
            )
        )
    ).one()
    total_cost_usd = float(totals_row[0])
    total_input_tokens = int(totals_row[1])
    total_output_tokens = int(totals_row[2])

    stats = {
        "total_attempts": total_attempts,
        "terminal_total": terminal_total,
        "success_rate": success_rate,
        "by_status": by_status,
        "mttr_sec": mttr_sec,
        "by_iter": by_iter,
        "by_category": by_category,
        "daily_attempts": daily_attempts,
        "daily_cost": daily_cost,
        "total_cost_usd": total_cost_usd,
        "total_input_tokens": total_input_tokens,
        "total_output_tokens": total_output_tokens,
        "window_days": 14,
    }
    return templates.TemplateResponse(request, "metrics.html", {"stats": stats})


@router.post("/attempts/{attempt_id}/approve")
async def ui_approve(attempt_id: int, db: AsyncSession = Depends(get_db)) -> RedirectResponse:
    attempt = await db.get(HealAttempt, attempt_id)
    if attempt is None:
        raise HTTPException(404, "Attempt not found")
    if attempt.status != HealStatus.AWAITING_APPROVAL:
        raise HTTPException(409, f"Status is {attempt.status.value}, cannot approve")

    from app.workers.heal_task import apply_approved

    apply_approved.delay(attempt_id)
    return RedirectResponse(url=f"/attempts/{attempt_id}", status_code=303)


@router.post("/attempts/{attempt_id}/reject")
async def ui_reject(attempt_id: int, db: AsyncSession = Depends(get_db)) -> RedirectResponse:
    attempt = await db.get(HealAttempt, attempt_id)
    if attempt is None:
        raise HTTPException(404, "Attempt not found")
    if attempt.status != HealStatus.AWAITING_APPROVAL:
        raise HTTPException(409, f"Status is {attempt.status.value}, cannot reject")

    from app.workers.heal_task import reject

    reject.delay(attempt_id)
    return RedirectResponse(url=f"/attempts/{attempt_id}", status_code=303)
