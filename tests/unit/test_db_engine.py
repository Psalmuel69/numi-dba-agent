"""The control database's connection pool checks a connection before using
it, so restarting the database alone costs a reconnect, not failed requests."""

from __future__ import annotations

from numi.gateway.infrastructure.db.session import make_engine


def test_a_server_database_pool_checks_connections_before_use():
    engine = make_engine("postgresql+asyncpg://numi:secret@localhost:5432/numi_control")
    assert engine.pool._pre_ping is True


def test_sqlite_keeps_its_own_settings():
    engine = make_engine("sqlite+aiosqlite:///:memory:")
    assert engine.dialect.name == "sqlite"
