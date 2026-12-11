"""add llm hil columns

Revision ID: d1e2f3a4b5c6
Revises: c9d0e1f2a3b4
Create Date: 2026-12-12 01:10:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d1e2f3a4b5c6"
down_revision: str | None = "c9d0e1f2a3b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("llm_research_runs", sa.Column("hil_decision", sa.JSON(), nullable=True))
    op.add_column("llm_research_runs", sa.Column("hil_risk", sa.JSON(), nullable=True))
    op.add_column(
        "llm_research_findings",
        sa.Column("totals_direction", sa.String(length=16), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("llm_research_findings", "totals_direction")
    op.drop_column("llm_research_runs", "hil_risk")
    op.drop_column("llm_research_runs", "hil_decision")
