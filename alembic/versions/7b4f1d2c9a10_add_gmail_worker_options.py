"""add persisted Gmail worker options

Revision ID: 7b4f1d2c9a10
Revises: 37e2ac28266e
Create Date: 2026-12-09

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "7b4f1d2c9a10"
down_revision: str | Sequence[str] | None = "37e2ac28266e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Persist options needed by queued Gmail sync workers."""
    op.add_column(
        "ingestion_jobs",
        sa.Column("use_default_query", sa.Boolean(), server_default=sa.true(), nullable=False),
    )
    op.add_column(
        "ingestion_jobs",
        sa.Column("auto_process", sa.Boolean(), server_default=sa.true(), nullable=False),
    )
    op.add_column(
        "ingestion_jobs",
        sa.Column("use_llm_fallback", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    """Remove persisted Gmail worker options."""
    op.drop_column("ingestion_jobs", "use_llm_fallback")
    op.drop_column("ingestion_jobs", "auto_process")
    op.drop_column("ingestion_jobs", "use_default_query")
