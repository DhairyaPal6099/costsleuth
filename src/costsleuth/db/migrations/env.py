"""Alembic environment. Always run through ``costsleuth.db.migrate``, which supplies
the connection; there is no alembic.ini and no offline mode."""

from __future__ import annotations

from alembic import context

from costsleuth.db.models import Base

context.configure(
    connection=context.config.attributes["connection"],
    target_metadata=Base.metadata,
)
with context.begin_transaction():
    context.run_migrations()
