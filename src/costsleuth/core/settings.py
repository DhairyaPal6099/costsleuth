"""Runtime settings, loaded from environment variables or a local .env file.

The tenant allowlist is mandatory: CostSleuth refuses to start without one, and
every call that targets an Entra tenant must pass ``Settings.require_tenant``.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class TenantNotAllowedError(PermissionError):
    """Raised when code tries to target an Entra tenant outside ALLOWED_TENANT_IDS."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="COSTSLEUTH_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    # Comma-separated Entra tenant IDs this install may talk to. Required, non-empty.
    allowed_tenant_ids: Annotated[frozenset[UUID], NoDecode]

    # The app's own login. `costsleuth db upgrade` creates it; it must not own the tables.
    database_url: str = Field(
        default="postgresql+psycopg://costsleuth_service:costsleuth@localhost:5432/costsleuth",
        repr=False,
    )
    # Owner of the schema. Only `costsleuth db upgrade` needs it.
    database_admin_url: str | None = Field(default=None, repr=False)
    log_level: str = Field(default="INFO", pattern=r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL)$")

    # How to authenticate to Azure: "cli" (the operator's az login), "default"
    # (DefaultAzureCredential chain, minus interactive browser), or "certificate"
    # (service principal; needs azure_client_id and azure_certificate_path).
    azure_auth: Literal["cli", "default", "certificate"] = "cli"
    azure_client_id: str | None = None
    azure_certificate_path: Path | None = None

    @field_validator("allowed_tenant_ids", mode="before")
    @classmethod
    def _parse_tenant_ids(cls, value: object) -> object:
        if isinstance(value, str):
            value = [part.strip() for part in value.split(",") if part.strip()]
        return value

    @field_validator("allowed_tenant_ids")
    @classmethod
    def _non_empty(cls, value: frozenset[UUID]) -> frozenset[UUID]:
        if not value:
            raise ValueError("COSTSLEUTH_ALLOWED_TENANT_IDS must list at least one tenant ID")
        return value

    @model_validator(mode="after")
    def _certificate_auth_complete(self) -> Self:
        if self.azure_auth == "certificate" and not (
            self.azure_client_id and self.azure_certificate_path
        ):
            raise ValueError(
                "COSTSLEUTH_AZURE_AUTH=certificate needs COSTSLEUTH_AZURE_CLIENT_ID "
                "and COSTSLEUTH_AZURE_CERTIFICATE_PATH"
            )
        return self

    def require_tenant(self, tenant_id: UUID | str) -> UUID:
        """Return the tenant ID as a UUID, or raise if it is not allowlisted."""
        try:
            tid = tenant_id if isinstance(tenant_id, UUID) else UUID(tenant_id)
        except ValueError as exc:
            raise TenantNotAllowedError(f"not a valid tenant ID: {tenant_id!r}") from exc
        if tid not in self.allowed_tenant_ids:
            raise TenantNotAllowedError(f"tenant {tid} is not in COSTSLEUTH_ALLOWED_TENANT_IDS")
        return tid


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
