"""The Redis rate-limit backend (spec §29), shared by every replica."""

from __future__ import annotations

import pytest

from numi.common.config import Settings
from numi.common.rate_limit_backend import RedisRateLimitBackend, build_rate_limit_backend


def _settings(**overrides) -> Settings:
    return Settings(**overrides)


# --------------------------------------------------------------------------- #
# RedisRateLimitBackend — a fake pipeline stands in for a real Redis server.
# --------------------------------------------------------------------------- #


class _FakeRedis:
    """Just enough of Redis's key-expiry semantics to tell a fixed window
    from a sliding one: SET NX EX, INCR (which never touches the expiry)
    and EXPIRE (which always resets it), on a controllable clock."""

    def __init__(self):
        self.now = 0.0
        self.values: dict[str, int] = {}
        self.expires_at: dict[str, float] = {}

    def _expire_due(self, key: str) -> None:
        if key in self.expires_at and self.now >= self.expires_at[key]:
            self.values.pop(key, None)
            self.expires_at.pop(key, None)

    def pipeline(self):
        return _FakePipeline(self)


class _FakePipeline:
    def __init__(self, redis: _FakeRedis):
        self._redis = redis
        self._ops: list[tuple] = []

    def set(self, key: str, value: int, ex: int | None = None, nx: bool = False):
        self._ops.append(("set", key, value, ex, nx))
        return self

    def incr(self, key: str):
        self._ops.append(("incr", key))
        return self

    def expire(self, key: str, seconds: int):
        self._ops.append(("expire", key, seconds))
        return self

    async def execute(self):
        r, results = self._redis, []
        for op in self._ops:
            r._expire_due(op[1])
            if op[0] == "set":
                _, key, value, ex, nx = op
                if nx and key in r.values:
                    results.append(None)
                    continue
                r.values[key] = value
                if ex is not None:
                    r.expires_at[key] = r.now + ex
                results.append(True)
            elif op[0] == "incr":
                r.values[op[1]] = r.values.get(op[1], 0) + 1
                results.append(r.values[op[1]])
            else:
                r.expires_at[op[1]] = r.now + op[2]
                results.append(True)
        return results


@pytest.mark.asyncio
async def test_redis_backend_allows_up_to_the_limit():
    backend = RedisRateLimitBackend(_FakeRedis())
    for _ in range(3):
        assert await backend.increment_and_check("k", limit=3) is True


@pytest.mark.asyncio
async def test_redis_backend_blocks_once_the_limit_is_exceeded():
    fake = _FakeRedis()
    backend = RedisRateLimitBackend(fake)
    for _ in range(3):
        await backend.increment_and_check("k", limit=3)
    assert await backend.increment_and_check("k", limit=3) is False


@pytest.mark.asyncio
async def test_redis_backend_window_does_not_slide_under_steady_use():
    """With INCR + EXPIRE on every call, a key used at least once per window
    would never expire, so a steady caller (the monitor, every few seconds)
    would be locked out for good after `limit` calls in total, not per
    minute."""
    fake = _FakeRedis()
    backend = RedisRateLimitBackend(fake)
    for minute in range(10):
        for tick in range(6):
            fake.now = minute * 60 + tick * 10
            assert await backend.increment_and_check("k", limit=6, window_seconds=60) is True, (
                minute,
                tick,
            )


@pytest.mark.asyncio
async def test_redis_backend_resets_after_its_window():
    fake = _FakeRedis()
    backend = RedisRateLimitBackend(fake)
    for _ in range(3):
        await backend.increment_and_check("k", limit=3)
    assert await backend.increment_and_check("k", limit=3) is False
    fake.now = 61
    assert await backend.increment_and_check("k", limit=3) is True


@pytest.mark.asyncio
async def test_redis_backend_shares_counters_across_separate_instances():
    """The whole point of the Redis backend: two `RedisRateLimitBackend`
    objects (standing in for two Gateway replicas) pointed at the same
    client share one counter."""
    fake = _FakeRedis()
    replica_a = RedisRateLimitBackend(fake)
    replica_b = RedisRateLimitBackend(fake)

    for _ in range(3):
        await replica_a.increment_and_check("k", limit=3)
    # replica_b sees replica_a's usage against the same shared key.
    assert await replica_b.increment_and_check("k", limit=3) is False


# --------------------------------------------------------------------------- #
# GatewayState's choice of backend
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_redis_backend_keys_are_independent():
    backend = RedisRateLimitBackend(_FakeRedis())
    for _ in range(5):
        await backend.increment_and_check("k1", limit=5)
    assert await backend.increment_and_check("k2", limit=5) is True


def test_the_gateway_always_counts_in_redis():
    assert isinstance(build_rate_limit_backend(_settings()), RedisRateLimitBackend)
