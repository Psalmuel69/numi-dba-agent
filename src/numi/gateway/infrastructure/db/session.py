"""Async SQLAlchemy engine/session factory for the control-plane database."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from numi.gateway.infrastructure.db.models import Base


def make_engine(database_url: str) -> AsyncEngine:
    if database_url.startswith("sqlite"):
        # The tests' database. A writer waits up to 30 s for SQLite's
        # single write lock (default 5 s): the monitor, responder and
        # maintenance runner write at once, and a slow CI runner outlasted 5 s.
        return create_async_engine(
            database_url, connect_args={"check_same_thread": False, "timeout": 30}, future=True
        )
    # Each pooled connection is checked before use, so a restart of the
    # control database costs one reconnect, not a burst of failed requests.
    return create_async_engine(database_url, pool_pre_ping=True, future=True)


def make_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def init_models(engine: AsyncEngine) -> None:
    """Create all tables, for the tests' in-memory database. A deployment's
    schema comes from the Alembic migrations (migrations/)."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


class Database:
    """Small convenience wrapper bundling an engine + session factory so
    services can depend on a single object via FastAPI dependency injection."""

    def __init__(self, database_url: str):
        self.engine = make_engine(database_url)
        self.session_factory = make_session_factory(self.engine)

    async def create_all(self) -> None:
        await init_models(self.engine)

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.session_factory() as session:
            yield session

    async def dispose(self) -> None:
        await self.engine.dispose()
