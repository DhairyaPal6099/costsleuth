"""Schema migrations and the app's login role. Runs with the admin connection only."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from psycopg import sql
from sqlalchemy import URL, Connection, create_engine, make_url, text

APP_GROUP_ROLE = "costsleuth_app"  # NOLOGIN; holds the grants (created by migration 0001)
_LOCK_KEY = 0x636F7374  # "cost": serializes concurrent upgrades


def alembic_config(connection: Connection) -> Config:
    cfg = Config()
    cfg.set_main_option(
        "script_location", str(Path(__file__).parent / "migrations").replace("%", "%%")
    )
    cfg.set_main_option("path_separator", "os")
    cfg.attributes["connection"] = connection
    return cfg


def _provision_login(connection: Connection, app_url: URL) -> None:
    """Create the login role named in the app URL, or sync its password if it exists."""
    user = app_url.username
    if not user or user == APP_GROUP_ROLE:
        raise ValueError(f"COSTSLEUTH_DATABASE_URL must name a login role, not {user!r}")
    row = connection.execute(
        text(
            "SELECT rolsuper OR rolbypassrls OR rolname = current_user "
            "FROM pg_roles WHERE rolname = :u"
        ),
        {"u": user},
    ).one_or_none()
    if row is not None and row[0]:
        raise ValueError(
            f"COSTSLEUTH_DATABASE_URL uses {user!r}, which bypasses tenant isolation; "
            "use a separate role from COSTSLEUTH_DATABASE_ADMIN_URL"
        )

    pg = connection.connection.driver_connection
    assert pg is not None  # noqa: S101 (always open here)
    role = sql.Identifier(user)
    with pg.cursor() as cur:
        if row is None:
            cur.execute(sql.SQL("CREATE ROLE {} LOGIN").format(role))
        if app_url.password:
            # Hash on the client so the clear-text password can't reach the server log.
            hashed = pg.pgconn.encrypt_password(
                str(app_url.password).encode(), user.encode(), b"scram-sha-256"
            )
            cur.execute(
                sql.SQL("ALTER ROLE {} PASSWORD {}").format(role, sql.Literal(hashed.decode()))
            )
        cur.execute(sql.SQL("GRANT {} TO {}").format(sql.Identifier(APP_GROUP_ROLE), role))


def upgrade(admin_url: str, app_url: str, revision: str = "head") -> None:
    """Migrate the schema and set up the app's login role, in one transaction."""
    engine = create_engine(admin_url)
    try:
        with engine.begin() as connection:
            connection.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _LOCK_KEY})
            command.upgrade(alembic_config(connection), revision)
            _provision_login(connection, make_url(app_url))
    finally:
        engine.dispose()
