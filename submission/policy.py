"""Gateway reliability policy — THIS is the file you edit (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. Every decision here reacts only to signals the gateway
passes in (status, retry-after, inflight, recent p95 TTFT); nothing detects
which lab scenario is running.

Rules: standard library only; do not import from vlab/; keep hook signatures.
"""
from __future__ import annotations

import random
import threading
import time

# --------------------------------------------------------------------------
# Tunables. The lab reads these; justify each value in REPORT.md.
# --------------------------------------------------------------------------
CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",  # 12 slots, ~0.17 s service time: cheap degrade path
    "max_attempts": 2,                   # 1 retry per model: enough for transient 5xx, low amplification
    "request_timeout_s": 10.0,           # per provider call
    "max_inflight": 14,                  # ~6 slots in service + ~8 queued ≈ 0.5 s queue wait (Little)
    "tenant_rate_per_s": 10.0,           # > 8 req/s of one normal tenant, < noisy 30 req/s; 3 tenants x 10 > capacity -> shedding caps the rest
    "tenant_burst": 15,                  # ~1.5 s of refill: absorbs Poisson bursts of a normal tenant
    "breaker_failure_threshold": 4,      # consecutive failures that open the breaker
    "breaker_reset_s": 2.0,              # how long the breaker stays open before a probe
}

# Retry/backoff knobs (module constants, not read by the harness).
BACKOFF_BASE_S = 0.05     # first retry window: U(0, 0.05 s)
BACKOFF_CAP_S = 0.25      # never sleep more than this on a plain 5xx
RETRY_AFTER_CAP_S = 1.0   # honour retry-after, but never past 1 s (TTFT SLO is 0.8 s)

RETRYABLE = {429, 500, 502, 503, 504}


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    Exponential backoff with full jitter: U(0, min(cap, base * 2^(attempt-1))).
    If the provider sent retry-after (429), wait at least that long, but cap it
    so a single retry cannot burn the whole TTFT budget on its own.
    """
    window = min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2 ** max(0, attempt - 1)))
    delay = rng.uniform(0.0, window)
    if retry_after_s is not None and retry_after_s > 0:
        delay = max(delay, min(retry_after_s, RETRY_AFTER_CAP_S))
    return delay


def is_retryable(status: int) -> bool:
    """Retry only transient failures: 429 (rate limit), 5xx overload/gateway
    errors and 504 timeouts. Other 4xx (400, 401, 403, 404, 422) are
    deterministic: retrying them only adds load and latency."""
    return status in RETRYABLE


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """closed -> open after N consecutive failures -> half-open after `reset_s`
    (exactly one probe goes through) -> closed on success / open on failure."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = failure_threshold
        self.reset_s = reset_s
        self.state = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self.probe_in_flight = False
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            if self.state == "closed":
                return True
            if self.state == "open":
                if now() - self.opened_at >= self.reset_s:
                    self.state = "half_open"
                    self.probe_in_flight = True
                    return True          # this caller is the single probe
                return False
            # half_open: only the probe may pass
            if not self.probe_in_flight:
                self.probe_in_flight = True
                return True
            return False

    def record(self, success: bool) -> None:
        with self.lock:
            if success:
                self.state = "closed"
                self.failures = 0
                self.probe_in_flight = False
                return
            if self.state == "half_open":
                self._open()
                return
            self.failures += 1
            if self.failures >= self.failure_threshold:
                self._open()

    def _open(self) -> None:
        self.state = "open"
        self.opened_at = now()
        self.failures = 0
        self.probe_in_flight = False


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Refill `rate_per_s` tokens per second up to `burst`; one token per
    request. Thread-safe."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = float(rate_per_s)
        self.burst = float(burst)
        self.tokens = float(burst)
        self.ts = now()
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            t = now()
            self.tokens = min(self.burst, self.tokens + (t - self.ts) * self.rate_per_s)
            self.ts = t
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
SHED_P95_MS = 750.0  # recent p95 already at the SLO edge -> stop admitting extra queue


def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Fail fast (503) instead of queueing a request that would miss the SLO.
    Hard cap on inflight; plus a softer latency guard that only kicks in when
    the queue is already non-trivial."""
    cap = int(CONFIG["max_inflight"])
    if inflight >= cap:
        return True
    if recent_p95_ttft_ms is not None and recent_p95_ttft_ms > SHED_P95_MS and inflight >= cap // 2:
        return True
    return False


def now() -> float:
    return time.monotonic()