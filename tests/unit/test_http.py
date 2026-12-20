"""AzureClient retries and rate limits, against canned responses.

Header names and example values follow Microsoft Learn (see costsleuth.azure.http).
"""

from __future__ import annotations

import random
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
from azure.core.credentials import AccessToken

from costsleuth.azure.http import (
    ARG_REMAINING,
    ARG_RESETS_AFTER,
    QPU_CONSUMED,
    QPU_REMAINING,
    QPU_RETRY_AFTER,
    Api,
    ArgPacer,
    AzureClient,
    AzureRequestError,
    QpuBudget,
    QpuBudgetError,
    RetryPolicy,
    ThrottledError,
    Window,
    parse_hms,
    parse_qpu_remaining,
    parse_retry_after,
    server_wait_hint,
)

TENANT = UUID("11111111-1111-1111-1111-111111111111")
SUBS = "/subscriptions?api-version=2022-12-01"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeCredential:
    def __init__(self) -> None:
        self.calls = 0

    def get_token(self, *scopes: str, **kwargs: Any) -> AccessToken:
        self.calls += 1
        return AccessToken("tok", 4_102_444_800)


Responder = Callable[[httpx.Request], httpx.Response]


def scripted(*responses: httpx.Response | Exception) -> tuple[list[httpx.Request], Responder]:
    seen: list[httpx.Request] = []
    queue = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    return seen, handler


def resp(status: int, headers: dict[str, str] | None = None, body: Any = None) -> httpx.Response:
    return httpx.Response(status, headers=headers, json=body if body is not None else {})


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def client(clock: FakeClock, handler: Responder, **kwargs: Any) -> AzureClient:
    kwargs.setdefault("qpu_budget", QpuBudget(clock=clock, sleep=clock.sleep))
    kwargs.setdefault("arg_pacer", ArgPacer(clock=clock, sleep=clock.sleep, rng=random.Random(1)))
    return AzureClient(
        FakeCredential(),
        TENANT,
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        rng=random.Random(0),
        **kwargs,
    )


# ------------------------------------------------------------------------ parsing


@pytest.mark.parametrize(
    ("value", "expected"), [("17", 17.0), (" 2.5 ", 2.5), ("-3", 0.0), ("", None), ("x", None)]
)
def test_parse_retry_after_seconds(value: str, expected: float | None) -> None:
    assert parse_retry_after(value) == expected


def test_parse_retry_after_http_date() -> None:
    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    assert parse_retry_after("Sun, 20 Dec 2026 12:00:30 GMT", now) == 30.0
    assert parse_retry_after("Sun, 20 Dec 2026 11:00:00 GMT", now) == 0.0


@pytest.mark.parametrize(
    ("value", "expected"),
    [("00:00:03", 3.0), ("01:02:03", 3723.0), ("00:00:00.5", 0.5), ("3", None), (None, None)],
)
def test_parse_hms(value: str | None, expected: float | None) -> None:
    assert parse_hms(value) == expected


def test_parse_qpu_remaining_reads_numbers_only() -> None:
    assert parse_qpu_remaining("QueriesPerTenantPer10Sec:11,PerMin:59") == [10.0, 11.0, 59.0]
    assert parse_qpu_remaining(None) == []


def test_wait_hint_takes_the_longest() -> None:
    r = resp(429, {"retry-after": "5", QPU_RETRY_AFTER: "8", ARG_RESETS_AFTER: "00:00:03"})
    assert server_wait_hint(r) == 8.0


def test_arg_reset_is_a_hint_only_when_quota_is_spent() -> None:
    assert server_wait_hint(resp(200, {ARG_REMAINING: "10", ARG_RESETS_AFTER: "00:00:03"})) is None
    assert server_wait_hint(resp(500, {ARG_REMAINING: "0", ARG_RESETS_AFTER: "00:00:03"})) == 3.0


# ------------------------------------------------------------------------ retries


def test_success_sends_bearer_token(clock: FakeClock) -> None:
    seen, handler = scripted(resp(200, body={"value": []}))
    with client(clock, handler) as c:
        assert c.request("GET", SUBS).json() == {"value": []}
    assert seen[0].headers["authorization"] == "Bearer tok"
    assert seen[0].url.host == "management.azure.com"


def test_429_is_retried_after_retry_after(clock: FakeClock) -> None:
    seen, handler = scripted(resp(429, {"retry-after": "7"}), resp(200))
    with client(clock, handler) as c:
        c.request("GET", SUBS)
    assert len(seen) == 2
    assert 7.0 <= clock.sleeps[0] <= 8.0


@pytest.mark.parametrize("status", [429, 503])
def test_post_is_retried_when_not_processed(clock: FakeClock, status: int) -> None:
    seen, handler = scripted(resp(status), resp(200))
    with client(clock, handler) as c:
        c.request("POST", "/x/action")
    assert len(seen) == 2


@pytest.mark.parametrize("status", [500, 502, 504, 408])
def test_post_is_not_retried_on_server_error(clock: FakeClock, status: int) -> None:
    seen, handler = scripted(resp(status, body={"error": {"code": "Boom", "message": "no"}}))
    with client(clock, handler) as c, pytest.raises(AzureRequestError) as exc:
        c.request("POST", "/x/action")
    assert len(seen) == 1
    assert (exc.value.status_code, exc.value.code) == (status, "Boom")


def test_idempotent_post_is_retried_on_server_error(clock: FakeClock) -> None:
    seen, handler = scripted(resp(500), resp(502), resp(200))
    with client(clock, handler) as c:
        c.request("POST", "/q", idempotent=True)
    assert len(seen) == 3


def test_backoff_grows_with_full_jitter(clock: FakeClock) -> None:
    seen, handler = scripted(*[resp(500)] * 5, resp(200))
    with client(clock, handler) as c:
        c.request("GET", SUBS)
    assert len(seen) == 6
    for attempt, delay in enumerate(clock.sleeps):
        assert 0 <= delay <= 2**attempt


def test_transport_errors_are_retried_for_get_only(clock: FakeClock) -> None:
    boom = httpx.ConnectError("reset")
    seen, handler = scripted(boom, resp(200))
    with client(clock, handler) as c:
        c.request("GET", SUBS)
    assert len(seen) == 2

    seen, handler = scripted(boom)
    with client(clock, handler) as c, pytest.raises(httpx.ConnectError):
        c.request("POST", "/x/action")
    assert len(seen) == 1


def test_client_errors_are_not_retried(clock: FakeClock) -> None:
    seen, handler = scripted(resp(403, {"x-ms-request-id": "rid"}, {"error": {"code": "Denied"}}))
    with client(clock, handler) as c, pytest.raises(AzureRequestError) as exc:
        c.request("GET", SUBS)
    assert len(seen) == 1
    assert (exc.value.code, exc.value.request_id) == ("Denied", "rid")
    assert not isinstance(exc.value, ThrottledError)


def test_gives_up_after_max_attempts(clock: FakeClock) -> None:
    seen, handler = scripted(*[resp(429, {"retry-after": "1"})] * 3)
    with (
        client(clock, handler, policy=RetryPolicy(max_attempts=3)) as c,
        pytest.raises(ThrottledError),
    ):
        c.request("GET", SUBS)
    assert len(seen) == 3


def test_refuses_to_wait_longer_than_max_server_wait(clock: FakeClock) -> None:
    _, handler = scripted(resp(429, {"retry-after": "3600"}))
    with client(clock, handler) as c, pytest.raises(ThrottledError):
        c.request("GET", SUBS)
    assert clock.sleeps == []


def test_token_is_fetched_per_attempt(clock: FakeClock) -> None:
    _, handler = scripted(resp(503), resp(200))
    c = client(clock, handler)
    c.request("GET", SUBS)
    assert c._credential.calls == 2  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/subscriptions",
        "http://management.azure.com/subscriptions",
        "https://management.azure.com.evil.example/x",
        "//evil.example/x",
    ],
)
def test_token_is_never_sent_off_host(clock: FakeClock, url: str) -> None:
    seen, handler = scripted(resp(200))
    with client(clock, handler) as c, pytest.raises(ValueError, match="refusing"):
        c.request("GET", url)
    assert seen == []


def test_absolute_next_link_on_arm_host_is_allowed(clock: FakeClock) -> None:
    seen, handler = scripted(resp(200))
    with client(clock, handler) as c:
        c.request("GET", "https://management.azure.com/subscriptions?$skiptoken=abc")
    assert seen[0].url.params["$skiptoken"] == "abc"


# ---------------------------------------------------------------------- QPU budget


def budget(clock: FakeClock, *windows: Window, max_wait: float = 3600) -> QpuBudget:
    return QpuBudget(windows, clock=clock, sleep=clock.sleep, max_wait=max_wait)


def test_budget_allows_up_to_the_limit_then_waits(clock: FakeClock) -> None:
    b = budget(clock, Window(10, 12))
    for _ in range(12):
        b.acquire(1)
    assert clock.sleeps == []
    b.acquire(1)
    assert clock.sleeps == [10.0]


def test_budget_uses_every_window(clock: FakeClock) -> None:
    b = budget(clock, Window(10, 12), Window(60, 20))
    for _ in range(20):
        b.acquire(1)
    # 20 used in the last minute; the 60 s window, not the 10 s one, decides.
    b.acquire(1)
    assert clock.now - 1000.0 >= 60.0


def test_budget_lets_an_oversized_query_run_alone(clock: FakeClock) -> None:
    b = budget(clock, Window(10, 12))
    b.acquire(30)
    assert clock.sleeps == []
    b.acquire(1)
    assert clock.sleeps == [10.0]


def test_budget_settles_to_the_reported_cost(clock: FakeClock) -> None:
    b = budget(clock, Window(10, 12))
    ticket = b.acquire(12)
    b.settle(ticket, resp(200, {QPU_CONSUMED: "2"}))
    for _ in range(10):
        b.acquire(1)
    assert clock.sleeps == []


def test_budget_pauses_when_server_reports_exhausted(clock: FakeClock) -> None:
    b = budget(clock, Window(10, 12))
    ticket = b.acquire(1)
    b.settle(ticket, resp(200, {QPU_REMAINING: "0", QPU_RETRY_AFTER: "30"}))
    b.acquire(1)
    assert clock.sleeps == [30.0]


def test_budget_refuses_waits_beyond_max_wait(clock: FakeClock) -> None:
    b = budget(clock, Window(3600, 1), max_wait=60)
    b.acquire(1)
    with pytest.raises(QpuBudgetError):
        b.acquire(1)


def test_cost_query_is_metered_and_retried_on_qpu_429(clock: FakeClock) -> None:
    b = budget(clock, Window(10, 12))
    seen, handler = scripted(
        resp(429, {QPU_RETRY_AFTER: "4", QPU_CONSUMED: "0"}),
        resp(200, {QPU_CONSUMED: "3"}),
    )
    with client(clock, handler, qpu_budget=b) as c:
        c.request("POST", "/q", api=Api.COST_QUERY, idempotent=True, estimated_qpu=3)
    assert len(seen) == 2
    assert clock.sleeps[0] >= 4.0
    assert sum(e[1] for e in b._spent) == 3


def test_arm_calls_do_not_touch_the_qpu_budget(clock: FakeClock) -> None:
    b = budget(clock, Window(10, 1))
    _, handler = scripted(resp(200), resp(200))
    with client(clock, handler, qpu_budget=b) as c:
        c.request("GET", SUBS)
        c.request("GET", SUBS)
    assert clock.sleeps == []


# ------------------------------------------------------------------------ ARG pacing


def test_arg_waits_for_reset_when_quota_is_spent(clock: FakeClock) -> None:
    spent = {ARG_REMAINING: "0", ARG_RESETS_AFTER: "00:00:05"}
    _, handler = scripted(resp(200, spent), resp(200, {ARG_REMAINING: "14"}))
    with client(clock, handler) as c:
        c.request("POST", "/arg", api=Api.RESOURCE_GRAPH, idempotent=True)
        assert clock.sleeps == []
        c.request("POST", "/arg", api=Api.RESOURCE_GRAPH, idempotent=True)
    # Microsoft's guidance: a random 1-4x multiple of the reset time.
    assert 5.0 <= clock.sleeps[0] <= 20.0


def test_arg_does_not_wait_while_quota_remains(clock: FakeClock) -> None:
    ok = {ARG_REMAINING: "10", ARG_RESETS_AFTER: "00:00:03"}
    _, handler = scripted(resp(200, ok), resp(200, ok))
    with client(clock, handler) as c:
        c.request("POST", "/arg", api=Api.RESOURCE_GRAPH, idempotent=True)
        c.request("POST", "/arg", api=Api.RESOURCE_GRAPH, idempotent=True)
    assert clock.sleeps == []
