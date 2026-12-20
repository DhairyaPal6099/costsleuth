"""Command-line entry point. Subcommands (ingest, detect, sim, ...) are added in later tasks."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from psycopg import Error as PsycopgError
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from costsleuth import __version__
from costsleuth.core.settings import Settings, get_settings
from costsleuth.db import migrate


def _db_upgrade(settings: Settings) -> int:
    if not settings.database_admin_url:
        sys.stderr.write("db upgrade needs COSTSLEUTH_DATABASE_ADMIN_URL\n")
        return 2
    try:
        migrate.upgrade(settings.database_admin_url, settings.database_url)
    except (SQLAlchemyError, PsycopgError, ValueError) as exc:
        sys.stderr.write(f"db upgrade failed, nothing was changed: {exc}\n")
        return 1
    sys.stdout.write("ok: database schema is up to date\n")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="costsleuth")
    parser.add_argument("--version", action="version", version=f"costsleuth {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check-config", help="validate settings and print the tenant allowlist")
    db = sub.add_parser("db", help="manage the database schema")
    db_sub = db.add_subparsers(dest="db_command", required=True)
    db_sub.add_parser("upgrade", help="apply migrations and set up the app's database role")
    args = parser.parse_args(argv)

    try:
        settings = get_settings()
    except ValidationError as exc:
        sys.stderr.write(f"invalid configuration:\n{exc}\n")
        return 2

    if args.command == "db":
        return _db_upgrade(settings)
    tenants = ", ".join(sorted(str(t) for t in settings.allowed_tenant_ids))
    sys.stdout.write(f"ok: allowed tenants = {tenants}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
