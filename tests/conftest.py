from __future__ import annotations

import os

import pytest
import pytest_asyncio

from numi.common.config import Settings
from numi.common.identity import FileIdentityProvider
from numi.common.rate_limit_backend import RedisRateLimitBackend
from numi.gateway.domain.catalog import InMemoryCatalogStore
from numi.gateway.domain.policy_engine import PolicyEngine
from numi.gateway.domain.rate_limiter import RateLimiter
from numi.gateway.domain.servers import ServerRegistry
from numi.gateway.domain.target_validation import TargetContext, TargetValidator
from numi.gateway.domain.tool_registry import ToolRegistry
from numi.gateway.infrastructure.db.session import Database
from tests.fake_redis import FakeRedis

# Tests run against the committed example server list and credentials and
# their own identity file, never a deployment's own (gitignored) config, so
# they pass or fail the same on every machine and in CI. Live database tests
# use the real servers and credentials. The control database is in memory.
EXAMPLE_SERVERS = "config/servers.example.yaml"
TEST_IDENTITY = "tests/fixtures/identity.yaml"
os.environ.setdefault("IDENTITY_CONFIG_PATH", TEST_IDENTITY)
os.environ.setdefault("CONTROL_DB_URL", "sqlite+aiosqlite:///:memory:")
if not os.environ.get("RUN_LIVE_DB_TESTS"):
    os.environ.setdefault("SERVERS_CONFIG_PATH", EXAMPLE_SERVERS)
    os.environ.setdefault("CREDENTIALS_CONFIG_PATH", "config/credentials.example.yaml")


@pytest.fixture(autouse=True)
def _redis_in_memory(monkeypatch):
    """Redis (rate limits, saved conversations) without a Redis server."""
    import redis.asyncio

    monkeypatch.setattr(redis.asyncio, "from_url", lambda *_a, **_k: FakeRedis())


@pytest.fixture
def settings() -> Settings:
    return Settings()


@pytest.fixture
def identity_provider() -> FileIdentityProvider:
    return FileIdentityProvider(TEST_IDENTITY)


@pytest.fixture
def server_registry() -> ServerRegistry:
    return ServerRegistry(EXAMPLE_SERVERS)


@pytest.fixture
def catalog_store() -> InMemoryCatalogStore:
    return InMemoryCatalogStore()


@pytest.fixture
def target_validator(
    server_registry: ServerRegistry, catalog_store: InMemoryCatalogStore
) -> TargetValidator:
    return TargetValidator(server_registry, catalog_store)


@pytest.fixture
def make_ctx(server_registry: ServerRegistry):
    """Factory: build a TargetContext for a registered server id (+ optional
    database, honouring any per-db override)."""

    from numi.common.models.target import DatabaseTarget

    def _make(server_id: str, database: str = "AppDB") -> TargetContext:
        server = server_registry.by_id(server_id)
        assert server is not None, f"no such server in {EXAMPLE_SERVERS}: {server_id}"
        eff = server.effective_for(database)
        return TargetContext(
            target=DatabaseTarget(
                environment=server.environment, instance=server.id, database=database
            ),
            server=server,
            database=database,
            criticality=eff.criticality,
            classification=eff.classification,
            allowed_roles=eff.allowed_roles,
            discovered_database=None,
        )

    return _make


@pytest.fixture
def policy_engine() -> PolicyEngine:
    return PolicyEngine("config/policy.yaml")


@pytest.fixture
def tool_registry(settings: Settings) -> ToolRegistry:
    return ToolRegistry(settings)


@pytest.fixture
def rate_limiter() -> RateLimiter:
    return RateLimiter("config/rate_limits.yaml", RedisRateLimitBackend(FakeRedis()))


@pytest_asyncio.fixture
async def db() -> Database:
    database = Database("sqlite+aiosqlite:///:memory:")
    await database.create_all()
    yield database
    await database.dispose()
