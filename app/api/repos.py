from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Repository
from app.db.session import get_db
from app.security import encrypt

router = APIRouter(prefix="/api/repos", tags=["repos"])


class RepoCreate(BaseModel):
    gitlab_project_id: int
    name: str
    default_branch: str = "main"
    gitlab_token: str
    webhook_secret: str
    llm_provider: str = "anthropic"


class RepoOut(BaseModel):
    id: int
    gitlab_project_id: int
    name: str
    default_branch: str
    llm_provider: str
    enabled: bool

    model_config = {"from_attributes": True}


@router.get("", response_model=list[RepoOut])
async def list_repos(db: AsyncSession = Depends(get_db)) -> list[RepoOut]:
    rows = (await db.execute(select(Repository))).scalars().all()
    return [RepoOut.model_validate(r) for r in rows]


@router.post("", response_model=RepoOut, status_code=201)
async def create_repo(payload: RepoCreate, db: AsyncSession = Depends(get_db)) -> RepoOut:
    repo = Repository(
        gitlab_project_id=payload.gitlab_project_id,
        name=payload.name,
        default_branch=payload.default_branch,
        gitlab_token_encrypted=encrypt(payload.gitlab_token),
        webhook_secret=payload.webhook_secret,
        llm_provider=payload.llm_provider,
    )
    db.add(repo)
    await db.commit()
    await db.refresh(repo)
    return RepoOut.model_validate(repo)
