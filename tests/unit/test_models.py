from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import ForeignKeyConstraint, Table

from costsleuth.cli import main
from costsleuth.db.models import Base

UNLISTED = "99999999-9999-9999-9999-999999999999"
TABLES = list(Base.metadata.tables.values())


@pytest.mark.parametrize("table", TABLES, ids=lambda t: t.name)
def test_every_table_is_tenant_scoped(table: Table) -> None:
    if table.name != "tenant":
        assert not table.c.tenant_id.nullable


@pytest.mark.parametrize("table", TABLES, ids=lambda t: t.name)
def test_references_between_tenant_tables_include_the_tenant(table: Table) -> None:
    for fk in table.constraints:
        if isinstance(fk, ForeignKeyConstraint) and fk.referred_table.name != "tenant":
            pairs = {(e.parent.name, e.column.name) for e in fk.elements}
            assert ("tenant_id", "tenant_id") in pairs


def test_db_upgrade_needs_admin_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COSTSLEUTH_ALLOWED_TENANT_IDS", "11111111-1111-1111-1111-111111111111")
    monkeypatch.delenv("COSTSLEUTH_DATABASE_ADMIN_URL", raising=False)
    assert main(["db", "upgrade"]) == 2
    assert "COSTSLEUTH_DATABASE_ADMIN_URL" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["tenant", "add", "--entra-tenant-id", UNLISTED, "--name", "x"],
        ["ingest", "inventory", "--tenant", str(UUID(int=1)), "--entra-tenant-id", UNLISTED],
        ["ingest", "changes", "--tenant", str(UUID(int=1)), "--entra-tenant-id", UNLISTED],
        ["ingest", "costs", "--tenant", str(UUID(int=1)), "--entra-tenant-id", UNLISTED],
    ],
)
def test_cli_refuses_unlisted_tenants(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COSTSLEUTH_ALLOWED_TENANT_IDS", "11111111-1111-1111-1111-111111111111")
    assert main(argv) == 2
    assert "refused" in capsys.readouterr().err
