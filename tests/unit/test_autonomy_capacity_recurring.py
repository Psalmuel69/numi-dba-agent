"""Stage 5 / M5.2: storage capacity risk (trends and projections) and
recurring incidents (labelled, and never "fixed" in a loop)."""

from __future__ import annotations

import datetime as dt

import pytest

from numi.agent.autonomy.capacity import StorageSnapshot, capacity_signal, parse_storage
from numi.agent.autonomy.detectors import Detection, Signal, SignalKind
from numi.agent.autonomy.incidents import IncidentManager
from numi.agent.autonomy.probes import MonitoredServer
from numi.common.models.incident import IncidentState, IncidentUpdateRequest, MetricTrend
from numi.gateway.domain.incident_store import least_squares_trend
from tests.unit.test_autonomy_incidents import FakeNotifier
from tests.unit.test_autonomy_remediation import ActingClient, _chain, _executed, _responder

MSSQL = MonitoredServer("sqlserver-dev-01", "sqlserver", "development", 120)
PG = MonitoredServer("postgres-dev-02", "postgresql", "development", 120)
DEV = MonitoredServer("postgres-dev-02", "postgresql", "development", 120)


def _trend(mb_per_day: float, *, count=48, span=48.0, latest=0.0) -> MetricTrend:
    return MetricTrend(
        server_id="s",
        metric="m",
        count=count,
        span_hours=span,
        latest=latest,
        slope_per_hour=mb_per_day / 24,
    )


# --- trend -----------------------------------------------------------------------


def test_least_squares_trend_recovers_a_known_slope():
    start = dt.datetime(2026, 9, 1, tzinfo=dt.UTC)
    rows = [(start + dt.timedelta(hours=h), 1000 + 50 * h) for h in range(10)]
    trend = least_squares_trend("s", "m", rows)
    assert trend.count == 10
    assert trend.span_hours == pytest.approx(9)
    assert trend.slope_per_hour == pytest.approx(50)
    assert trend.latest == 1450


def test_a_trend_needs_at_least_two_points():
    trend = least_squares_trend("s", "m", [(dt.datetime.now(dt.UTC), 5.0)])
    assert trend.count == 1 and trend.slope_per_hour == 0 and trend.latest == 5.0


# --- parsing -------------------------------------------------------------------------


def test_postgres_storage_is_database_sizes():
    snap = parse_storage("postgresql", [{"database_name": "app", "database_size_bytes": 50 * 1024 * 1024}])
    assert snap.db_sizes_mb == {"app": 50.0}
    assert snap.limited_files == []


def test_mysql_storage_is_schema_sizes_without_mysqls_own_schemas():
    rows = [
        {"schema_name": "sample_app", "database_name": "sample_app", "database_size_bytes": "185073664"},
        {"schema_name": "mysql", "database_name": "mysql", "database_size_bytes": "8257536"},
        {"schema_name": "sys", "database_name": "sys", "database_size_bytes": "16384"},
        {"database_name": "performance_schema", "database_size_bytes": "0"},
        {"database_name": "information_schema", "database_size_bytes": "0"},
    ]
    snap = parse_storage("mysql", rows)
    assert snap.db_sizes_mb == {"sample_app": 176.5}


def test_sql_server_storage_sums_data_files_and_keeps_only_fixed_limits():
    rows = [
        {
            "database_name": "Sales",
            "file_name": "Sales",
            "type_desc": "ROWS",
            "size_mb": 900,
            "max_size": 128000,
        },
        {
            "database_name": "Sales",
            "file_name": "Sales2",
            "type_desc": "ROWS",
            "size_mb": 100,
            "max_size": -1,
        },
        {
            "database_name": "Sales",
            "file_name": "Sales_log",
            "type_desc": "LOG",
            "size_mb": 50,
            "max_size": 268435456,
        },
    ]
    snap = parse_storage("sqlserver", rows)
    assert snap.db_sizes_mb == {"Sales": 1000.0}
    [limited] = snap.limited_files
    assert limited["file"] == "Sales" and limited["max_mb"] == 1000.0 and limited["used_pct"] == 90.0


# --- capacity rules ---------------------------------------------------------------


def test_a_nearly_full_fixed_size_file_is_a_risk_straight_away():
    snap = StorageSnapshot(
        db_sizes_mb={"Sales": 900.0},
        limited_files=[
            {
                "database": "Sales",
                "file": "Sales",
                "type": "ROWS",
                "size_mb": 900.0,
                "max_mb": 1000.0,
                "used_pct": 90.0,
            }
        ],
    )
    signal = capacity_signal(MSSQL, snap, trends={})
    assert signal.kind == SignalKind.CAPACITY_RISK
    assert signal.evidence["risks"][0]["risk"] == "file_limit"
    assert "900 of 1000 MB (90.0%)" in signal.summary


def test_a_file_projected_to_fill_within_two_weeks_is_a_risk():
    snap = StorageSnapshot(
        db_sizes_mb={"Sales": 500.0},
        limited_files=[
            {
                "database": "Sales",
                "file": "Sales",
                "type": "ROWS",
                "size_mb": 500.0,
                "max_mb": 1000.0,
                "used_pct": 50.0,
            }
        ],
    )
    assert capacity_signal(MSSQL, snap, trends={}) is None  # no history yet: no projection
    [risk] = capacity_signal(MSSQL, snap, trends={"Sales": _trend(50)}).evidence["risks"]
    assert risk["days_left"] == 10.0
    assert capacity_signal(MSSQL, snap, trends={"Sales": _trend(20)}) is None  # 25 days left


def test_rapid_growth_needs_both_a_fraction_and_an_absolute_size():
    snap = StorageSnapshot(db_sizes_mb={"app": 4000.0})
    [risk] = capacity_signal(PG, snap, trends={"app": _trend(1200)}).evidence["risks"]
    assert risk["risk"] == "rapid_growth"
    small = StorageSnapshot(db_sizes_mb={"tiny": 100.0})
    assert capacity_signal(PG, small, trends={"tiny": _trend(80)}) is None  # 80%/day but < 1 GB


def test_a_short_history_is_not_projected():
    snap = StorageSnapshot(db_sizes_mb={"app": 4000.0})
    assert capacity_signal(PG, snap, trends={"app": _trend(5000, count=3, span=1.0)}) is None


def test_a_configured_server_limit_is_used_where_the_engine_has_none():
    limited = MonitoredServer("pg", "postgresql", "production", 120, capacity_limit_gb=10)
    near = StorageSnapshot(db_sizes_mb={"a": 9000.0})
    [risk] = capacity_signal(limited, near, trends={}).evidence["risks"]
    assert risk["risk"] == "server_limit" and risk["used_pct"] == pytest.approx(87.9, abs=0.1)
    roomy = StorageSnapshot(db_sizes_mb={"a": 2000.0})
    assert capacity_signal(limited, roomy, trends={"a": _trend(100)}) is None  # ~84 days left


def test_urgent_risks_are_high_severity():
    snap = StorageSnapshot(
        limited_files=[
            {
                "database": "S",
                "file": "S",
                "type": "ROWS",
                "size_mb": 970.0,
                "max_mb": 1000.0,
                "used_pct": 97.0,
            }
        ],
    )
    assert capacity_signal(MSSQL, snap, trends={}).severity == "HIGH"


# --- recurring ------------------------------------------------------------------------


def _blocking(server) -> Signal:
    return Signal(
        kind=SignalKind.BLOCKING_CHAIN,
        server_id=server.server_id,
        severity="MEDIUM",
        title="Blocking chain",
        summary="s",
    )


@pytest.mark.asyncio
async def test_the_third_time_in_a_week_is_labelled_recurring():
    client, notifier = ActingClient([]), FakeNotifier()
    manager = IncidentManager(tool_client=client, notifier=notifier, channel_id="C")
    for _ in range(3):
        [incident] = await manager.process(DEV, Detection(signals=[_blocking(DEV)], evaluated=frozenset()))
        await client.update_incident(
            incident.incident_id, IncidentUpdateRequest(state=IncidentState.RECOVERED)
        )
    assert "Recurring" not in notifier.posts[0][1]
    assert "🔁 Recurring: the 3rd time in 7 days." in notifier.posts[-1][1]
    assert (incident.incident_id, "RECURRING") in client.events


@pytest.mark.asyncio
async def test_after_two_fixes_in_a_day_numi_escalates_instead_of_fixing_again():
    client = ActingClient([_executed(), _executed(), _executed()], blocking_rows=[])
    responder, incident, notifier = await _responder(client, DEV)
    fingerprint = incident.fingerprint

    # Two earlier incidents with the same fingerprint that Numi fixed today.
    for n in range(2):
        earlier = incident.model_copy(
            update={
                "incident_id": f"inc_old{n}",
                "state": IncidentState.RESOLVED,
                "action_request_ids": [f"inc_old{n}:kill-100"],
                "fingerprint": fingerprint,
            }
        )
        client.incidents[earlier.incident_id] = earlier

    await responder.submit(incident, DEV)

    assert client.writes == []
    assert client.incidents[incident.incident_id].state == IncidentState.ESCALATED
    assert "REPEATING_AFTER_FIX" in [e for iid, e in client.events if iid == incident.incident_id]
    assert "already fixed this 2 times in the last 24 hours" in notifier.posts[-1][1]


@pytest.mark.asyncio
async def test_after_one_earlier_fix_numi_still_acts():
    client = ActingClient([_executed()], blocking_rows=[])
    responder, incident, _ = await _responder(client, DEV, chain=_chain())
    client.incidents["inc_old"] = incident.model_copy(
        update={"incident_id": "inc_old", "state": IncidentState.RESOLVED, "action_request_ids": ["x"]}
    )
    await responder.submit(incident, DEV)
    assert len(client.writes) == 1
    assert client.incidents[incident.incident_id].state == IncidentState.RESOLVED


@pytest.mark.asyncio
async def test_an_escalation_for_repeating_is_never_reconsidered():
    """Found live: the repeat escalation had no action attempted, so every new
    sighting "reconsidered" it, hit the repeat rule again and re-escalated —
    two Slack posts per monitor cycle."""
    client = ActingClient([], blocking_rows=[])
    responder, incident, notifier = await _responder(client, DEV)
    for n in range(2):
        client.incidents[f"inc_old{n}"] = incident.model_copy(
            update={
                "incident_id": f"inc_old{n}",
                "state": IncidentState.RESOLVED,
                "action_request_ids": [f"inc_old{n}:kill-100"],
            }
        )
    await responder.submit(incident, DEV)
    escalated = client.incidents[incident.incident_id]
    assert escalated.state == IncidentState.ESCALATED and escalated.candidate_action
    posts = len(notifier.posts)

    assert await responder.reconsider(escalated, DEV) is False
    assert len(notifier.posts) == posts
