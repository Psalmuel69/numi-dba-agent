"""Fixed-window counting in Redis — the shared primitive behind both the
Gateway's per-key rate limiting (`gateway.domain.rate_limiter.RateLimiter`)
and the Agent's alert-triggered-investigation cooldown
(`agent.alert_trigger`): "has this key been used more than N times in the
last W seconds?" is the same question either way, just with N=1 for a
cooldown. In Redis, so the counts are shared by every replica and survive a
restart.
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from numi.common.config import Settings


class RateLimitBackend(ABC):
    @abstractmethod
    async def increment_and_check(self, key: str, limit: int, window_seconds: int = 60) -> bool:
        """Returns True if the call is within budget (and records it),
        False if the limit has been exceeded."""


class RedisRateLimitBackend(RateLimitBackend):
    """A fixed window per key.

    The window's expiry is set once, when the key is created (`SET ... NX
    EX`), and INCR never touches it. INCR + EXPIRE on every call would push
    the expiry out each time, so a key used at least once per window (the
    monitor probes every few seconds) would never expire and would end up
    locked out for good. The pipeline runs as one MULTI/EXEC transaction, so
    the two commands can't be split by an expiry in between."""

    def __init__(self, redis_client) -> None:
        self._redis = redis_client

    async def increment_and_check(self, key: str, limit: int, window_seconds: int = 60) -> bool:
        pipe = self._redis.pipeline()
        pipe.set(key, 0, ex=window_seconds, nx=True)
        pipe.incr(key)
        _created, count = await pipe.execute()
        return int(count) <= limit


def build_rate_limit_backend(settings: Settings) -> RateLimitBackend:
    import redis.asyncio as redis

    return RedisRateLimitBackend(redis.from_url(settings.redis_url))
