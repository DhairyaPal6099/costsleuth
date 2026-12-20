"""HTTP client for Azure Resource Manager, with retries and per-API rate limits.

Everything CostSleuth sends to ``management.azure.com`` goes through
:class:`AzureClient`. It does three things on top of httpx:

* **Retries.** 429 and 503 are retried for every method, because the request was
  not processed. 408, 500, 502, 504 and network errors are retried only for
  idempotent requests (GET and HEAD, or a call marked ``idempotent=True`` such as
  the read-only Cost Management Query POST). A server wait hint wins over the
  backoff; with no hint the delay is exponential with full jitter.
* **Cost Management QPU budget.** The Query API allows 12 QPU per 10 s, 60 per
  minute and 600 per hour, per tenant. :class:`QpuBudget` waits before a query
  until all three windows have room, then records what the response says the
  query actually cost.
* **Resource Graph pacing.** ARG reports ``x-ms-user-quota-remaining`` and
  ``x-ms-user-quota-resets-after`` (hh:mm:ss) on every response. When the quota
  reaches zero, the next query waits for the reset plus jitter.

Bearer tokens are only ever sent to the ARM host, so a ``nextLink`` that points
elsewhere can't leak one.

Sources (checked 2026-12-20):
https://learn.microsoft.com/azure/azure-resource-manager/management/request-limits-and-throttling
https://learn.microsoft.com/azure/cost-management-billing/costs/manage-automation
https://learn.microsoft.com/azure/governance/resource-graph/concepts/guidance-for-throttled-requests
"""

from __future__ import annotations

import logging
import random
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import Enum
from types import TracebackType
from typing import Any, Self
from urllib.parse import urljoin, urlsplit
from uuid import UUID

import httpx
from azure.core.credentials import TokenCredential

from costsleuth.azure.credentials import ARM_SCOPE

ARM_ENDPOINT = "https://management.azure.com"

QPU_RETRY_AFTER = "x-ms-ratelimit-microsoft.costmanagement-qpu-retry-after"
QPU_CONSUMED = "x-ms-ratelimit-microsoft.costmanagement-qpu-consumed"
QPU_REMAINING = "x-ms-ratelimit-microsoft.costmanagement-qpu-remaining"
ARG_REMAINING = "x-ms-user-quota-remaining"
ARG_RESETS_AFTER = "x-ms-user-quota-resets-after"

_ALWAYS_RETRY = frozenset({429, 503})
_RETRY_IF_IDEMPOTENT = frozenset({408, 500, 502, 504})

log = logging.getLogger(__name__)

Clock = Callable[[], float]
Sleep = Callable[[float], None]


class Api(Enum):
    """Which ARM API a request belongs to; decides the rate limit that applies."""

    ARM = "arm"
    RESOURCE_GRAPH = "arg"
    COST_QUERY = "cost_query"


class AzureRequestError(Exception):
    """A request failed for good. Carries ARM's error code and request IDs for support."""

    def __init__(self, response: httpx.Response) -> None:
        self.status_code = response.status_code
        self.code, self.message = _error_body(response)
        self.request_id = response.headers.get("x-ms-request-id")
        self.correlation_id = response.headers.get("x-ms-correlation-request-id")
        super().__init__(
            f"{response.request.method} {response.request.url.path} -> {self.status_code} "
            f"{self.code or ''}: {self.message or ''} (request id {self.request_id})"
        )


class ThrottledError(AzureRequestError):
    """Still throttled after every retry, or asked to wait longer than allowed."""


class QpuBudgetError(RuntimeError):
    """The QPU budget would make the caller wait longer than ``max_wait``."""


def _error_body(response: httpx.Response) -> tuple[str | None, str | None]:
    try:
        error = response.json().get("error") or {}
        return error.get("code"), error.get("message")
    except (ValueError, AttributeError):
        return None, response.text[:200] or None


# --------------------------------------------------------------------------- hints


def parse_retry_after(value: str | None, now: datetime | None = None) -> float | None:
    """Seconds from a ``Retry-After`` value: delta-seconds or an HTTP-date."""
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, (when - (now or datetime.now(UTC))).total_seconds())


def parse_hms(value: str | None) -> float | None:
    """Seconds from ARG's ``hh:mm:ss`` (fractional seconds allowed)."""
    if not value:
        return None
    match = re.fullmatch(r"\s*(\d+):(\d{1,2}):(\d{1,2}(?:\.\d+)?)\s*", value)
    if not match:
        return None
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def parse_qpu_remaining(value: str | None) -> list[float]:
    """Every number in the QPU ``remaining`` header.

    Microsoft documents this header only as a "list of remaining quotas", without a
    format, so this reads the numbers and nothing else. A sandbox test checks the
    real format.
    """
    if not value:
        return []
    return [float(n) for n in re.findall(r"-?\d+(?:\.\d+)?", value)]


def server_wait_hint(response: httpx.Response) -> float | None:
    """The longest wait any of the response's throttling headers asks for."""
    h = response.headers
    hints = [
        parse_retry_after(h.get("retry-after")),
        parse_retry_after(h.get(QPU_RETRY_AFTER)),
    ]
    if response.status_code == 429 or h.get(ARG_REMAINING, "").strip() == "0":
        hints.append(parse_hms(h.get(ARG_RESETS_AFTER)))
    found = [x for x in hints if x is not None]
    return max(found) if found else None


# ------------------------------------------------------------------------- budgets


@dataclass(frozen=True)
class Window:
    seconds: float
    limit: float


# Per tenant. Microsoft says these "may be changed as needed".
QPU_WINDOWS = (Window(10, 12), Window(60, 60), Window(3600, 600))


class QpuBudget:
    """Sliding-window QPU budget for one tenant's Cost Management Query calls.

    ``acquire`` reserves an estimate (one QPU per month of data queried) and returns
    a ticket. ``settle`` replaces the estimate with what the response reported.
    A request larger than a window's whole limit is let through once that window is
    empty, otherwise it could never run.
    """

    def __init__(
        self,
        windows: tuple[Window, ...] = QPU_WINDOWS,
        *,
        clock: Clock = time.monotonic,
        sleep: Sleep = time.sleep,
        max_wait: float = 3600.0,
    ) -> None:
        self._windows = windows
        self._clock = clock
        self._sleep = sleep
        self._max_wait = max_wait
        self._spent: deque[list[float]] = deque()  # [timestamp, qpu], oldest first
        self._blocked_until = 0.0
        self._lock = threading.Lock()

    def _wait_needed(self, cost: float, now: float) -> float:
        horizon = max(w.seconds for w in self._windows)
        while self._spent and self._spent[0][0] <= now - horizon:
            self._spent.popleft()
        wait = max(0.0, self._blocked_until - now)
        for w in self._windows:
            in_window = [e for e in self._spent if e[0] > now - w.seconds]
            used = sum(e[1] for e in in_window)
            if not in_window or used + cost <= w.limit:
                continue
            # Wait until enough of the oldest entries leave this window.
            freed = 0.0
            for ts, qpu in in_window:
                freed += qpu
                if used - freed + cost <= w.limit or freed == used:
                    wait = max(wait, ts + w.seconds - now)
                    break
        return wait

    def acquire(self, estimate: float = 1.0) -> list[float]:
        waited = 0.0
        while True:
            with self._lock:
                now = self._clock()
                wait = self._wait_needed(estimate, now)
                if wait <= 0:
                    ticket = [now, estimate]
                    self._spent.append(ticket)
                    return ticket
            if waited + wait > self._max_wait:
                raise QpuBudgetError(
                    f"Cost Management QPU budget needs a {wait:.0f}s wait "
                    f"(already waited {waited:.0f}s, limit {self._max_wait:.0f}s)"
                )
            self._sleep(wait)
            waited += wait

    def settle(self, ticket: list[float], response: httpx.Response) -> None:
        """Record the reported cost; pause the budget if the server says it's spent."""
        with self._lock:
            consumed = parse_qpu_remaining(response.headers.get(QPU_CONSUMED))
            if consumed:
                ticket[1] = consumed[0]
            remaining = parse_qpu_remaining(response.headers.get(QPU_REMAINING))
            retry_after = parse_retry_after(response.headers.get(QPU_RETRY_AFTER))
            if retry_after is not None and (
                response.status_code == 429 or any(r <= 0 for r in remaining)
            ):
                self._blocked_until = max(self._blocked_until, self._clock() + retry_after)


class ArgPacer:
    """Waits before a Resource Graph query when the user's quota is used up."""

    def __init__(
        self,
        *,
        clock: Clock = time.monotonic,
        sleep: Sleep = time.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self._clock = clock
        self._sleep = sleep
        self._rng = rng or random.Random()  # noqa: S311 (jitter, not security)
        self._resume_at = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            delay = self._resume_at - self._clock()
        if delay > 0:
            self._sleep(delay)

    def observe(self, response: httpx.Response) -> None:
        remaining = response.headers.get(ARG_REMAINING, "").strip()
        reset = parse_hms(response.headers.get(ARG_RESETS_AFTER))
        if remaining == "0" and reset is not None:
            # Microsoft's guidance: random 1-4x the reset time so parallel
            # workers don't all fire when the quota resets.
            delay = reset * self._rng.uniform(1.0, 4.0)
            with self._lock:
                self._resume_at = max(self._resume_at, self._clock() + delay)


_registry_lock = threading.Lock()
_qpu_budgets: dict[UUID, QpuBudget] = {}
_arg_pacers: dict[UUID, ArgPacer] = {}


def qpu_budget_for(tenant_id: UUID) -> QpuBudget:
    """The process-wide QPU budget for one tenant (the quota is per tenant)."""
    with _registry_lock:
        return _qpu_budgets.setdefault(tenant_id, QpuBudget())


def arg_pacer_for(tenant_id: UUID) -> ArgPacer:
    """The process-wide ARG pacer for the principal CostSleuth uses in one tenant."""
    with _registry_lock:
        return _arg_pacers.setdefault(tenant_id, ArgPacer())


# -------------------------------------------------------------------------- client


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 6
    base_delay: float = 1.0
    max_backoff: float = 60.0
    # A server hint longer than this fails the call instead of stalling the worker.
    max_server_wait: float = 300.0


class AzureClient:
    """Authenticated ARM client for one tenant. Use as a context manager."""

    def __init__(
        self,
        credential: TokenCredential,
        tenant_id: UUID,
        *,
        policy: RetryPolicy | None = None,
        qpu_budget: QpuBudget | None = None,
        arg_pacer: ArgPacer | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep: Sleep = time.sleep,
        rng: random.Random | None = None,
        timeout: float = 60.0,
    ) -> None:
        self._credential = credential
        self.tenant_id = tenant_id
        self._policy = policy or RetryPolicy()
        self._qpu = qpu_budget or qpu_budget_for(tenant_id)
        self._arg = arg_pacer or arg_pacer_for(tenant_id)
        self._sleep = sleep
        self._rng = rng or random.Random()  # noqa: S311 (jitter, not security)
        self._http = httpx.Client(
            base_url=ARM_ENDPOINT, transport=transport, timeout=timeout, follow_redirects=False
        )

    def _url(self, url: str) -> str:
        full = urljoin(ARM_ENDPOINT + "/", url)
        parts = urlsplit(full)
        if parts.scheme != "https" or parts.hostname != urlsplit(ARM_ENDPOINT).hostname:
            raise ValueError(f"refusing to send an ARM token to {parts.scheme}://{parts.netloc}")
        return full

    def _backoff(self, attempt: int, hint: float | None) -> float:
        if hint is not None:
            return hint + self._rng.uniform(0, min(1.0, hint * 0.1 + 0.1))
        ceiling = min(self._policy.max_backoff, self._policy.base_delay * 2**attempt)
        return self._rng.uniform(0, ceiling)

    def request(
        self,
        method: str,
        url: str,
        *,
        api: Api = Api.ARM,
        params: Mapping[str, str] | None = None,
        json: Any = None,
        idempotent: bool | None = None,
        estimated_qpu: float = 1.0,
    ) -> httpx.Response:
        """Send a request with retries; return the successful response or raise."""
        method = method.upper()
        full_url = self._url(url)
        safe = idempotent if idempotent is not None else method in {"GET", "HEAD"}
        retryable = _ALWAYS_RETRY | (_RETRY_IF_IDEMPOTENT if safe else frozenset())

        for attempt in range(self._policy.max_attempts):
            last = attempt == self._policy.max_attempts - 1
            ticket = self._qpu.acquire(estimated_qpu) if api is Api.COST_QUERY else None
            if api is Api.RESOURCE_GRAPH:
                self._arg.wait()
            token = self._credential.get_token(ARM_SCOPE).token
            try:
                response = self._http.request(
                    method,
                    full_url,
                    params=params,
                    json=json,
                    headers={"Authorization": f"Bearer {token}"},
                )
            except httpx.TransportError as exc:
                if not safe or last:
                    raise
                delay = self._backoff(attempt, None)
                log.warning("%s %s: %s; retry in %.1fs", method, url, type(exc).__name__, delay)
                self._sleep(delay)
                continue

            if ticket is not None:
                self._qpu.settle(ticket, response)
            if api is Api.RESOURCE_GRAPH:
                self._arg.observe(response)

            if response.is_success:
                return response
            if response.status_code not in retryable or last:
                error = ThrottledError if response.status_code == 429 else AzureRequestError
                raise error(response)

            hint = server_wait_hint(response)
            if hint is not None and hint > self._policy.max_server_wait:
                raise ThrottledError(response)
            delay = self._backoff(attempt, hint)
            log.warning(
                "%s %s -> %d; retry %d in %.1fs",
                method,
                url,
                response.status_code,
                attempt + 1,
                delay,
            )
            self._sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
