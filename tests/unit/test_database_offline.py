"""A database that is offline on purpose is reported as exactly that, and is
not a failure. Found live: an intentionally offline database was described
as "may be offline, restoring, in single-user mode or missing, or Numi's
login isn't mapped to it" at every maintenance review, although the
Gateway's own catalog already said it was offline."""

from __future__ import annotations

import datetime as dt

import pytest

from numi.common.config import Settings
from numi.common.database_states import (
    catalog_state_detail,
    driver_refusal_detail,
    live_state_detail,
)
from numi.common.models.execution import ExecutionRequest
from numi.common.models.failures import FailureCode, NumiError
from numi.common.models.target import DatabaseTarget, Environment, Platform
from numi.common.models.tool import ToolCallResponse, ToolCallStatus
from numi.execution.service import ExecutionService
from numi.gateway.domain.catalog import DiscoveredDatabase, InMemoryCatalogStore, ServerCatalog
from numi.gateway.domain.servers import ServerRegistry
from numi.gateway.domain.target_validation import TargetValidator

_SQL_4060 = (
    "('42000', '[42000] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]Cannot open database "
    '"LegacyArchive" requested by the login. The login failed. (4060) (SQLDriverConnect)\')'
)


# --- wording -------------------------------------------------------------------------------


def test_deliberate_states_are_offline_and_problem_states_stay_failures():
    code, text = live_state_detail("LegacyArchive", "sqlserver-dev-01", "OFFLINE", "MULTI_USER")
    assert code == "DATABASE_OFFLINE"
    assert text.startswith("LegacyArchive is offline on sqlserver-dev-01")
    assert live_state_detail("db", "s", "RESTORING", "MULTI_USER")[0] == "DATABASE_OFFLINE"
    assert live_state_detail("db", "s", "ONLINE", "SINGLE_USER")[0] == "DATABASE_OFFLINE"
    assert live_state_detail("db", "s", "ONLINE", "RESTRICTED_USER")[0] == "DATABASE_OFFLINE"
    # These need a DBA: they stay failures.
    for state, words in (
        ("RECOVERY_PENDING", "RECOVERY_PENDING"),
        ("SUSPECT", "SUSPECT"),
        ("EMERGENCY", "EMERGENCY"),
        ("RECOVERING", "still recovering"),
    ):
        code, text = live_state_detail("db", "s", state, "MULTI_USER")
        assert code == "DATABASE_UNAVAILABLE" and words in text and "A DBA needs to look at it" in text
    code, text = live_state_detail("db", "s", "ONLINE", "MULTI_USER")
    assert code == "DATABASE_UNAVAILABLE" and "isn't mapped" in text
    code, text = live_state_detail("db", "s", None, None)
    assert code == "DATABASE_UNAVAILABLE" and "doesn't exist" in text


def test_postgres_and_mysql_already_say_why():
    assert driver_refusal_detail(
        'database "reports" is not currently accepting connections', "reports", "pg"
    )[0] == "DATABASE_OFFLINE"
    assert "doesn't exist" in driver_refusal_detail('database "nope" does not exist', "nope", "pg")[1]
    assert "doesn't exist" in driver_refusal_detail("(1049, \"Unknown database 'x'\")", "x", "my")[1]
    assert driver_refusal_detail(_SQL_4060, "LegacyArchive", "sql") is None  # needs the lookup


def test_the_catalog_answer_says_when_the_state_was_seen():
    seen = dt.datetime(2026, 10, 7, 1, 35, tzinfo=dt.UTC)
    text = catalog_state_detail("LegacyArchive", "sqlserver-dev-01", "offline", seen)
    assert text.startswith("LegacyArchive is offline on sqlserver-dev-01 (as of 01:35 UTC)")
    assert "didn't try to connect" in text


# --- the Execution Service: the live state, looked up when a database is refused ----------------


def _request(platform=Platform.SQLSERVER, database="LegacyArchive") -> ExecutionRequest:
    return ExecutionRequest(
        execution_id="exec_test",
        tool_id="database.get_health",
        tool_version="1.0.0",
        platform=platform,
        server_id="sqlserver-dev-01",
        database=database,
        arguments={},
        max_execution_time=30,
        max_result_rows=100,
    )


def _refusing_service(error: str, state: dict | None | Exception = None) -> tuple[ExecutionService, list]:
    async def factory(request):
        raise RuntimeError(error)

    service = ExecutionService(Settings(_env_file=None), credential_provider=None, adapter_factory=factory)  # type: ignore[arg-type]
    lookups: list = []

    async def lookup(request):
        lookups.append(request.database)
        if isinstance(state, Exception):
            raise state
        return state

    service._sqlserver_database_state = lookup  # type: ignore[method-assign]
    return service, lookups


@pytest.mark.asyncio
async def test_a_refused_sql_server_database_is_explained_from_its_live_state():
    offline = {"state_desc": "OFFLINE", "user_access_desc": "MULTI_USER"}
    service, lookups = _refusing_service(_SQL_4060, offline)
    result = await service.execute(_request())
    assert lookups == ["LegacyArchive"]
    assert result.success is False and result.error_code == "DATABASE_OFFLINE"
    assert result.error_detail.startswith("LegacyArchive is offline on sqlserver-dev-01")

    pending = {"state_desc": "RECOVERY_PENDING", "user_access_desc": "MULTI_USER"}
    service, _ = _refusing_service(_SQL_4060, pending)
    result = await service.execute(_request())
    assert result.error_code == "DATABASE_UNAVAILABLE" and "RECOVERY_PENDING" in result.error_detail

    service, _ = _refusing_service(_SQL_4060, None)  # no such database any more
    result = await service.execute(_request())
    assert result.error_code == "DATABASE_UNAVAILABLE" and "doesn't exist" in result.error_detail


@pytest.mark.asyncio
async def test_without_a_state_the_general_reason_stands():
    service, _ = _refusing_service(_SQL_4060, TimeoutError())
    result = await service.execute(_request())
    assert result.error_code == "DATABASE_UNAVAILABLE"
    assert "wouldn't open this database" in result.error_detail


@pytest.mark.asyncio
async def test_no_lookup_when_the_driver_already_says_why_or_the_server_is_down():
    service, lookups = _refusing_service('database "reports" is not currently accepting connections')
    result = await service.execute(_request(Platform.POSTGRESQL, "reports"))
    assert result.error_code == "DATABASE_OFFLINE" and lookups == []

    service, lookups = _refusing_service("Login timeout expired (0) (SQLDriverConnect)")
    result = await service.execute(_request())
    assert result.error_code == "DATABASE_UNAVAILABLE" and lookups == []  # the server, not one database


# --- the Gateway: answered from the catalog, no connection tried -------------------------------


async def _validator(state: str) -> TargetValidator:
    catalog = InMemoryCatalogStore()
    await catalog.put(
        ServerCatalog(
            server_id="sqlserver-dev-01",
            discovered_at=dt.datetime.now(dt.UTC),
            databases=[DiscoveredDatabase(name="LegacyArchive", state=state)],
        )
    )
    return TargetValidator(ServerRegistry("config/servers.yaml"), catalog)


@pytest.mark.asyncio
async def test_the_gateway_answers_straight_away_for_a_database_offline_on_purpose():
    target = DatabaseTarget(
        environment=Environment.DEVELOPMENT, instance="sqlserver-dev-01", database="legacyarchive"
    )
    for state in ("offline", "restoring"):
        validator = await _validator(state)
        with pytest.raises(NumiError) as exc:
            await validator.validate(target, ["environment", "instance", "database"])
        assert exc.value.code == FailureCode.DATABASE_OFFLINE
        assert exc.value.detail.startswith("LegacyArchive is ")  # the catalog's own spelling
        assert "on sqlserver-dev-01 (as of" in exc.value.detail
    # A database in trouble is still tried: the live state then says exactly what's wrong.
    validator = await _validator("recovery_pending")
    ctx = await validator.validate(target, ["environment", "instance", "database"])
    assert ctx.server.id == "sqlserver-dev-01"


# --- the Agent: the state is the answer, not "I can't do that" ----------------------------------


@pytest.mark.asyncio
async def test_the_agent_reports_the_state_as_its_answer():
    from tests.unit.test_orchestrator_self_correction import (
        _action,
        _FakeToolClient,
        _orchestrator,
        _state_and_investigation,
    )

    message = "LegacyArchive is offline on sqlserver-dev-01 (as of 01:35 UTC), so Numi didn't try to connect."
    client = _FakeToolClient(
        ToolCallResponse(status=ToolCallStatus.DENIED, failure_code="DATABASE_OFFLINE", message=message)
    )
    orchestrator = _orchestrator(client)
    state, investigation = _state_and_investigation()

    reply = await orchestrator._submit_and_relay(state, investigation, _action(), "dev", "dba_l2@example.com")

    assert reply is not None and reply.text == message
    assert reply.status == "denied" and client.submit_count == 1  # no retry on another database
