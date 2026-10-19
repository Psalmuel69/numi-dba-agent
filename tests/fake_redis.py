"""The few Redis commands Numi uses (rate-limit windows, saved chat
conversations), in memory, so tests need no Redis server. conftest.py
hands one out wherever the code calls `redis.asyncio.from_url`."""

from __future__ import annotations

import time


class FakeRedis:
    def __init__(self) -> None:
        self._values: dict[str, tuple[str, float | None]] = {}

    def _live(self, key: str) -> str | None:
        value, expires_at = self._values.get(key, (None, None))
        if expires_at is not None and time.time() >= expires_at:
            del self._values[key]
            return None
        return value

    async def get(self, key: str) -> str | None:
        return self._live(key)

    async def set(self, key: str, value, ex: int | None = None, nx: bool = False) -> bool:
        if nx and self._live(key) is not None:
            return False
        self._values[key] = (str(value), time.time() + ex if ex else None)
        return True

    async def incr(self, key: str) -> int:
        current = self._live(key)
        _, expires_at = self._values.get(key, (None, None))
        count = int(current or 0) + 1
        self._values[key] = (str(count), expires_at)
        return count

    def pipeline(self) -> _Pipeline:
        return _Pipeline(self)

    async def aclose(self) -> None:
        return None


class _Pipeline:
    def __init__(self, redis: FakeRedis) -> None:
        self._redis = redis
        self._calls: list = []

    def set(self, *args, **kwargs) -> _Pipeline:
        self._calls.append(lambda: self._redis.set(*args, **kwargs))
        return self

    def incr(self, key: str) -> _Pipeline:
        self._calls.append(lambda: self._redis.incr(key))
        return self

    async def execute(self) -> list:
        return [await call() for call in self._calls]
