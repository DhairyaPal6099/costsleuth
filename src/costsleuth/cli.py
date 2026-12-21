"""Command-line entry point."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from uuid import UUID, uuid4

from psycopg import Error as PsycopgError
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from costsleuth import __version__
from costsleuth.core.settings import Settings, TenantNotAllowedError, get_settings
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


def _tenant_add(settings: Settings, entra_tenant_id: str, name: str) -> int:
    from costsleuth.db.models import Tenant
    from costsleuth.db.session import create_app_engine, tenant_session

    entra = settings.require_tenant(entra_tenant_id)
    tenant_id = uuid4()
    engine = create_app_engine(settings.database_url)
    try:
        with tenant_session(engine, tenant_id) as s:
            s.add(Tenant(id=tenant_id, display_name=name, entra_tenant_id=entra))
    finally:
        engine.dispose()
    sys.stdout.write(f"ok: tenant {tenant_id} (Entra tenant {entra})\n")
    return 0


def _ingest_inventory(settings: Settings, tenant_id: UUID, entra_tenant_id: str) -> int:
    from costsleuth.azure.credentials import get_credential
    from costsleuth.azure.http import AzureClient
    from costsleuth.db.session import create_app_engine
    from costsleuth.ingest.inventory import ingest_inventory

    entra = settings.require_tenant(entra_tenant_id)
    engine = create_app_engine(settings.database_url)
    try:
        with AzureClient(get_credential(settings, entra), entra) as client:
            result = ingest_inventory(engine, client, tenant_id)
    finally:
        engine.dispose()
    sys.stdout.write(
        f"ok: {result.resources} resources in {result.subscriptions} subscriptions "
        f"(run {result.run_id})\n"
    )
    return 0


def _ingest_changes(settings: Settings, tenant_id: UUID, entra_tenant_id: str) -> int:
    from costsleuth.azure.credentials import get_credential
    from costsleuth.azure.http import AzureClient
    from costsleuth.db.session import create_app_engine
    from costsleuth.ingest.changes import ingest_changes

    entra = settings.require_tenant(entra_tenant_id)
    engine = create_app_engine(settings.database_url)
    try:
        with AzureClient(get_credential(settings, entra), entra) as client:
            result = ingest_changes(engine, client, tenant_id)
    finally:
        engine.dispose()
    sys.stdout.write(
        f"ok: {result.arg_changes} new Resource Graph changes and "
        f"{result.activity_changes} new Activity Log events in "
        f"{result.subscriptions} subscriptions\n"
    )
    return 0


def _ingest_costs(settings: Settings, tenant_id: UUID, entra_tenant_id: str, days: int) -> int:
    from datetime import UTC, datetime, timedelta

    from costsleuth.azure.credentials import get_credential
    from costsleuth.azure.http import AzureClient
    from costsleuth.db.session import create_app_engine
    from costsleuth.ingest.costs import ingest_costs

    entra = settings.require_tenant(entra_tenant_id)
    end = datetime.now(UTC).date()
    engine = create_app_engine(settings.database_url)
    try:
        with AzureClient(get_credential(settings, entra), entra) as client:
            result = ingest_costs(engine, client, tenant_id, start=end - timedelta(days=days))
    finally:
        engine.dispose()
    sys.stdout.write(
        f"ok: {result.rows} cost rows in {result.subscriptions} subscriptions, {result.qpu} QPU\n"
    )
    return 0


def _sim_seed(settings: Settings, name: str) -> int:
    from datetime import UTC, datetime, timedelta

    from costsleuth.db.session import create_app_engine
    from costsleuth.sim.seed import SimulationExistsError, seed, sim_tenant_id

    engine = create_app_engine(settings.database_url)
    try:
        # Cost data lags about a day, so the simulation ends yesterday, like real data.
        scenario = seed(engine, name, end=datetime.now(UTC).date() - timedelta(days=1))
    except SimulationExistsError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    finally:
        engine.dispose()
    sys.stdout.write(
        f"ok: simulated tenant {sim_tenant_id(name)}: {len(scenario.costs)} cost rows, "
        f"{scenario.start} to {scenario.end}, {len(scenario.spikes)} injected spikes\n"
    )
    return 0


def _sim_eval(seeds: int, noise: float) -> int:
    from datetime import date

    from costsleuth.sim.evaluate import evaluate, render

    if seeds < 1 or not 0 <= noise < 1:
        sys.stderr.write("--seeds must be at least 1 and --noise between 0 and 1\n")
        return 2
    # A fixed end date keeps the scorecard reproducible from run to run.
    report = evaluate(range(1, seeds + 1), end=date(2026, 12, 20), noise=noise)
    sys.stdout.write(render(report) + "\n")
    return 0


def _detect(settings: Settings, tenant_id: UUID) -> int:
    from costsleuth.analysis.detect import run_detection
    from costsleuth.db.session import create_app_engine

    engine = create_app_engine(settings.database_url)
    try:
        result = run_detection(engine, tenant_id)
    except (SQLAlchemyError, PsycopgError) as exc:
        sys.stderr.write(f"database error: {exc}\n")
        return 1
    finally:
        engine.dispose()
    sys.stdout.write(f"ok: {result.anomalies} anomalies ({result.provisional} provisional)\n")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="costsleuth")
    parser.add_argument("--version", action="version", version=f"costsleuth {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check-config", help="validate settings and print the tenant allowlist")

    db = sub.add_parser("db", help="manage the database schema").add_subparsers(
        dest="action", required=True
    )
    db.add_parser("upgrade", help="apply migrations and set up the app's database role")

    tenant = sub.add_parser("tenant", help="manage tenants").add_subparsers(
        dest="action", required=True
    )
    add = tenant.add_parser("add", help="register an allowlisted Entra tenant")
    add.add_argument("--entra-tenant-id", required=True)
    add.add_argument("--name", required=True)

    ingest = sub.add_parser("ingest", help="copy data from Azure").add_subparsers(
        dest="action", required=True
    )
    inv = ingest.add_parser("inventory", help="snapshot today's resources")
    inv.add_argument("--tenant", required=True, type=UUID, help="CostSleuth tenant ID")
    inv.add_argument("--entra-tenant-id", required=True)
    chg = ingest.add_parser("changes", help="copy the last 14 days of resource changes")
    chg.add_argument("--tenant", required=True, type=UUID, help="CostSleuth tenant ID")
    chg.add_argument("--entra-tenant-id", required=True)
    cost = ingest.add_parser("costs", help="replace daily costs for the last few days")
    cost.add_argument("--tenant", required=True, type=UUID, help="CostSleuth tenant ID")
    cost.add_argument("--entra-tenant-id", required=True)
    cost.add_argument(
        "--days", type=int, default=3, help="days back from today (default 3; 90 to backfill)"
    )
    sim = sub.add_parser("sim", help="simulated data").add_subparsers(dest="action", required=True)
    seed = sim.add_parser("seed", help="create a simulated tenant with 90 days of data")
    seed.add_argument("--tenant", default="demo", help="name of the simulated tenant")
    ev = sim.add_parser("eval", help="score the anomaly engine on simulated tenants")
    ev.add_argument("--seeds", type=int, default=100, help="simulated tenants to score")
    ev.add_argument("--noise", type=float, default=0.03, help="daily cost noise (default 0.03)")

    det = sub.add_parser("detect", help="find cost anomalies in a tenant's stored costs")
    det.add_argument("--tenant", required=True, type=UUID, help="CostSleuth tenant ID")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if (args.command, getattr(args, "action", None)) == ("sim", "eval"):
        return _sim_eval(args.seeds, args.noise)  # needs no settings or database
    try:
        settings = get_settings()
    except ValidationError as exc:
        sys.stderr.write(f"invalid configuration:\n{exc}\n")
        return 2

    try:
        match args.command, getattr(args, "action", None):
            case "db", "upgrade":
                return _db_upgrade(settings)
            case "tenant", "add":
                return _tenant_add(settings, args.entra_tenant_id, args.name)
            case "ingest", "inventory":
                return _ingest_inventory(settings, args.tenant, args.entra_tenant_id)
            case "ingest", "changes":
                return _ingest_changes(settings, args.tenant, args.entra_tenant_id)
            case "sim", "seed":
                return _sim_seed(settings, args.tenant)
            case "detect", _:
                return _detect(settings, args.tenant)
            case "ingest", "costs":
                return _ingest_costs(settings, args.tenant, args.entra_tenant_id, args.days)
    except TenantNotAllowedError as exc:
        sys.stderr.write(f"refused: {exc}\n")
        return 2

    tenants = ", ".join(sorted(str(t) for t in settings.allowed_tenant_ids))
    sys.stdout.write(f"ok: allowed tenants = {tenants}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
