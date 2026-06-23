import sys
from datetime import datetime

if sys.version_info >= (3, 11):
    from enum import StrEnum
else:
    from enum import Enum

    class StrEnum(str, Enum):
        """Polyfill: StrEnum landed in 3.11; Jammy ships 3.10."""

        def __new__(cls, value):
            obj = str.__new__(cls, value)
            obj._value_ = value
            return obj

        def __str__(self) -> str:
            return str(self.value)

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func

from app.db.session import Base


class HealStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    ROLLED_BACK = "ROLLED_BACK"
    ABANDONED = "ABANDONED"


class ErrorCategory(StrEnum):
    DEPENDENCY_CONFLICT = "DEPENDENCY_CONFLICT"
    COMPILE_ERROR = "COMPILE_ERROR"
    TEST_FAILURE = "TEST_FAILURE"
    UNKNOWN = "UNKNOWN"


class BuildStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    CANCELED = "CANCELED"


class Repository(Base):
    __tablename__ = "repositories"

    id: Mapped[int] = mapped_column(primary_key=True)
    gitlab_project_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    name: Mapped[str] = mapped_column(String(255))
    default_branch: Mapped[str] = mapped_column(String(255), default="main")
    # Fernet-encrypted GitLab access token
    gitlab_token_encrypted: Mapped[str] = mapped_column(Text)
    webhook_secret: Mapped[str] = mapped_column(String(255))
    llm_provider: Mapped[str] = mapped_column(String(32), default="anthropic")
    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    attempts: Mapped[list["HealAttempt"]] = relationship(back_populates="repository")


class HealAttempt(Base):
    __tablename__ = "heal_attempts"
    __table_args__ = (
        UniqueConstraint("repository_id", "gitlab_pipeline_id", name="uq_repo_pipeline"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    repository_id: Mapped[int] = mapped_column(ForeignKey("repositories.id"), index=True)
    gitlab_pipeline_id: Mapped[int] = mapped_column(BigInteger, index=True)
    trigger_commit_sha: Mapped[str] = mapped_column(String(64))
    original_branch_sha: Mapped[str] = mapped_column(String(64))
    branch: Mapped[str] = mapped_column(String(255))
    status: Mapped[HealStatus] = mapped_column(String(32), default=HealStatus.PENDING, index=True)
    error_category: Mapped[ErrorCategory] = mapped_column(
        String(32), default=ErrorCategory.UNKNOWN
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    repository: Mapped[Repository] = relationship(back_populates="attempts")
    iterations: Mapped[list["HealIteration"]] = relationship(
        back_populates="attempt", order_by="HealIteration.iteration_no"
    )
    audit_logs: Mapped[list["AuditLog"]] = relationship(
        back_populates="attempt", order_by="AuditLog.ts"
    )


class HealIteration(Base):
    __tablename__ = "heal_iterations"

    id: Mapped[int] = mapped_column(primary_key=True)
    attempt_id: Mapped[int] = mapped_column(ForeignKey("heal_attempts.id"), index=True)
    iteration_no: Mapped[int] = mapped_column(Integer)
    pipeline_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    llm_provider: Mapped[str] = mapped_column(String(32))
    llm_model: Mapped[str] = mapped_column(String(64))
    llm_input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    llm_output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    llm_cost_usd: Mapped[float] = mapped_column(default=0.0)
    patch_diff: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Structured patches as returned by the LLM. Persisted so we can re-apply them
    # later when a human approves a test-touching change.
    proposed_patches: Mapped[list[dict] | None] = mapped_column(JSONB, nullable=True)
    commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    build_status: Mapped[BuildStatus | None] = mapped_column(String(32), nullable=True)
    build_log_excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    attempt: Mapped[HealAttempt] = relationship(back_populates="iterations")


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    attempt_id: Mapped[int] = mapped_column(ForeignKey("heal_attempts.id"), index=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    level: Mapped[str] = mapped_column(String(16), default="INFO")
    event: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSONB, default=dict)

    attempt: Mapped[HealAttempt] = relationship(back_populates="audit_logs")
