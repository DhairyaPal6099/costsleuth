from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from azure.core.credentials import AccessToken, AccessTokenInfo, TokenRequestOptions
from azure.identity import AzureCliCredential, DefaultAzureCredential
from pydantic import ValidationError

from costsleuth.azure import credentials as creds_mod
from costsleuth.azure.credentials import (
    ARM_SCOPE,
    TenantGuardedCredential,
    get_credential,
    token_tenant_id,
)
from costsleuth.core.settings import Settings, TenantNotAllowedError

T1 = UUID("11111111-1111-1111-1111-111111111111")
T2 = UUID("22222222-2222-2222-2222-222222222222")
OTHER = UUID("99999999-9999-9999-9999-999999999999")


def _jwt(claims: dict[str, Any]) -> str:
    def seg(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{seg({'alg': 'none'})}.{seg(claims)}.sig"


class FakeInner:
    """Stands in for an azure-identity credential; issues tokens for ``issue_tid``."""

    def __init__(self, issue_tid: UUID | None = None, raw: str | None = None) -> None:
        self.issue_tid = issue_tid
        self.raw = raw
        self.calls: list[str | None] = []
        self.closed = False

    def _token(self, requested: str | None) -> str:
        self.calls.append(requested)
        if self.raw is not None:
            return self.raw
        return _jwt({"tid": str(self.issue_tid or requested)})

    def get_token(
        self,
        *scopes: str,
        claims: str | None = None,
        tenant_id: str | None = None,
        enable_cae: bool = False,
        **kwargs: Any,
    ) -> AccessToken:
        return AccessToken(self._token(tenant_id), 4_102_444_800)

    def get_token_info(
        self, *scopes: str, options: TokenRequestOptions | None = None
    ) -> AccessTokenInfo:
        return AccessTokenInfo(self._token((options or {}).get("tenant_id")), 4_102_444_800)

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> FakeInner:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Settings:
    monkeypatch.chdir(tmp_path)
    for var in ("AZURE_AUTH", "AZURE_CLIENT_ID", "AZURE_CERTIFICATE_PATH"):
        monkeypatch.delenv(f"COSTSLEUTH_{var}", raising=False)
    monkeypatch.setenv("COSTSLEUTH_ALLOWED_TENANT_IDS", f"{T1},{T2}")
    return Settings()


def test_token_tenant_id_reads_tid() -> None:
    assert token_tenant_id(_jwt({"tid": str(T1)})) == T1


@pytest.mark.parametrize(
    "token", ["opaque", "a.!!!.c", _jwt({}), _jwt({"tid": "nope"}), _jwt({"tid": 5})]
)
def test_token_tenant_id_fails_closed(token: str) -> None:
    with pytest.raises(TenantNotAllowedError):
        token_tenant_id(token)


def test_guard_refuses_unlisted_tenant_at_construction(settings: Settings) -> None:
    with pytest.raises(TenantNotAllowedError):
        TenantGuardedCredential(FakeInner(), OTHER, settings)


@pytest.mark.parametrize("method", ["get_token", "get_token_info"])
def test_default_tenant_is_passed_to_inner(settings: Settings, method: str) -> None:
    inner = FakeInner()
    cred = TenantGuardedCredential(inner, T1, settings)
    getattr(cred, method)(ARM_SCOPE)
    assert inner.calls == [str(T1)]


def test_other_allowlisted_tenant_is_allowed(settings: Settings) -> None:
    inner = FakeInner()
    cred = TenantGuardedCredential(inner, T1, settings)
    cred.get_token(ARM_SCOPE, tenant_id=str(T2))
    cred.get_token_info(ARM_SCOPE, options={"tenant_id": str(T2)})
    assert inner.calls == [str(T2), str(T2)]


def test_unlisted_tenant_is_refused_before_inner_is_called(settings: Settings) -> None:
    inner = FakeInner()
    cred = TenantGuardedCredential(inner, T1, settings)
    with pytest.raises(TenantNotAllowedError):
        cred.get_token(ARM_SCOPE, tenant_id=str(OTHER))
    with pytest.raises(TenantNotAllowedError):
        cred.get_token_info(ARM_SCOPE, options={"tenant_id": str(OTHER)})
    assert inner.calls == []


@pytest.mark.parametrize("issued", [OTHER, T2])
@pytest.mark.parametrize("method", ["get_token", "get_token_info"])
def test_token_for_wrong_tenant_is_refused(settings: Settings, issued: UUID, method: str) -> None:
    # Even a token for a different *allowlisted* tenant is wrong if we asked for T1.
    cred = TenantGuardedCredential(FakeInner(issue_tid=issued), T1, settings)
    with pytest.raises(TenantNotAllowedError, match="got one for tenant"):
        getattr(cred, method)(ARM_SCOPE)


def test_unreadable_token_is_refused(settings: Settings) -> None:
    cred = TenantGuardedCredential(FakeInner(raw="opaque"), T1, settings)
    with pytest.raises(TenantNotAllowedError):
        cred.get_token(ARM_SCOPE)


def test_caller_options_are_not_mutated(settings: Settings) -> None:
    opts: TokenRequestOptions = {"enable_cae": True}
    TenantGuardedCredential(FakeInner(), T1, settings).get_token_info(ARM_SCOPE, options=opts)
    assert opts == {"enable_cae": True}


def test_context_manager_closes_inner(settings: Settings) -> None:
    inner = FakeInner()
    with TenantGuardedCredential(inner, T1, settings):
        pass
    assert inner.closed


def test_factory_refuses_unlisted_tenant(settings: Settings) -> None:
    with pytest.raises(TenantNotAllowedError):
        get_credential(settings, OTHER)


@pytest.mark.parametrize(
    ("mode", "expected"),
    [("cli", AzureCliCredential), ("default", DefaultAzureCredential)],
)
def test_factory_builds_configured_credential(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, mode: str, expected: type
) -> None:
    monkeypatch.setenv("COSTSLEUTH_AZURE_AUTH", mode)
    cred = get_credential(Settings(), T1)
    assert isinstance(cred._inner, expected)
    assert cred.tenant_id == T1


def test_factory_builds_certificate_credential(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path
) -> None:
    # CertificateCredential parses the PEM eagerly, so record its arguments instead.
    seen: dict[str, Any] = {}

    class Recorder(FakeInner):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__()
            seen.update(kwargs)

    monkeypatch.setattr(creds_mod, "CertificateCredential", Recorder)
    pem = tmp_path / "sp.pem"
    monkeypatch.setenv("COSTSLEUTH_AZURE_AUTH", "certificate")
    monkeypatch.setenv("COSTSLEUTH_AZURE_CLIENT_ID", "00000000-0000-0000-0000-000000000001")
    monkeypatch.setenv("COSTSLEUTH_AZURE_CERTIFICATE_PATH", str(pem))
    cred = get_credential(Settings(), T1)
    assert isinstance(cred._inner, Recorder)
    assert seen == {
        "tenant_id": str(T1),
        "client_id": "00000000-0000-0000-0000-000000000001",
        "certificate_path": str(pem),
        "additionally_allowed_tenants": [str(T2)],
    }


def test_certificate_mode_needs_client_id_and_path(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    monkeypatch.setenv("COSTSLEUTH_AZURE_AUTH", "certificate")
    with pytest.raises(ValidationError, match="AZURE_CLIENT_ID"):
        Settings()
