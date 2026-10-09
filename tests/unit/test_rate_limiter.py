"""Rate limit backends (spec §29) — both the in-memory fixed-window counter
(tests/single-instance dev) and the Redis-backed one required for any
multi-instance deployment, plus the Gateway's choice between them."""

from __future__ import annotations

import pytest

from numi.common.config import Settings
from numi.gateway.api.state import _build_rate_limit_backend
from numi.gateway.domain.rate_limiter import (
    InMemoryRateLimitBackend,
    RedisRateLimitBackend,
)


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


# --------------------------------------------------------------------------- #
# InMemoryRateLimitBackend
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_in_memory_backend_allows_up_to_the_limit():
    backend = InMemoryRateLimitBackend()
    for _ in range(5):
        assert await backend.increment_and_check("k", limit=5) is True


@pytest.mark.asyncio
async def test_in_memory_backend_blocks_once_the_limit_is_exceeded():
    backend = InMemoryRateLimitBackend()
    for _ in range(5):
        await backend.increment_and_check("k", limit=5)
    assert await backend.increment_and_check("k", limit=5) is False


@pytest.mark.asyncio
async def test_in_memory_backend_keys_are_independent():
    backend = InMemoryRateLimitBackend()
    for _ in range(5):
        await backend.increment_and_check("k1", limit=5)
    # A different key has its own budget, unaffected by k1 being exhausted.
    assert await backend.increment_and_check("k2", limit=5) is True


@pytest.mark.asyncio
async def test_in_memory_backend_resets_after_the_window_elapses(monkeypatch):
    backend = InMemoryRateLimitBackend()
    now = [1000.0]
    monkeypatch.setattr("numi.common.rate_limit_backend.time.time", lambda: now[0])

    for _ in range(5):
        await backend.increment_and_check("k", limit=5, window_seconds=60)
    assert await backend.increment_and_check("k", limit=5, window_seconds=60) is False

    now[0] += 61  # past the window
    assert await backend.increment_and_check("k", limit=5, window_seconds=60) is True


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
    client share one counter, unlike two `InMemoryRateLimitBackend`s."""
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


def test_gateway_defaults_to_in_memory_backend():
    backend = _build_rate_limit_backend(_settings())
    assert isinstance(backend, InMemoryRateLimitBackend)


def test_gateway_uses_redis_backend_when_configured():
    backend = _build_rate_limit_backend(_settings(rate_limit_backend="redis"))
    assert isinstance(backend, RedisRateLimitBackend)
