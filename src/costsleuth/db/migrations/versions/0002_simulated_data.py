"""Label simulated data: tenant.simulated, and a 'sim' source for runs and changes.

Revision ID: 0002
Revises: 0001
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

SOURCES = {
    "ingestion_run": ("query", "export", "arg", "activity", "advisor"),
    "resource_change": ("arg", "activity"),
}


def _source_check(table: str, values: tuple[str, ...]) -> None:
    name = f"ck_{table}_source"
    allowed = ", ".join(f"'{v}'" for v in values)
    op.drop_constraint(op.f(name), table, type_="check")
    op.create_check_constraint(op.f(name), table, f"source IN ({allowed})")


def upgrade() -> None:
    op.add_column(
        "tenant",
        sa.Column("simulated", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    for table, values in SOURCES.items():
        _source_check(table, (*values, "sim"))


def downgrade() -> None:
    op.drop_column("tenant", "simulated")
    for table, values in SOURCES.items():
        _source_check(table, values)
