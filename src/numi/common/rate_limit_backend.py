"""Generic fixed-window counting backends — the shared primitive behind
both the Gateway's per-key rate limiting (`gateway.domain.rate_limiter
.RateLimiter`) and the Agent's alert-triggered-investigation cooldown
(`agent.alert_trigger`): "has this key been used more than N times in the
last W seconds?" is the same question either way, just with N=1 for a
cooldown. Two backends satisfy the same interface: an in-memory fixed-window
counter for tests/single-instance local dev, and Redis for anything running
more than one replica — a counter that only counts within one process is
silently wrong the moment a second instance exists, which is exactly the
bug `RedisRateLimitBackend` exists to avoid (see gateway/api/state.py's
`_build_rate_limit_backend`, the first caller this was written for).
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod


class RateLimitBackend(ABC):
    @abstractmethod
    async def increment_and_check(self, key: str, limit: int, window_seconds: int = 60) -> bool:
        """Returns True if the call is within budget (and records it),
        False if the limit has been exceeded."""


class InMemoryRateLimitBackend(RateLimitBackend):
    def __init__(self) -> None:
        self._buckets: dict[str, tuple[int, float]] = {}  # key -> (count, window_start)

    async def increment_and_check(self, key: str, limit: int, window_seconds: int = 60) -> bool:
        now = time.time()
        count, window_start = self._buckets.get(key, (0, now))
        if now - window_start >= window_seconds:
            count, window_start = 0, now
        count += 1
        self._buckets[key] = (count, window_start)
        return count <= limit


class RedisRateLimitBackend(RateLimitBackend):
    """Production backend: a fixed window per key.

    The window's expiry is set once, when the key is created (`SET ... NX
    EX`), and INCR never touches it. It used to be INCR + EXPIRE on every
    call, which pushed the expiry out again each time: any key used at
    least once per window never expired, so its "per minute" count grew
    forever until the key was locked out for good. Found live: Numi's
    monitor, probing every few seconds, was RATE_LIMITED on every server
    after ~100 calls; a busy DBA session would have hit the same wall.
    The pipeline runs as one MULTI/EXEC transaction, so the two commands
    can't be split by an expiry in between."""

    def __init__(self, redis_client) -> None:
        self._redis = redis_client

    async def increment_and_check(self, key: str, limit: int, window_seconds: int = 60) -> bool:
        pipe = self._redis.pipeline()
        pipe.set(key, 0, ex=window_seconds, nx=True)
        pipe.incr(key)
        _created, count = await pipe.execute()
        return int(count) <= limit
