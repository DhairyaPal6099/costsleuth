from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pytest
from pydantic import ValidationError

from costsleuth.cli import main
from costsleuth.core.settings import Settings, TenantNotAllowedError

T1 = UUID("11111111-1111-1111-1111-111111111111")
T2 = UUID("22222222-2222-2222-2222-222222222222")
OTHER = UUID("99999999-9999-9999-9999-999999999999")


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Keep a developer's real .env and environment out of these tests.
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("COSTSLEUTH_ALLOWED_TENANT_IDS", raising=False)


def _settings(monkeypatch: pytest.MonkeyPatch, value: str) -> Settings:
    monkeypatch.setenv("COSTSLEUTH_ALLOWED_TENANT_IDS", value)
    return Settings()


def test_parses_comma_separated_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    s = _settings(monkeypatch, f" {T1} , {T2},")
    assert s.allowed_tenant_ids == frozenset({T1, T2})


def test_missing_allowlist_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize("value", ["", " , ", "not-a-uuid"])
def test_empty_or_invalid_allowlist_is_rejected(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    with pytest.raises(ValidationError):
        _settings(monkeypatch, value)


def test_require_tenant_accepts_allowlisted(monkeypatch: pytest.MonkeyPatch) -> None:
    s = _settings(monkeypatch, str(T1))
    assert s.require_tenant(T1) == T1
    assert s.require_tenant(str(T1).upper()) == T1


@pytest.mark.parametrize("tid", [OTHER, str(OTHER), "garbage", ""])
def test_require_tenant_refuses_others(monkeypatch: pytest.MonkeyPatch, tid: UUID | str) -> None:
    s = _settings(monkeypatch, str(T1))
    with pytest.raises(TenantNotAllowedError):
        s.require_tenant(tid)


def test_settings_are_immutable(monkeypatch: pytest.MonkeyPatch) -> None:
    s = _settings(monkeypatch, str(T1))
    with pytest.raises(ValidationError):
        s.allowed_tenant_ids = frozenset({OTHER})  # type: ignore[misc]


def test_cli_check_config(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["check-config"]) == 2
    monkeypatch.setenv("COSTSLEUTH_ALLOWED_TENANT_IDS", str(T1))
    from costsleuth.core.settings import get_settings

    get_settings.cache_clear()
    assert main(["check-config"]) == 0
    assert str(T1) in capsys.readouterr().out
