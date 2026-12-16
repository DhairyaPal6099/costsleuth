"""Shared fixtures.

Tests marked ``sandbox`` talk to a real tenant. They are deselected by default
(see pyproject addopts); run them with ``pytest -m sandbox``. Even then, each one
is refused unless COSTSLEUTH_SANDBOX_TENANT_ID is in COSTSLEUTH_ALLOWED_TENANT_IDS.
"""

from __future__ import annotations

import os
from uuid import UUID

import pytest

from costsleuth.core.settings import Settings, TenantNotAllowedError, get_settings


@pytest.fixture(autouse=True)
def _clear_settings_cache() -> None:
    get_settings.cache_clear()


@pytest.fixture
def sandbox_tenant_id() -> UUID:
    raw = os.environ.get("COSTSLEUTH_SANDBOX_TENANT_ID")
    if not raw:
        pytest.fail("sandbox tests need COSTSLEUTH_SANDBOX_TENANT_ID")
    settings = Settings()
    try:
        return settings.require_tenant(raw)
    except TenantNotAllowedError as exc:
        pytest.fail(f"refusing to run sandbox tests: {exc}")
