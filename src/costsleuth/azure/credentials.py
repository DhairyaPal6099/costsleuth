"""Azure credentials that can only ever obtain tokens for allowlisted tenants.

Self-hosted installs authenticate as the operator (``az login``) or as a service
principal with a certificate. Whatever the source, every credential CostSleuth
hands to an Azure client is a :class:`TenantGuardedCredential`, which enforces
the tenant allowlist three times:

1. before a token is requested (the requested tenant must be allowlisted);
2. inside azure-identity, which is built with ``additionally_allowed_tenants``
   set to the allowlist only, so it refuses any other tenant on its own;
3. after a token comes back (its ``tid`` claim must be the requested tenant).

Check 3 catches the case where the operator's ``az login`` default tenant is not
the one we asked for. The claim is read without verifying the signature: the
token came straight from Entra, and the goal is to refuse the wrong tenant, not
to authenticate the token.
"""

from __future__ import annotations

import base64
import binascii
import json
from types import TracebackType
from typing import Any, Protocol, Self
from uuid import UUID

from azure.core.credentials import (
    AccessToken,
    AccessTokenInfo,
    SupportsTokenInfo,
    TokenCredential,
    TokenRequestOptions,
)
from azure.identity import AzureCliCredential, CertificateCredential, DefaultAzureCredential

from costsleuth.core.settings import Settings, TenantNotAllowedError

ARM_SCOPE = "https://management.azure.com/.default"


class _InnerCredential(TokenCredential, SupportsTokenInfo, Protocol):
    def close(self) -> None: ...


def token_tenant_id(token: str) -> UUID:
    """Return the ``tid`` claim of an Entra access token (signature not verified)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        return UUID(str(claims["tid"]))
    except (IndexError, KeyError, TypeError, ValueError, binascii.Error) as exc:
        raise TenantNotAllowedError("access token has no readable tid claim") from exc


class TenantGuardedCredential:
    """Wraps an azure-identity credential and refuses tenants outside the allowlist."""

    def __init__(self, inner: _InnerCredential, tenant_id: UUID, settings: Settings) -> None:
        self._inner = inner
        self._settings = settings
        self.tenant_id = settings.require_tenant(tenant_id)

    def _target(self, requested: str | None) -> UUID:
        return self._settings.require_tenant(requested or self.tenant_id)

    @staticmethod
    def _check_issued(token: str, target: UUID) -> None:
        issued = token_tenant_id(token)
        if issued != target:
            raise TenantNotAllowedError(
                f"asked for a token in tenant {target} but got one for tenant {issued}"
            )

    def get_token(
        self,
        *scopes: str,
        claims: str | None = None,
        tenant_id: str | None = None,
        enable_cae: bool = False,
        **kwargs: Any,
    ) -> AccessToken:
        target = self._target(tenant_id)
        token = self._inner.get_token(
            *scopes, claims=claims, tenant_id=str(target), enable_cae=enable_cae, **kwargs
        )
        self._check_issued(token.token, target)
        return token

    def get_token_info(
        self, *scopes: str, options: TokenRequestOptions | None = None
    ) -> AccessTokenInfo:
        opts: TokenRequestOptions = dict(options or {})  # type: ignore[assignment]
        target = self._target(opts.get("tenant_id"))
        opts["tenant_id"] = str(target)
        info = self._inner.get_token_info(*scopes, options=opts)
        self._check_issued(info.token, target)
        return info

    def close(self) -> None:
        self._inner.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


def get_credential(settings: Settings, tenant_id: UUID | str) -> TenantGuardedCredential:
    """Build the configured credential for one allowlisted tenant."""
    tid = settings.require_tenant(tenant_id)
    others = sorted(str(t) for t in settings.allowed_tenant_ids if t != tid)
    inner: _InnerCredential
    if settings.azure_auth == "cli":
        inner = AzureCliCredential(tenant_id=str(tid), additionally_allowed_tenants=others)
    elif settings.azure_auth == "default":
        # DefaultAzureCredential has no single tenant_id argument; the guard passes
        # the tenant on every get_token call, and the allowlist bounds the rest.
        inner = DefaultAzureCredential(
            additionally_allowed_tenants=others,
            exclude_interactive_browser_credential=True,
        )
    else:
        assert settings.azure_client_id is not None  # noqa: S101 (checked by Settings)
        assert settings.azure_certificate_path is not None  # noqa: S101
        inner = CertificateCredential(
            tenant_id=str(tid),
            client_id=settings.azure_client_id,
            certificate_path=str(settings.azure_certificate_path),
            additionally_allowed_tenants=others,
        )
    return TenantGuardedCredential(inner, tid, settings)
