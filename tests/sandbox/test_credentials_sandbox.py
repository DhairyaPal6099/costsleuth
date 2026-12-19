"""Lists the sandbox tenant's subscriptions with the configured credential.

Run with ``pytest -m sandbox`` after ``az login --tenant <sandbox tenant>``.
"""

from __future__ import annotations

from uuid import UUID

import httpx
import pytest

from costsleuth.azure.credentials import ARM_SCOPE, get_credential
from costsleuth.core.settings import Settings

# Subscriptions - List: https://learn.microsoft.com/rest/api/resources/subscriptions/list
SUBSCRIPTIONS_URL = "https://management.azure.com/subscriptions?api-version=2022-12-01"


@pytest.mark.sandbox
def test_lists_sandbox_subscriptions(sandbox_tenant_id: UUID) -> None:
    with get_credential(Settings(), sandbox_tenant_id) as cred:
        token = cred.get_token(ARM_SCOPE).token

    resp = httpx.get(SUBSCRIPTIONS_URL, headers={"Authorization": f"Bearer {token}"}, timeout=30)
    resp.raise_for_status()
    subs = resp.json()["value"]

    assert subs, "the sandbox tenant should have at least one visible subscription"
    assert {UUID(s["tenantId"]) for s in subs} == {sandbox_tenant_id}
