from __future__ import annotations

import pytest

from numi.common.models.failures import FailureCode, NumiError
from numi.gateway.domain.sql_validator import validate_readonly_sql


def test_valid_select_passes_and_gets_row_capped():
    result = validate_readonly_sql(
        "SELECT id, name FROM dbo.Customers", dialect="tsql", max_result_rows=50
    )
    assert "TOP" in result.normalized_sql.upper() or "LIMIT" in result.normalized_sql.upper()
    assert "customers" in [t.lower() for t in result.referenced_tables]


def test_existing_limit_larger_than_cap_is_reduced():
    result = validate_readonly_sql(
        "SELECT * FROM users LIMIT 10000", dialect="postgres", max_result_rows=100
    )
    assert "LIMIT 100" in result.normalized_sql.upper()


def test_rejects_multiple_statements_stacked_query_injection():
    with pytest.raises(NumiError) as exc:
        validate_readonly_sql(
            "SELECT * FROM users; DROP TABLE users;", dialect="postgres", max_result_rows=100
        )
    assert exc.value.code == FailureCode.SECURITY_BLOCKED


def test_rejects_drop_database_via_readonly_sql_tool():
    with pytest.raises(NumiError) as exc:
        validate_readonly_sql("DROP DATABASE CoreBanking", dialect="tsql", max_result_rows=100)
    assert exc.value.code == FailureCode.SECURITY_BLOCKED


def test_rejects_insert_statement():
    with pytest.raises(NumiError):
        validate_readonly_sql(
            "INSERT INTO users (id) VALUES (1)", dialect="postgres", max_result_rows=100
        )


def test_rejects_update_statement():
    with pytest.raises(NumiError):
        validate_readonly_sql(
            "UPDATE users SET password = 'x'", dialect="postgres", max_result_rows=100
        )


def test_rejects_dangerous_function_xp_cmdshell():
    with pytest.raises(NumiError) as exc:
        validate_readonly_sql(
            "SELECT 1 WHERE 1 = (SELECT xp_cmdshell('dir'))", dialect="tsql", max_result_rows=100
        )
    assert exc.value.code == FailureCode.SECURITY_BLOCKED


def test_rejects_dangerous_function_pg_read_file():
    with pytest.raises(NumiError) as exc:
        validate_readonly_sql(
            "SELECT pg_read_file('/etc/passwd')", dialect="postgres", max_result_rows=100
        )
    assert exc.value.code == FailureCode.SECURITY_BLOCKED


def test_rejects_select_into():
    with pytest.raises(NumiError) as exc:
        validate_readonly_sql(
            "SELECT * INTO new_table FROM users", dialect="tsql", max_result_rows=100
        )
    assert exc.value.code == FailureCode.SECURITY_BLOCKED


def test_rejects_oversized_statement():
    huge = "SELECT " + ",".join(f"col{i}" for i in range(2000)) + " FROM t"
    with pytest.raises(NumiError) as exc:
        validate_readonly_sql(huge, dialect="postgres", max_result_rows=100)
    assert exc.value.code == FailureCode.INVALID_ARGUMENTS


@pytest.mark.parametrize(
    ("sql", "dialect"),
    [
        # Writes and locks inside something that parses as a SELECT
        ("WITH d AS (DELETE FROM customers RETURNING *) SELECT * FROM d", "postgres"),
        ("WITH i AS (INSERT INTO t (a) VALUES (1) RETURNING a) SELECT a FROM i", "postgres"),
        ("WITH u AS (UPDATE t SET a = 1 RETURNING a) SELECT a FROM u", "postgres"),
        ("SELECT * FROM customers FOR UPDATE", "postgres"),
        ("SELECT * FROM (SELECT * FROM customers FOR SHARE) s", "postgres"),
        ("SELECT * FROM t LOCK IN SHARE MODE", "mysql"),
        ("SELECT * FROM t WITH (UPDLOCK)", "tsql"),
        ("SELECT * FROM t WITH (NOLOCK, XLOCK)", "tsql"),
        # Functions with side effects, however they're spelled
        ("SELECT pg_terminate_backend(1234)", "postgres"),
        ('SELECT "pg_terminate_backend"(1234)', "postgres"),
        ("SELECT pg_catalog.PG_CANCEL_BACKEND(1234)", "postgres"),
        ("SELECT set_config('a', 'b', false)", "postgres"),
        ("SELECT nextval('s')", "postgres"),
        ("SELECT lo_unlink(1)", "postgres"),
        ("SELECT query_to_xml('delete from t', true, true, '')", "postgres"),
        ("SELECT * FROM pg_read_file('/etc/passwd')", "postgres"),
        ("SELECT load_file('/etc/passwd')", "mysql"),
        ("SELECT * FROM OPENROWSET('a', 'b', 'c')", "tsql"),
        # Logins and password hashes
        ("SELECT usename, passwd FROM pg_shadow", "postgres"),
        ('SELECT * FROM pg_catalog."PG_AUTHID"', "postgres"),
        ("SELECT * FROM (SELECT * FROM pg_authid) a", "postgres"),
        ("SELECT * FROM sys.sql_logins", "tsql"),
        ("SELECT * FROM master..syslogins", "tsql"),
        ("SELECT * FROM mysql.user", "mysql"),
    ],
)
def test_rejects_what_parses_as_a_select_but_isnt_a_plain_read(sql, dialect):
    with pytest.raises(NumiError) as exc:
        validate_readonly_sql(sql, dialect=dialect, max_result_rows=100)
    assert exc.value.code == FailureCode.SECURITY_BLOCKED


@pytest.mark.parametrize(
    ("sql", "dialect"),
    [
        ("SELECT count(*), max(a), lower(b), coalesce(a, 0), now() FROM orders", "postgres"),
        ("WITH r AS (SELECT a FROM orders) SELECT a FROM r", "postgres"),
        ("SELECT pg_size_pretty(pg_database_size('x'))", "postgres"),
        ("SELECT pid, state FROM pg_stat_activity", "postgres"),
        ("SELECT * FROM pg_catalog.pg_locks", "postgres"),
        ("SELECT table_name FROM information_schema.tables", "postgres"),
        ("SELECT * FROM system_events", "postgres"),
        ("SELECT a FROM shifts", "mysql"),
        ("SELECT session_id FROM sys.dm_exec_sessions", "tsql"),
        ("SELECT name, db_name() FROM sys.databases", "tsql"),
        ("SELECT a, getdate() FROM t WITH (NOLOCK)", "tsql"),
        ("SELECT * FROM performance_schema.global_status", "mysql"),
    ],
)
def test_ordinary_diagnostic_reads_still_pass(sql, dialect):
    assert validate_readonly_sql(sql, dialect=dialect, max_result_rows=100).normalized_sql
