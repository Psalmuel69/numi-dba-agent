"""The monitor's deterministic detectors (agent.autonomy.detectors): what
fires, what stays quiet, and what counts as "evaluated" for recovery."""

from __future__ import annotations

import datetime as dt

from numi.agent.autonomy.detectors import (
    ServerHistory,
    SignalKind,
    Thresholds,
    detect,
)
from numi.agent.autonomy.probes import MonitoredServer, ProbeResult, Snapshot
from numi.common.blocking import analyze_blocking
from numi.common.models.incident import MetricBaseline

_NOW = dt.datetime(2026, 9, 28, 12, 0, tzinfo=dt.UTC)


def _server(environment: str = "development", platform: str = "postgresql") -> MonitoredServer:
    return MonitoredServer(
        server_id="postgres-dev-02", platform=platform, environment=environment, interval_seconds=120
    )


def _ok(tool_id: str, rows: list[dict]) -> ProbeResult:
    return ProbeResult(tool_id=tool_id, ok=True, rows=rows)


def _snapshot(
    *,
    health_rows: list[dict] | None = None,
    blocking_rows: list[dict] | None = None,
    health: ProbeResult | None = None,
    replication_rows: list[dict] | None = None,
    backup_rows: list[dict] | None = None,
    running_rows: list[dict] | None = None,
    server: MonitoredServer | None = None,
) -> Snapshot:
    return Snapshot(
        server=server or _server(),
        taken_at=_NOW,
        health=health or _ok("database.get_health", health_rows if health_rows is not None else []),
        blocking=_ok("database.get_blocking_sessions", blocking_rows) if blocking_rows is not None else None,
        running=_ok("database.get_running_queries", running_rows) if running_rows is not None else None,
        replication=_ok("r", replication_rows) if replication_rows is not None else None,
        backups=_ok("b", backup_rows) if backup_rows is not None else None,
    )


def _pg_pair(blocked: int, blocking: int, *, seconds: int, state: str = "idle in transaction") -> dict:
    return {
        "database_name": "TestDatabase",
        "blocked_session_id": blocked,
        "blocking_session_id": blocking,
        "blocked_seconds": seconds,
        "blocking_state": state,
        "blocking_state_seconds": 300,
        "blocking_xact_seconds": 320,
        "blocking_query": "update sample_table set name = ? where id = ?",
    }


# --- blocking ---------------------------------------------------------------


def test_a_long_blocking_chain_behind_an_idle_transaction_fires_with_the_head_blocker():
    rows = [_pg_pair(201, 100, seconds=120), _pg_pair(202, 100, seconds=90)]
    detection = detect(_snapshot(blocking_rows=rows), ServerHistory())

    [signal] = detection.signals
    assert signal.kind == SignalKind.BLOCKING_CHAIN
    assert signal.fingerprint == "postgres-dev-02:BLOCKING_CHAIN"
    chain = signal.evidence["chains"][0]
    assert chain["head_session_id"] == "100"
    assert chain["head_is_idle"] is True
    assert chain["blocked_session_ids"] == ["201", "202"]
    assert "idle in transaction" in signal.summary
    assert SignalKind.BLOCKING_CHAIN in detection.evaluated
    assert detection.metrics["blocked_sessions"] == 2


def test_blocking_shorter_than_the_threshold_is_evaluated_but_quiet():
    detection = detect(_snapshot(blocking_rows=[_pg_pair(201, 100, seconds=20)]), ServerHistory())
    assert detection.signals == []
    assert SignalKind.BLOCKING_CHAIN in detection.evaluated


def test_no_blocking_probe_means_blocking_was_not_evaluated():
    """A skipped or failed probe must never count as a quiet cycle —
    otherwise an incident could 'recover' just because Numi stopped looking."""
    detection = detect(_snapshot(health_rows=[{"active_connections": 3}]), ServerHistory())
    assert SignalKind.BLOCKING_CHAIN not in detection.evaluated


def test_chains_are_grouped_by_their_head_and_include_indirect_waiters():
    rows = [
        _pg_pair(200, 100, seconds=100),  # 100 blocks 200
        _pg_pair(300, 200, seconds=80, state="active"),  # 200 blocks 300
        _pg_pair(501, 500, seconds=70, state="active"),  # an unrelated chain
    ]
    chains = analyze_blocking(rows)
    heads = {c.head_session_id: c for c in chains}
    assert set(heads) == {"100", "500"}
    assert heads["100"].blocked_session_ids == ("200", "300")
    assert heads["100"].head_is_idle is True
    assert heads["500"].head_is_idle is False


def test_an_active_head_blocker_is_not_idle():
    [chain] = analyze_blocking([_pg_pair(201, 100, seconds=120, state="active")])
    assert chain.head_is_idle is False


def test_sql_server_sleeping_head_with_an_open_transaction_is_idle():
    row = {
        "blocked_session_id": 61,
        "blocking_session_id": 55,
        "wait_time": 95000,
        "blocking_status": "sleeping",
        "blocking_open_transactions": 1,
        "blocking_has_request": 0,
        "blocking_idle_seconds": 400,
    }
    [chain] = analyze_blocking([row])
    assert chain.head_is_idle is True
    assert chain.max_blocked_seconds == 95


def test_sql_server_sleeping_head_without_a_transaction_or_with_a_request_is_not_idle():
    base = {
        "blocked_session_id": 61,
        "blocking_session_id": 55,
        "wait_time": 95000,
        "blocking_status": "sleeping",
    }
    [no_txn] = analyze_blocking([{**base, "blocking_open_transactions": 0, "blocking_has_request": 0}])
    [running] = analyze_blocking([{**base, "blocking_open_transactions": 1, "blocking_has_request": 1}])
    assert no_txn.head_is_idle is False
    assert running.head_is_idle is False


def test_a_special_negative_sql_server_blocker_is_reported_but_never_idle():
    [chain] = analyze_blocking([{"blocked_session_id": 61, "blocking_session_id": -2, "wait_time": 120000}])
    assert chain.head_session_id == "-2"
    assert chain.head_is_idle is False


# --- connections ------------------------------------------------------------


def _pg_health(client: int, max_connections: int = 20, reserved: int = 3) -> list[dict]:
    return [
        {
            "active_connections": client + 6,
            "client_connections": client,
            "max_connections": str(max_connections),
            "reserved_connections": str(reserved),
        }
    ]


def test_saturation_needs_two_consecutive_samples_and_resets_when_it_drops():
    history = ServerHistory()
    first = detect(_snapshot(health_rows=_pg_health(17)), history)
    assert first.signals == []  # 16 of 17 usable = 94%, but only once
    second = detect(_snapshot(health_rows=_pg_health(17)), history)
    [signal] = second.signals
    assert signal.kind == SignalKind.CONNECTION_SATURATION
    assert signal.evidence["client_connections"] == 16  # the probe's own connection is excluded
    assert signal.evidence["usable_connections"] == 17  # reserved slots excluded

    third = detect(_snapshot(health_rows=_pg_health(5)), history)
    assert third.signals == []
    assert history.consecutive_saturated == 0
    assert SignalKind.CONNECTION_SATURATION in third.evaluated


def test_saturation_is_not_evaluated_without_a_connection_ceiling():
    detection = detect(_snapshot(health_rows=[{"active_sessions": 40}]), ServerHistory())
    assert SignalKind.CONNECTION_SATURATION not in detection.evaluated
    assert detection.metrics["connections"] == 40


def test_a_connection_spike_needs_enough_history_and_a_real_jump():
    baseline = MetricBaseline(server_id="s", metric="connections", count=100, mean=30, stddev=4)
    few = MetricBaseline(server_id="s", metric="connections", count=5, mean=30, stddev=4)
    snap = _snapshot(health_rows=[{"active_sessions": 80}])

    assert detect(snap, ServerHistory(), baselines={"connections": few}).signals == []
    [signal] = detect(snap, ServerHistory(), baselines={"connections": baseline}).signals
    assert signal.kind == SignalKind.CONNECTION_SPIKE
    normal = _snapshot(health_rows=[{"active_sessions": 38}])
    assert detect(normal, ServerHistory(), baselines={"connections": baseline}).signals == []


# --- reachability -----------------------------------------------------------


def _down(code: str = "DATABASE_UNAVAILABLE") -> ProbeResult:
    return ProbeResult(tool_id="database.get_health", ok=False, error_code=code, message="refused")


def test_unreachable_fires_on_the_second_consecutive_failure_only():
    history = ServerHistory()
    first = detect(_snapshot(health=_down()), history)
    assert first.signals == []
    assert first.evaluated == frozenset()  # nothing can be judged about a dead server
    [signal] = detect(_snapshot(health=_down()), history).signals
    assert signal.kind == SignalKind.SERVER_UNREACHABLE
    assert signal.severity == "HIGH"

    recovered = detect(_snapshot(health_rows=[{"active_sessions": 1}]), history)
    assert history.consecutive_unreachable == 0
    assert SignalKind.SERVER_UNREACHABLE in recovered.evaluated


def test_a_policy_refusal_is_not_an_unreachable_server():
    history = ServerHistory()
    for _ in range(3):
        detection = detect(_snapshot(health=_down("POLICY_DENIED")), history)
    assert SignalKind.SERVER_UNREACHABLE not in [s.kind for s in detection.signals]
    assert history.consecutive_unreachable == 0


def test_checks_that_keep_being_refused_raise_monitoring_blind():
    """Found live: a rate-limiter bug had every probe refused for ten minutes
    and nothing showed it — every detector was just 'not evaluated'."""
    history = ServerHistory()
    first = detect(_snapshot(health=_down("RATE_LIMITED")), history)
    second = detect(_snapshot(health=_down("RATE_LIMITED")), history)
    assert first.signals == second.signals == []
    assert first.evaluated == frozenset()  # nothing else can be judged
    [signal] = detect(_snapshot(health=_down("RATE_LIMITED")), history).signals
    assert signal.kind == SignalKind.MONITORING_BLIND
    assert "RATE_LIMITED" in signal.summary

    healthy = detect(_snapshot(health_rows=[{"active_sessions": 1}]), history)
    assert history.consecutive_refused == 0
    assert SignalKind.MONITORING_BLIND in healthy.evaluated


def test_an_unreachable_server_is_not_also_reported_as_blind():
    history = ServerHistory()
    for _ in range(4):
        detection = detect(_snapshot(health=_down("DATABASE_UNAVAILABLE")), history)
    assert [s.kind for s in detection.signals] == [SignalKind.SERVER_UNREACHABLE]


def test_an_unreachable_production_server_is_critical():
    history = ServerHistory(consecutive_unreachable=1)
    [signal] = detect(_snapshot(health=_down(), server=_server("production")), history).signals
    assert signal.severity == "CRITICAL"


# --- replication and backups ------------------------------------------------


def test_replication_lag_over_the_threshold_fires():
    rows = [{"application_name": "replica1", "state": "streaming", "replay_lag_bytes": 10**9}]
    [signal] = detect(_snapshot(health_rows=[{}], replication_rows=rows), ServerHistory()).signals
    assert signal.kind == SignalKind.REPLICATION_LAG


def test_a_standalone_server_has_no_replication_signal():
    detection = detect(_snapshot(health_rows=[{}], replication_rows=[]), ServerHistory())
    assert detection.signals == []
    assert SignalKind.REPLICATION_LAG in detection.evaluated


def test_sql_server_production_without_a_recent_full_backup_fires_but_development_does_not():
    old = (_NOW - dt.timedelta(hours=50)).isoformat()
    rows = [{"database_name": "CoreBanking", "backup_finish_date": old, "type": "D"}]
    prod = _server("production", "sqlserver")
    dev = _server("development", "sqlserver")
    [signal] = detect(_snapshot(health_rows=[{}], backup_rows=rows, server=prod), ServerHistory()).signals
    assert signal.kind == SignalKind.BACKUP_STALE
    assert detect(_snapshot(health_rows=[{}], backup_rows=rows, server=dev), ServerHistory()).signals == []

    fresh = [{"backup_finish_date": (_NOW - dt.timedelta(hours=2)).isoformat(), "type": "D"}]
    assert detect(_snapshot(health_rows=[{}], backup_rows=fresh, server=prod), ServerHistory()).signals == []


def test_postgres_wal_archiving_failures_fire_only_when_the_counter_climbs():
    history = ServerHistory()
    first = [
        {
            "failed_count": 3,
            "last_failed_time": "2026-09-28T11:00:00",
            "last_archived_time": "2026-09-28T10:00:00",
        }
    ]
    assert detect(_snapshot(health_rows=[{}], backup_rows=first), history).signals == []
    climbed = [{**first[0], "failed_count": 5, "last_failed_time": "2026-09-28T11:58:00"}]
    [signal] = detect(_snapshot(health_rows=[{}], backup_rows=climbed), history).signals
    assert signal.kind == SignalKind.BACKUP_STALE
    assert detect(_snapshot(health_rows=[{}], backup_rows=climbed), history).signals == []


def test_thresholds_are_configurable():
    rows = [_pg_pair(201, 100, seconds=30)]
    assert detect(_snapshot(blocking_rows=rows), ServerHistory()).signals == []
    detection = detect(
        _snapshot(blocking_rows=rows), ServerHistory(), thresholds=Thresholds(blocking_min_seconds=10)
    )
    assert [s.kind for s in detection.signals] == [SignalKind.BLOCKING_CHAIN]


def test_a_running_base_backup_is_not_a_broken_replica():
    """Found live: a pg_basebackup on postgres-dev-02 appeared in
    pg_stat_replication with state 'backup' and was reported as two broken
    replicas."""
    rows = [
        {
            "application_name": "pg_basebackup",
            "state": "backup",
            "sync_state": "async",
            "replay_lag_bytes": None,
        },
        {
            "application_name": "pg_basebackup",
            "state": "backup",
            "sync_state": "async",
            "replay_lag_bytes": None,
        },
    ]
    detection = detect(_snapshot(health_rows=[{}], replication_rows=rows), ServerHistory())
    assert detection.signals == []
    assert SignalKind.REPLICATION_LAG in detection.evaluated


def test_a_catching_up_replica_is_judged_by_its_lag_not_its_state():
    small = [{"application_name": "replica1", "state": "catchup", "replay_lag_bytes": 1024}]
    assert detect(_snapshot(health_rows=[{}], replication_rows=small), ServerHistory()).signals == []


def test_sql_server_availability_group_not_synchronizing_or_suspended_fires():
    server = _server("production", "sqlserver")
    for row in (
        {"availability_group": "AG1", "synchronization_state_desc": "NOT SYNCHRONIZING", "is_suspended": 0},
        {"availability_group": "AG1", "synchronization_state_desc": "SYNCHRONIZING", "is_suspended": 1},
    ):
        [signal] = detect(
            _snapshot(health_rows=[{}], replication_rows=[row], server=server), ServerHistory()
        ).signals
        assert signal.kind == SignalKind.REPLICATION_LAG
    healthy = {"availability_group": "AG1", "synchronization_state_desc": "SYNCHRONIZED", "is_suspended": 0}
    assert (
        detect(
            _snapshot(health_rows=[{}], replication_rows=[healthy], server=server), ServerHistory()
        ).signals
        == []
    )


def test_a_head_only_waiting_on_a_timer_is_recognised_on_both_engines():
    """pg_sleep / WAITFOR heads report as 'active' / 'suspended' but do no
    useful work; whether that counts as idle is the caller's policy."""
    from numi.common.blocking import head_is_idle

    pg = _pg_pair(201, 100, seconds=120, state="active")
    pg["blocking_wait_event"] = "PgSleep"
    mssql = {
        "blocked_session_id": 61,
        "blocking_session_id": 55,
        "wait_time": 95000,
        "blocking_status": "suspended",
        "blocking_wait_type": "WAITFOR",
        "blocking_has_request": 1,
        "blocking_open_transactions": 1,
    }
    for row, wait in ((pg, "PgSleep"), (mssql, "WAITFOR")):
        [chain] = analyze_blocking([row])
        assert chain.head_wait == wait
        assert chain.head_is_timer_wait is True
        assert chain.head_is_idle is False  # not by default
        assert head_is_idle(chain, timer_wait_is_idle=True) is True

    [signal] = detect(_snapshot(blocking_rows=[pg]), ServerHistory()).signals
    assert "only waiting on a timer (PgSleep)" in signal.summary
    assert signal.evidence["chains"][0]["head_is_timer_wait"] is True


def test_a_head_doing_real_work_is_never_a_timer_wait():
    row = _pg_pair(201, 100, seconds=120, state="active")
    row["blocking_wait_event"] = "DataFileRead"
    [chain] = analyze_blocking([row])
    assert chain.head_is_timer_wait is False


# --- performance (capability gap #3) ---------------------------------------


def _pg_query(pid: int, duration: str, **extra) -> dict:
    row = {
        "database_name": "TestDatabase",
        "session_id": pid,
        "duration": duration,
        "state": "active",
        "backend_type": "client backend",
        "query_text": "select count(*) from big_a cross join big_b",
    }
    row.update(extra)
    return row


def _mssql_query(session: int, elapsed_ms: int, **extra) -> dict:
    row = {
        "session_id": session,
        "database_name": "AdventureWorks2019",
        "status": "running",
        "command": "SELECT",
        "wait_type": None,
        "total_elapsed_time": elapsed_ms,
        "query_text": "SELECT * FROM Sales.SalesOrderDetail a CROSS JOIN Sales.SalesOrderDetail b",
    }
    row.update(extra)
    return row


def test_duration_parsing_covers_both_engines_formats():
    from numi.agent.autonomy.detectors import duration_seconds

    assert duration_seconds({"total_elapsed_time": 754000}) == 754.0
    assert duration_seconds({"duration": "PT12M3.5S"}) == 723.5
    assert duration_seconds({"duration": "P1DT2H"}) == 93600.0
    assert duration_seconds({"duration": "PT0S"}) == 0.0
    assert duration_seconds({"duration": "0:12:03"}) == 723.0
    assert duration_seconds({"duration": "2 days, 1:00:00"}) == 176400.0
    assert duration_seconds({"duration": 42}) == 42.0
    assert duration_seconds({"duration": None}) is None
    assert duration_seconds({"duration": "soon"}) is None


def test_a_postgres_query_running_past_the_threshold_fires_with_the_session_and_text():
    rows = [_pg_query(4242, "PT14M5S"), _pg_query(4243, "PT3S")]
    detection = detect(_snapshot(health_rows=[{}], running_rows=rows), ServerHistory())

    [signal] = detection.signals
    assert signal.kind == SignalKind.LONG_RUNNING_QUERY
    assert signal.severity == "MEDIUM"
    assert signal.evidence["count"] == 1
    [query] = signal.evidence["queries"]
    assert query["session_id"] == "4242"
    assert query["duration_seconds"] == 845
    assert "cross join" in query["query_text"]
    assert "session 4242 in TestDatabase, running for 14 min" in signal.summary
    assert SignalKind.LONG_RUNNING_QUERY in detection.evaluated
    assert detection.metrics["long_running_queries"] == 1


def test_a_query_running_over_an_hour_is_high_and_the_longest_comes_first():
    rows = [_pg_query(1, "PT20M"), _pg_query(2, "PT1H5M"), _pg_query(3, "PT11M")]
    [signal] = detect(_snapshot(health_rows=[{}], running_rows=rows), ServerHistory()).signals
    assert signal.severity == "HIGH"
    assert [q["session_id"] for q in signal.evidence["queries"]] == ["2", "1", "3"]
    assert "1h 05m" in signal.summary


def test_postgres_background_processes_sleeps_lock_waits_and_idle_transactions_are_not_long_queries():
    rows = [
        _pg_query(10, "PT3H", backend_type="walsender", query_text="START_REPLICATION"),
        _pg_query(11, "PT3H", backend_type="autovacuum worker"),
        _pg_query(12, "PT3H", state="idle in transaction"),
        _pg_query(13, "PT3H", wait_event_type="Timeout", wait_event="PgSleep"),
        _pg_query(14, "PT3H", wait_event_type="Lock", wait_event="transactionid"),
    ]
    detection = detect(_snapshot(health_rows=[{}], running_rows=rows), ServerHistory())
    assert detection.signals == []
    assert SignalKind.LONG_RUNNING_QUERY in detection.evaluated  # evaluated, and quiet


def test_a_long_query_that_is_part_of_a_blocking_chain_is_left_to_the_blocking_detector():
    blocking = [_pg_pair(201, 100, seconds=900)]
    rows = [_pg_query(100, "PT20M"), _pg_query(201, "PT15M")]
    detection = detect(_snapshot(blocking_rows=blocking, running_rows=rows), ServerHistory())
    assert [s.kind for s in detection.signals] == [SignalKind.BLOCKING_CHAIN]


def test_sql_server_long_requests_fire_but_lock_waits_and_deliberate_waits_do_not():
    server = _server(platform="sqlserver")
    rows = [
        _mssql_query(61, 1_500_000),
        _mssql_query(62, 9_000_000, wait_type="LCK_M_X"),
        _mssql_query(63, 9_000_000, wait_type="WAITFOR", query_text="WAITFOR DELAY '02:00'"),
        _mssql_query(64, 9_000_000, wait_type="BROKER_RECEIVE_WAITFOR"),
        _mssql_query(65, 9_000_000, wait_type="XE_LIVE_TARGET_TVF"),
        _mssql_query(66, 9_000_000, status="background"),
    ]
    [signal] = detect(_snapshot(health_rows=[{}], running_rows=rows, server=server), ServerHistory()).signals
    assert signal.kind == SignalKind.LONG_RUNNING_QUERY
    assert signal.evidence["count"] == 1
    assert signal.evidence["queries"][0]["session_id"] == "61"
    assert signal.evidence["queries"][0]["database"] == "AdventureWorks2019"
    assert signal.evidence["queries"][0]["duration_seconds"] == 1500


def test_a_postgres_query_reading_from_disk_is_still_a_long_query():
    rows = [_pg_query(15, "PT30M", wait_event_type="IO", wait_event="DataFileRead")]
    [signal] = detect(_snapshot(health_rows=[{}], running_rows=rows), ServerHistory()).signals
    assert signal.kind == SignalKind.LONG_RUNNING_QUERY


def test_the_long_query_threshold_is_configurable():
    rows = [_pg_query(16, "PT3M")]
    assert detect(_snapshot(health_rows=[{}], running_rows=rows), ServerHistory()).signals == []
    [signal] = detect(
        _snapshot(health_rows=[{}], running_rows=rows),
        ServerHistory(),
        thresholds=Thresholds(long_query_seconds=120),
    ).signals
    assert "longer than 2 min" in signal.summary


def test_no_running_queries_read_means_long_queries_were_not_evaluated():
    detection = detect(_snapshot(health_rows=[{}]), ServerHistory())
    assert SignalKind.LONG_RUNNING_QUERY not in detection.evaluated
    assert "long_running_queries" not in detection.metrics


def test_cpu_pressure_needs_consecutive_busy_probes_and_one_quiet_probe_resets_it():
    server = _server(platform="sqlserver")
    history = ServerHistory()
    busy = {"sql_cpu_percent": 88, "system_idle_percent": 4}  # host 96% busy
    for _ in range(2):
        detection = detect(_snapshot(health_rows=[busy], server=server), history)
        assert detection.signals == []
        assert SignalKind.CPU_PRESSURE in detection.evaluated
    [signal] = detect(_snapshot(health_rows=[busy], server=server), history).signals
    assert signal.kind == SignalKind.CPU_PRESSURE
    assert signal.severity == "MEDIUM"
    assert "96% busy (88% of it SQL Server), for 3 probes in a row" in signal.summary
    assert signal.evidence["host_cpu_percent"] == 96

    quiet = {"sql_cpu_percent": 20, "system_idle_percent": 70}
    detection = detect(_snapshot(health_rows=[quiet], server=server), history)
    assert detection.signals == []
    assert history.consecutive_cpu_busy == 0
    assert detection.metrics["host_cpu_percent"] == 30


def test_cpu_at_saturation_is_high():
    server = _server(platform="sqlserver")
    history = ServerHistory()
    pegged = {"sql_cpu_percent": 97, "system_idle_percent": 0}
    signals = []
    for _ in range(3):
        signals = detect(_snapshot(health_rows=[pegged], server=server), history).signals
    [signal] = signals
    assert signal.severity == "HIGH"


def test_memory_grants_pending_on_two_probes_fire_memory_pressure():
    server = _server(platform="sqlserver")
    history = ServerHistory()
    row = {"memory_grants_pending": 3, "page_life_expectancy": 41}
    assert detect(_snapshot(health_rows=[row], server=server), history).signals == []
    [signal] = detect(_snapshot(health_rows=[row], server=server), history).signals
    assert signal.kind == SignalKind.MEMORY_PRESSURE
    assert "3 query(ies) are waiting for a memory grant" in signal.summary
    assert "page life expectancy is 41s" in signal.summary
    assert signal.evidence["memory_grants_pending"] == 3


def test_engines_without_cpu_or_memory_figures_are_not_evaluated_for_them():
    detection = detect(_snapshot(health_rows=[{"active_connections": 5}]), ServerHistory())
    assert SignalKind.CPU_PRESSURE not in detection.evaluated
    assert SignalKind.MEMORY_PRESSURE not in detection.evaluated
    assert "host_cpu_percent" not in detection.metrics


def _mysql_query(session: int, seconds: int, **extra) -> dict:
    row = {
        "session_id": session,
        "database_name": "sample_app",
        "user_name": "app",
        "command": "Query",
        "duration_seconds": seconds,
        "state": "executing",
        "query_text": "SELECT COUNT(*) FROM orders o JOIN order_items i ON i.order_id = o.id",
    }
    row.update(extra)
    return row


def test_a_mysql_query_running_past_the_threshold_fires():
    server = _server(platform="mysql")
    rows = [_mysql_query(201, 900), _mysql_query(202, 4)]
    [signal] = detect(_snapshot(health_rows=[{}], running_rows=rows, server=server), ServerHistory()).signals
    assert signal.kind == SignalKind.LONG_RUNNING_QUERY
    [query] = signal.evidence["queries"]
    assert query["session_id"] == "201" and query["duration_seconds"] == 900
    assert query["database"] == "sample_app"


def test_mysql_sleep_and_lock_waits_are_not_long_queries():
    server = _server(platform="mysql")
    rows = [
        _mysql_query(301, 5000, state="User sleep", query_text="SELECT SLEEP(5000)"),
        _mysql_query(302, 5000, state="Waiting for table metadata lock"),
        _mysql_query(303, 5000, state="Waiting for table level lock"),
    ]
    detection = detect(_snapshot(health_rows=[{}], running_rows=rows, server=server), ServerHistory())
    assert detection.signals == []
    assert SignalKind.LONG_RUNNING_QUERY in detection.evaluated


def _mysql_pair(
    blocked: int, blocking: int, *, seconds: int, state: str = "idle in transaction", wait=None
) -> dict:
    """A row as MySQL's get_blocking_sessions returns it (verified live on 8.4)."""
    return {
        "blocked_session_id": blocked,
        "blocked_query": "UPDATE orders SET note = ? WHERE id = ?",
        "blocked_seconds": seconds,
        "blocking_session_id": blocking,
        "blocking_query": "UPDATE orders SET note = ? WHERE id = ?",
        "blocking_state": state,
        "blocking_state_seconds": seconds + 2,
        "blocking_xact_seconds": seconds + 2,
        "blocking_wait_event": wait,
        "database_name": "sample_app",
        "object_name": "orders",
    }


def test_a_mysql_chain_behind_an_idle_transaction_has_an_idle_head():
    server = _server(platform="mysql")
    # InnoDB also lists the first waiter as blocking the second (queued lock requests).
    rows = [_mysql_pair(245, 244, seconds=73), _mysql_pair(246, 245, seconds=72, state="updating"),
            _mysql_pair(246, 244, seconds=72)]
    [chain] = analyze_blocking(rows)
    assert chain.head_session_id == "244"
    assert chain.blocked_session_ids == ("245", "246")
    assert chain.head_is_idle is True
    assert chain.database_name == "sample_app"
    [signal] = detect(_snapshot(blocking_rows=rows, server=server), ServerHistory()).signals
    assert signal.kind == SignalKind.BLOCKING_CHAIN
    assert "head blocker is session 244 (idle in transaction" in signal.summary


def test_a_mysql_head_in_select_sleep_is_a_timer_wait_not_idle():
    from numi.common.blocking import head_is_idle

    [chain] = analyze_blocking([_mysql_pair(245, 244, seconds=90, state="User sleep", wait="User sleep")])
    assert chain.head_is_timer_wait is True
    assert chain.head_is_idle is False
    assert head_is_idle(chain, timer_wait_is_idle=True) is True


def test_the_health_check_response_time_is_recorded_when_the_server_answered():
    from dataclasses import replace

    answered = replace(_snapshot(health_rows=[{"active_connections": 3}]), health_ms=42.5)
    assert detect(answered, ServerHistory()).metrics["health_check_ms"] == 42.5
    unanswered = detect(_snapshot(health_rows=[{"active_connections": 3}]), ServerHistory())
    assert "health_check_ms" not in unanswered.metrics
