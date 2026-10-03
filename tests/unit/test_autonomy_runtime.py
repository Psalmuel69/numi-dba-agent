"""The monitor's runtime wiring (agent.autonomy.runtime), the `/incidents`
commands, and the guards around the reserved autonomous channel."""

from __future__ import annotations

import pytest

from numi.agent.autonomy.commands import incident_detail_command, incidents_command
from numi.agent.autonomy.probes import MONITOR_ACCOUNT, MonitoredServer
from numi.agent.autonomy.runtime import (
    AutonomyRuntime,
    parse_interval_overrides,
    select_monitored_servers,
)
from numi.common.config import Settings
from numi.common.models.identity import AUTONOMOUS_CHANNEL
from numi.common.models.incident import IncidentEventView, IncidentState
from numi.common.models.tool import ToolCallResponse, ToolCallStatus
from tests.unit.test_autonomy_incidents import FakeIncidentClient, FakeNotifier

_REGISTERED = [
    {"id": "postgres-dev-02", "platform": "postgresql", "environment": "development", "aliases": ["pg2"]},
    {"id": "kika-prod", "platform": "postgresql", "environment": "production", "aliases": []},
    {"id": "sqlserver-dev-01", "platform": "sqlserver", "environment": "development", "aliases": []},
]


def test_interval_overrides_parse_and_skip_bad_entries():
    assert parse_interval_overrides("kika-prod:300, other:600,bad,x:abc,") == {"kika-prod": 300, "other": 600}
    assert parse_interval_overrides("fast:5") == {"fast": 15}  # floor


def test_monitored_servers_resolve_ids_and_aliases_and_skip_unknown_ones():
    servers = select_monitored_servers(
        _REGISTERED,
        "pg2, kika-prod, nope, postgres-dev-02",
        default_interval=120,
        overrides={"kika-prod": 300},
    )
    assert servers == [
        MonitoredServer("postgres-dev-02", "postgresql", "development", 120),
        MonitoredServer("kika-prod", "postgresql", "production", 300),
    ]


class FakeMonitorClient(FakeIncidentClient):
    """Tool calls answered from a per-tool script, plus the incident store."""

    def __init__(self, answers: dict[str, list[dict] | str]):
        super().__init__()
        self.answers = answers
        self.submitted = []
        self.samples = []

    async def submit(self, request):
        self.submitted.append(request)
        answer = self.answers.get(request.tool_id, [])
        if isinstance(answer, str):
            return ToolCallResponse(status=ToolCallStatus.FAILED, failure_code=answer, message="down")
        return ToolCallResponse(status=ToolCallStatus.EXECUTED, result={"rows": answer}, message="Completed.")

    async def add_metric_samples(self, samples):
        self.samples.extend(samples)

    async def metric_baseline(self, server_id, metric, *, window_hours=24):
        return None

    async def metric_trend(self, server_id, metric, *, window_hours=168):
        return None


def _runtime(client, **overrides) -> AutonomyRuntime:
    settings = Settings(
        _env_file=None, monitor_servers="postgres-dev-02", incident_slack_channel="C_INC", **overrides
    )
    return AutonomyRuntime(settings=settings, tool_client=client, notifier=FakeNotifier())


_BLOCKED = [
    {
        "blocked_session_id": 201,
        "blocking_session_id": 100,
        "blocked_seconds": 400,
        "blocking_state": "idle in transaction",
        "database_name": "TestDatabase",
    }
]
_SERVER = MonitoredServer("postgres-dev-02", "postgresql", "development", 120)


@pytest.mark.asyncio
async def test_a_cycle_probes_as_the_autonomous_principal_and_opens_an_incident():
    client = FakeMonitorClient(
        {
            "database.get_health": [{"client_connections": 4, "max_connections": 100}],
            "database.get_blocking_sessions": _BLOCKED,
        }
    )
    runtime = _runtime(client)

    detection = await runtime.run_cycle(_SERVER)

    assert [s.kind.value for s in detection.signals] == ["BLOCKING_CHAIN"]
    assert {r.channel for r in client.submitted} == {AUTONOMOUS_CHANNEL}
    assert {r.channel_account_id for r in client.submitted} == {MONITOR_ACCOUNT}
    assert all(
        r.target == {"environment": "development", "instance": "postgres-dev-02"} for r in client.submitted
    )
    # The first cycle also runs the slow checks.
    assert [r.tool_id for r in client.submitted] == [
        "database.get_health",
        "database.get_blocking_sessions",
        "database.get_running_queries",
        "database.get_replication_status",
        "database.get_backup_status",
        "database.get_storage",  # the hourly capacity read, also on the first cycle
    ]
    [incident] = client.incidents.values()
    assert incident.kind == "BLOCKING_CHAIN"
    assert {s.metric for s in client.samples} >= {"connections", "blocked_sessions"}


@pytest.mark.asyncio
async def test_slow_checks_only_run_every_few_cycles():
    client = FakeMonitorClient({})
    runtime = _runtime(client)
    for _ in range(3):
        await runtime.run_cycle(_SERVER)
    tools = [r.tool_id for r in client.submitted]
    assert tools.count("database.get_replication_status") == 1
    assert tools.count("database.get_health") == 3


@pytest.mark.asyncio
async def test_a_dead_server_gets_only_the_health_probe_and_then_an_incident():
    client = FakeMonitorClient({"database.get_health": "DATABASE_UNAVAILABLE"})
    runtime = _runtime(client)
    await runtime.run_cycle(_SERVER)
    await runtime.run_cycle(_SERVER)
    assert {r.tool_id for r in client.submitted} == {"database.get_health"}
    [incident] = client.incidents.values()
    assert incident.kind == "SERVER_UNREACHABLE"


def test_monitoring_is_off_without_a_server_list():
    runtime = AutonomyRuntime(settings=Settings(_env_file=None), tool_client=None, notifier=None)
    assert runtime.enabled is False
    runtime.start()  # must not create any task (and must not need an event loop)


def test_incidents_post_to_the_digest_channel_when_no_incident_channel_is_set():
    runtime = AutonomyRuntime(
        settings=Settings(_env_file=None, daily_report_slack_channel="C_DIGEST"),
        tool_client=None,
        notifier=None,
    )
    assert runtime.incidents._channel_id == "C_DIGEST"


# --- /incidents commands -------------------------------------------------------


@pytest.mark.asyncio
async def test_incidents_command_lists_open_and_recently_closed():
    client = FakeMonitorClient({"database.get_blocking_sessions": _BLOCKED})
    runtime = _runtime(client)
    await runtime.run_cycle(_SERVER)
    text = await incidents_command(client)
    assert "Open incidents (1)" in text
    assert "Blocking chain on postgres-dev-02" in text

    [incident] = client.incidents.values()
    client.incidents[incident.incident_id] = incident.model_copy(update={"state": IncidentState.RECOVERED})
    text = await incidents_command(client)
    assert "No open incidents" in text
    assert "Recently closed" in text


@pytest.mark.asyncio
async def test_incident_detail_shows_evidence_and_timeline():
    client = FakeMonitorClient({"database.get_blocking_sessions": _BLOCKED})
    await _runtime(client).run_cycle(_SERVER)
    [incident] = client.incidents.values()

    async def events(incident_id):
        return [IncidentEventView(event_type="DETECTED", payload={}, created_at=incident.detected_at)]

    client.incident_events = events
    text = await incident_detail_command(client, incident.incident_id)
    assert incident.incident_id in text
    assert "Head blocker: session 100" in text
    assert "Timeline" in text and "Detected" in text
    assert "No incident" in await incident_detail_command(client, "inc_missing")


# --- the reserved channel ---------------------------------------------------------


def test_the_agent_refuses_chat_on_the_reserved_autonomous_channel():
    from fastapi.testclient import TestClient

    from numi.agent.api.app import create_app
    from numi.common.service_auth import ServiceTokenIssuer

    settings = Settings(_env_file=None, service_jwt_secret="s", service_jwt_issuer="numi-internal")
    app = create_app(settings)
    token = ServiceTokenIssuer("s", "numi-internal").issue(service_name="channels", audience="numi-agent")
    with TestClient(app) as client:
        chat = client.post(
            "/v1/chat",
            headers={"X-Service-Token": token},
            json={
                "channel": "autonomous",
                "channel_account_id": "x",
                "conversation_id": "c",
                "message": "hi",
            },
        )
        event = client.post(
            "/v1/chat/events",
            headers={"X-Service-Token": token},
            json={
                "channel": "autonomous",
                "channel_account_id": "x",
                "conversation_id": "c",
                "approval_id": "a",
                "decision": "approve",
            },
        )
    assert chat.status_code == 400
    assert event.status_code == 400


@pytest.mark.asyncio
async def test_after_a_restart_each_open_incident_resumes_from_its_own_state():
    """An interrupted investigation is re-run; an already-diagnosed incident
    is not investigated again, only taken on to the act step (here: no
    safe action in the evidence, so it escalates)."""
    from numi.agent.autonomy.detectors import Detection, Signal, SignalKind
    from numi.common.models.incident import IncidentUpdateRequest
    from tests.unit.test_autonomy_responder import FakeOrchestrator

    client = FakeMonitorClient({})
    first = _runtime(client)
    for server_id in ("postgres-dev-02", "sqlserver-dev-01"):
        server = MonitoredServer(server_id, "postgresql", "development", 120)
        signal = Signal(
            kind=SignalKind.BLOCKING_CHAIN, server_id=server_id, severity="MEDIUM", title="t", summary="s"
        )
        await first.incidents.process(server, Detection(signals=[signal], evaluated=frozenset()))
    interrupted, diagnosed = sorted(client.incidents.values(), key=lambda i: i.server_id)
    await client.update_incident(
        interrupted.incident_id, IncidentUpdateRequest(state=IncidentState.INVESTIGATING)
    )
    await client.update_incident(diagnosed.incident_id, IncidentUpdateRequest(state=IncidentState.DIAGNOSED))

    orchestrator = FakeOrchestrator()
    restarted = AutonomyRuntime(
        settings=Settings(_env_file=None, monitor_servers="postgres-dev-02,sqlserver-dev-01"),
        tool_client=client,
        notifier=FakeNotifier(),
        orchestrator=orchestrator,
    )
    restarted.servers = select_monitored_servers(
        _REGISTERED, "postgres-dev-02,sqlserver-dev-01", default_interval=120, overrides={}
    )
    await restarted._resume_open_incidents()
    for task in list(restarted.responder._running.values()):
        await task

    assert [c["server_id"] for c in orchestrator.calls] == [interrupted.server_id]
    assert client.incidents[interrupted.incident_id].state == IncidentState.ESCALATED
    assert client.incidents[diagnosed.incident_id].state == IncidentState.ESCALATED
    assert (diagnosed.incident_id, "INVESTIGATING") not in client.events


def test_an_incident_card_click_is_routed_to_the_monitor_by_approval_id():
    from fastapi.testclient import TestClient

    from numi.agent.api.app import create_app
    from numi.agent.reply import AgentReply
    from numi.common.models.incident import IncidentView
    from numi.common.service_auth import ServiceTokenIssuer

    settings = Settings(_env_file=None, service_jwt_secret="s", service_jwt_issuer="numi-internal")
    app = create_app(settings)
    monitor = app.state.monitor
    calls = []

    async def incident_for_approval(approval_id):
        return IncidentView(incident_id="inc_1", kind="BLOCKING_CHAIN") if approval_id == "appr_inc" else None

    class _Responder:
        async def stop(self):
            pass

        async def handle_approval(self, incident, **kwargs):
            calls.append((incident.incident_id, kwargs))
            return AgentReply(text="routed to the incident")

    monitor.incident_for_approval = incident_for_approval
    monitor.responder = _Responder()
    token = ServiceTokenIssuer("s", "numi-internal").issue(service_name="channels", audience="numi-agent")
    body = {
        "channel": "slack",
        "channel_account_id": "U1",
        "conversation_id": "slack:C:1",
        "approval_id": "appr_inc",
        "decision": "approve",
    }
    with TestClient(app) as client:
        reply = client.post("/v1/chat/events", headers={"X-Service-Token": token}, json=body).json()
        other = client.post(
            "/v1/chat/events", headers={"X-Service-Token": token}, json={**body, "approval_id": "appr_chat"}
        ).json()
    assert reply["text"] == "routed to the incident"
    assert calls == [
        (
            "inc_1",
            {
                "approval_id": "appr_inc",
                "decision": "approve",
                "channel": "slack",
                "channel_account_id": "U1",
            },
        )
    ]
    assert other["text"] != "routed to the incident"  # an ordinary chat approval takes the old path


@pytest.mark.asyncio
async def test_autonomy_command_summarises_policy_breakers_and_metrics():
    from numi.agent.autonomy.commands import autonomy_command

    class _Client:
        async def autonomy_status(self, *, window_days=7):
            return {
                "configured": True,
                "enabled": True,
                "max_level": 3,
                "principal": {"subject_id": "numi-autonomous", "role": "DBA_L2"},
                "levels": {
                    "development": {"database.kill_session": 3, "database.create_index": 1},
                    "production": {"database.kill_session": 2},
                },
                "limits": {
                    "max_actions_per_server_per_hour": 3,
                    "breaker_failure_threshold": 2,
                    "breaker_open_minutes": 60,
                    "kill_session_min_blocked_seconds": 60,
                },
                "servers": {"postgres-dev-02": {"breaker_open": True, "recent_failures": 2}},
                "metrics": {
                    "window_days": 7,
                    "incidents_detected": 4,
                    "incidents_by_kind": {"BLOCKING_CHAIN": 3, "SERVER_UNREACHABLE": 1},
                    "investigations_completed": 3,
                    "autonomous_actions": 2,
                    "verified": 1,
                    "verification_success_rate": 0.5,
                    "human_approvals": {"approved": 1},
                    "escalations": 1,
                    "autonomy_denials": {"AUTONOMY_NOT_PERMITTED": 2},
                    "false_positives": 0,
                    "mean_minutes_to_resolve": 2.5,
                },
            }

    text = await autonomy_command(_Client())
    assert "**Numi autonomy: ON**" in text
    assert "**development** — recommend only: create_index · on its own: kill_session" in text
    assert "**production** — with approval: kill_session" in text
    assert "OPEN on postgres-dev-02 (2 failures)" in text
    assert "2 fixed on its own, 1 verified (50% verification success)" in text
    assert "2 refused by the autonomy policy" in text

    class _Off(_Client):
        async def autonomy_status(self, *, window_days=7):
            return {**await super().autonomy_status(), "enabled": False}

    assert "**Numi autonomy: OFF** (kill switch)" in await autonomy_command(_Off())
