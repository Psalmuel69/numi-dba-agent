"""Which databases a database-scoped playbook step runs on when the DBA named
none (see agent.playbooks.database_scope), so that on a server with several
databases the step isn't refused ("Which database on ...?") and skipped."""

from __future__ import annotations

from numi.agent.playbooks.database_scope import (
    MAX_DATABASES,
    database_activity,
    databases_for_step,
)

_TOP = "database.get_top_queries"
_LOG = "database.get_transaction_log"


def _db(name, size=0, state="online", extensions=()):
    return {
        "name": name,
        "state": state,
        "size_bytes": size,
        "extensions": [{"name": e, "installed_version": "1.10"} for e in extensions],
    }


def test_postgres_top_queries_is_read_once_from_the_database_with_pg_stat_statements():
    """Live shape: pg_stat_statements was installed only in the smallest
    database, so picking the biggest databases returned only "not
    installed" notes."""
    databases = [
        _db("app_big", 9_000),
        _db("app_mid", 400),
        _db("ops", 7, extensions=("pg_stat_statements",)),
        {"name": "app_other", "state": "online", "size_bytes": 50,
         "extensions": [{"name": "pg_stat_statements", "installed_version": None}]},
    ]

    names, server_wide = databases_for_step(_TOP, "postgresql", databases, {})

    assert names == ["ops"]
    assert server_wide is True


def test_postgres_top_queries_without_the_extension_anywhere_runs_once_on_the_busiest():
    databases = [_db("app_small", 10), _db("app_big", 9_000)]

    names, server_wide = databases_for_step(_TOP, "postgresql", databases, {})

    # The adapter answers with its own "pg_stat_statements is not installed" note.
    assert names == ["app_big"]
    assert server_wide is True


def test_mysql_top_queries_is_server_wide_so_runs_once():
    databases = [_db("shop", 100), _db("billing", 900), _db("crm", 50)]

    assert databases_for_step(_TOP, "mysql", databases, {}) == (["billing"], True)
    assert databases_for_step(_TOP, "mariadb", databases, {}) == (["billing"], True)


def test_sqlserver_top_queries_runs_per_user_database_busiest_first_and_capped():
    databases = [
        _db("master", 10**12),
        _db("model", 10**12),
        _db("msdb", 10**12),
        _db("archive", 10**10, state="offline"),
        _db("restoring_one", 10**10, state="restoring"),
        *(_db(f"app_{i}", i * 100) for i in range(1, 8)),
    ]

    names, server_wide = databases_for_step(_TOP, "sqlserver", databases, {})

    assert server_wide is False
    assert len(names) == MAX_DATABASES == 5
    assert names == ["app_7", "app_6", "app_5", "app_4", "app_3"]


def test_current_activity_outranks_size():
    databases = [_db("app_big", 10_000), _db("app_busy", 10), _db("app_mid", 500)]

    names, _ = databases_for_step(_TOP, "sqlserver", databases, {"app_busy": 3})

    assert names == ["app_busy", "app_big", "app_mid"]


def _qs(name, size, on):
    return {**_db(name, size), "options": {} if on is None else {"query_store": on}}


def test_sqlserver_top_queries_passes_over_databases_with_query_store_off():
    databases = [_qs("app_off", 900, False), _qs("app_on", 500, True), _qs("app_unknown", 100, None)]

    names, _ = databases_for_step(_TOP, "sqlserver", databases, {})

    assert names == ["app_on", "app_unknown"]  # unknown is still worth a try


def test_with_query_store_off_everywhere_the_busiest_still_runs_once():
    databases = [_qs("app_a", 900, False), _qs("app_b", 500, False)]

    assert databases_for_step(_TOP, "sqlserver", databases, {}) == (["app_a"], False)


def test_query_store_only_matters_for_top_queries():
    databases = [_qs("app_off", 900, False), _qs("app_on", 500, True)]

    assert databases_for_step(_LOG, "sqlserver", databases, {}) == (["app_off", "app_on"], False)


def test_sqlserver_transaction_log_is_per_database_and_postgres_wal_is_server_wide():
    databases = [_db("app_a", 2), _db("app_b", 1)]

    assert databases_for_step(_LOG, "sqlserver", databases, {}) == (["app_a", "app_b"], False)
    assert databases_for_step(_LOG, "postgresql", databases, {}) == (["app_a"], True)


def test_nothing_to_run_on_when_only_system_or_offline_databases_exist():
    databases = [_db("master"), _db("msdb"), _db("app_gone", state="offline")]

    assert databases_for_step(_TOP, "sqlserver", databases, {}) == ([], False)
    assert databases_for_step(_TOP, "mysql", [], {}) == ([], True)


def test_activity_counts_rows_per_database_from_earlier_results():
    transcript = [
        {"tool_id": "database.get_health", "result": {"rows": [{"active_connections": 3}]}},
        {
            "tool_id": "database.get_running_queries",
            "result": {
                "rows": [
                    {"database_name": "App_A"},
                    {"database_name": "app_a"},
                    {"database_name": "app_b"},
                    {"database_name": None},
                ]
            },
        },
        {"tool_id": "database.get_top_queries", "result": {"error": "refused"}},
        {"tool_id": "numi.read_only_guard", "result": {"message": "x"}},
    ]

    assert database_activity(transcript) == {"app_a": 2, "app_b": 1}
