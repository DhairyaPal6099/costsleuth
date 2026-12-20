"""Engines and tenant-scoped sessions for the application role.

Row-level security only protects a connection whose role is subject to it, so the
engine refuses roles that are not: superusers, BYPASSRLS roles, and the owner of
the tables. Every transaction then names its tenant in ``app.tenant_id``. With no
tenant set, the policies match no rows.

This stops mistakes such as a missing WHERE clause. It does not stop someone who
can run arbitrary SQL as the app role, since they could set the tenant themselves.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.orm import Session


class UnsafeDatabaseRoleError(RuntimeError):
    """The configured database role is not bound by row-level security."""


_ROLE_CHECK = """
SELECT r.rolsuper OR r.rolbypassrls
       OR EXISTS (
           SELECT 1 FROM pg_class c
           WHERE c.oid = to_regclass('public.tenant')
             AND pg_has_role(current_user, c.relowner, 'MEMBER')
       )
FROM pg_roles r WHERE r.rolname = current_user
"""


def create_app_engine(database_url: str) -> Engine:
    """Create an engine that only connects as a role bound by row-level security."""
    engine = create_engine(database_url, pool_pre_ping=True)

    @event.listens_for(engine, "connect")
    def _refuse_unsafe_role(dbapi_connection: Any, _record: object) -> None:
        with dbapi_connection.cursor() as cur:
            cur.execute(_ROLE_CHECK)
            unsafe = cur.fetchone()[0]
        dbapi_connection.rollback()
        if unsafe:
            dbapi_connection.close()
            raise UnsafeDatabaseRoleError(
                "COSTSLEUTH_DATABASE_URL connects as a role that bypasses tenant isolation "
                "(superuser, BYPASSRLS or table owner); run `costsleuth db upgrade` and use "
                "the app role it creates"
            )

    return engine


@contextmanager
def tenant_session(engine: Engine, tenant_id: UUID) -> Iterator[Session]:
    """Yield a session that sees only ``tenant_id``'s rows, for one transaction.

    Commits on success and rolls back on error. The tenant setting is local to the
    transaction, so it never leaks to the next user of a pooled connection.
    """
    with Session(engine) as session, session.begin():
        session.execute(
            text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(tenant_id)}
        )
        yield session
