"""initial schema

Revision ID: 0001_initial
Revises:
Create Date: 2026-05-24

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "repositories",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("gitlab_project_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("default_branch", sa.String(255), nullable=False, server_default="main"),
        sa.Column("gitlab_token_encrypted", sa.Text(), nullable=False),
        sa.Column("webhook_secret", sa.String(255), nullable=False),
        sa.Column("llm_provider", sa.String(32), nullable=False, server_default="anthropic"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("gitlab_project_id", name="uq_repositories_gitlab_project_id"),
    )
    op.create_index(
        "ix_repositories_gitlab_project_id", "repositories", ["gitlab_project_id"]
    )

    op.create_table(
        "heal_attempts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "repository_id",
            sa.Integer(),
            sa.ForeignKey("repositories.id"),
            nullable=False,
        ),
        sa.Column("gitlab_pipeline_id", sa.BigInteger(), nullable=False),
        sa.Column("trigger_commit_sha", sa.String(64), nullable=False),
        sa.Column("original_branch_sha", sa.String(64), nullable=False),
        sa.Column("branch", sa.String(255), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="PENDING"),
        sa.Column("error_category", sa.String(32), nullable=False, server_default="UNKNOWN"),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("repository_id", "gitlab_pipeline_id", name="uq_repo_pipeline"),
    )
    op.create_index("ix_heal_attempts_repository_id", "heal_attempts", ["repository_id"])
    op.create_index("ix_heal_attempts_gitlab_pipeline_id", "heal_attempts", ["gitlab_pipeline_id"])
    op.create_index("ix_heal_attempts_status", "heal_attempts", ["status"])

    op.create_table(
        "heal_iterations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "attempt_id", sa.Integer(), sa.ForeignKey("heal_attempts.id"), nullable=False
        ),
        sa.Column("iteration_no", sa.Integer(), nullable=False),
        sa.Column("pipeline_id", sa.BigInteger(), nullable=True),
        sa.Column("llm_provider", sa.String(32), nullable=False),
        sa.Column("llm_model", sa.String(64), nullable=False),
        sa.Column("llm_input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("llm_output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("llm_cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("patch_diff", sa.Text(), nullable=True),
        sa.Column("commit_sha", sa.String(64), nullable=True),
        sa.Column("build_status", sa.String(32), nullable=True),
        sa.Column("build_log_excerpt", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index("ix_heal_iterations_attempt_id", "heal_iterations", ["attempt_id"])

    op.create_table(
        "audit_logs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "attempt_id", sa.Integer(), sa.ForeignKey("heal_attempts.id"), nullable=False
        ),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("level", sa.String(16), nullable=False, server_default="INFO"),
        sa.Column("event", sa.String(64), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.create_index("ix_audit_logs_attempt_id", "audit_logs", ["attempt_id"])


def downgrade() -> None:
    op.drop_index("ix_audit_logs_attempt_id", table_name="audit_logs")
    op.drop_table("audit_logs")
    op.drop_index("ix_heal_iterations_attempt_id", table_name="heal_iterations")
    op.drop_table("heal_iterations")
    op.drop_index("ix_heal_attempts_status", table_name="heal_attempts")
    op.drop_index("ix_heal_attempts_gitlab_pipeline_id", table_name="heal_attempts")
    op.drop_index("ix_heal_attempts_repository_id", table_name="heal_attempts")
    op.drop_table("heal_attempts")
    op.drop_index("ix_repositories_gitlab_project_id", table_name="repositories")
    op.drop_table("repositories")
