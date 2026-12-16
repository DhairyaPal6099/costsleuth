"""Runtime settings, loaded from environment variables or a local .env file.

The tenant allowlist is mandatory: CostSleuth refuses to start without one, and
every call that targets an Entra tenant must pass ``Settings.require_tenant``.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated
from uuid import UUID

from pydantic import Field, field_validator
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

    database_url: str = "postgresql+psycopg://costsleuth:costsleuth@localhost:5432/costsleuth"
    log_level: str = Field(default="INFO", pattern=r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL)$")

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
