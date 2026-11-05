"""Read-only SQL validation (spec §21).

Backs the `database.execute_readonly_sql` tool, which is disabled by
default (spec §8) and, even when explicitly enabled, never executes text the
LLM produced without this module parsing a real AST and rejecting anything
that is not a single, side-effect-free `SELECT`. Regex alone is explicitly
disallowed by the spec — this uses `sqlglot`'s real parser.

What it lets through is an allowlist, not a list of known-bad things: a
function sqlglot doesn't know is refused unless named in
`_ALLOWED_UNKNOWN_FUNCTIONS`, and a system table unless named in
`_ALLOWED_SYSTEM_TABLES`. Add to them for a function or view that's wanted.
This is one layer: PostgreSQL also runs the statement in a READ ONLY
transaction, and the login should have read-only rights on its own.
"""

from __future__ import annotations

from dataclasses import dataclass

import sqlglot
from sqlglot import exp

from numi.common.models.failures import FailureCode, NumiError

# Functions/constructs that can exfiltrate data, touch the filesystem, or
# otherwise escape the "just reads rows" contract even inside a SELECT.
_DANGEROUS_FUNCTIONS = {
    "xp_cmdshell",
    "sp_configure",
    "opendatasource",
    "openrowset",
    "openquery",
    "pg_read_file",
    "pg_read_binary_file",
    "pg_ls_dir",
    "lo_import",
    "lo_export",
    "dblink",
    "load_file",
    "into_outfile",
    "sleep",
    "pg_sleep",
    "waitfor",
    "benchmark",
}

# Functions sqlglot has no type for, so it can't vouch for: anything else of
# that kind (pg_terminate_backend, set_config, nextval, query_to_xml...) is refused.
_ALLOWED_UNKNOWN_FUNCTIONS = {
    "age",
    "date_part",
    "db_id",
    "db_name",
    "object_id",
    "object_name",
    "pg_database_size",
    "pg_indexes_size",
    "pg_relation_size",
    "pg_size_pretty",
    "pg_table_size",
    "pg_total_relation_size",
    "schema_name",
}

# Anything that writes, or locks rows, wherever in the statement it hides
# (`WITH d AS (DELETE ...) SELECT`, `... FOR UPDATE`, a nested SELECT INTO).
_FORBIDDEN_NODES = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Merge,
    exp.Drop,
    exp.Create,
    exp.TruncateTable,
    exp.Command,
    exp.Into,
    exp.Lock,
)

_SYSTEM_SCHEMAS = {
    "information_schema",
    "mysql",
    "performance_schema",
    "pg_catalog",
    "pg_toast",
    "sys",
}

# Diagnostic views, without logins or password hashes (pg_shadow, pg_authid,
# sys.sql_logins, mysql.user...).
_ALLOWED_SYSTEM_TABLES = {
    # PostgreSQL
    "pg_class",
    "pg_database",
    "pg_indexes",
    "pg_locks",
    "pg_namespace",
    "pg_stat_activity",
    "pg_stat_all_indexes",
    "pg_stat_all_tables",
    "pg_stat_database",
    "pg_stat_user_indexes",
    "pg_stat_user_tables",
    "pg_statio_user_tables",
    "pg_tables",
    # SQL Server
    "columns",
    "databases",
    "dm_db_index_usage_stats",
    "dm_exec_requests",
    "dm_exec_sessions",
    "dm_os_wait_stats",
    "dm_tran_locks",
    "indexes",
    "objects",
    "partitions",
    "schemas",
    "tables",
    # information_schema (`columns` and `tables` above), performance_schema
    "global_status",
    "processlist",
    "schemata",
}

# Hints that only relax locking; the others (UPDLOCK, XLOCK...) take locks.
_ALLOWED_TABLE_HINTS = {"nolock", "readuncommitted"}

_MAX_STATEMENT_LENGTH = 4000


def _is_system_table(table: exp.Table, dialect: str) -> bool:
    name = table.name.lower()
    if {table.db.lower(), table.catalog.lower()} & _SYSTEM_SCHEMAS or name.startswith("pg_"):
        return True
    # Old SQL Server catalog views: master..syslogins, dbo.sysobjects.
    return dialect == "tsql" and name.startswith("sys")


@dataclass(frozen=True)
class ValidatedReadOnlySql:
    normalized_sql: str
    referenced_tables: list[str]


def validate_readonly_sql(
    sql: str, *, dialect: str, max_result_rows: int
) -> ValidatedReadOnlySql:
    """Raises NumiError(SECURITY_BLOCKED | INVALID_ARGUMENTS) or returns a
    validated, row-limited, single SELECT statement's AST-derived summary."""
    if len(sql) > _MAX_STATEMENT_LENGTH:
        raise NumiError(FailureCode.INVALID_ARGUMENTS, "SQL statement is too long.")

    try:
        statements = sqlglot.parse(sql, read=dialect)
    except Exception as exc:  # noqa: BLE001 — any parser error is a rejection, not a crash
        raise NumiError(FailureCode.INVALID_ARGUMENTS, f"Could not parse SQL: {exc}") from exc

    statements = [s for s in statements if s is not None]
    if len(statements) != 1:
        raise NumiError(
            FailureCode.SECURITY_BLOCKED,
            "Only a single SQL statement is permitted — reject multi-statement input.",
        )

    statement = statements[0]

    if not isinstance(statement, exp.Select):
        raise NumiError(
            FailureCode.SECURITY_BLOCKED,
            "Only SELECT statements are permitted through execute_readonly_sql.",
        )

    if statement.args.get("into") is not None:
        raise NumiError(FailureCode.SECURITY_BLOCKED, "SELECT ... INTO is not permitted.")

    for forbidden in statement.find_all(*_FORBIDDEN_NODES):
        raise NumiError(
            FailureCode.SECURITY_BLOCKED,
            f"Only reads are permitted; found {type(forbidden).__name__.upper()} in the statement.",
        )

    for hint in statement.find_all(exp.WithTableHint):
        if {e.sql().lower() for e in hint.expressions} - _ALLOWED_TABLE_HINTS:
            raise NumiError(FailureCode.SECURITY_BLOCKED, "Locking table hints are not permitted.")

    for func in statement.find_all(exp.Anonymous, exp.Func):
        name = (func.name or "").lower()
        unknown = isinstance(func, exp.Anonymous) and name not in _ALLOWED_UNKNOWN_FUNCTIONS
        if unknown or name in _DANGEROUS_FUNCTIONS:
            raise NumiError(
                FailureCode.SECURITY_BLOCKED, f"Use of function '{name}' is not permitted."
            )

    for table in statement.find_all(exp.Table):
        if _is_system_table(table, dialect) and table.name.lower() not in _ALLOWED_SYSTEM_TABLES:
            raise NumiError(
                FailureCode.SECURITY_BLOCKED, f"Reading '{table.name}' is not permitted."
            )

    for node in statement.walk():
        n = node[0] if isinstance(node, tuple) else node
        text = str(getattr(n, "this", "")).lower() if hasattr(n, "this") else ""
        if any(bad in text for bad in _DANGEROUS_FUNCTIONS):
            raise NumiError(FailureCode.SECURITY_BLOCKED, "Statement references a disallowed construct.")

    tables = sorted({t.name for t in statement.find_all(exp.Table)})

    # Enforce a row cap regardless of what the caller asked for.
    existing_limit = statement.args.get("limit")
    if existing_limit is None:
        statement = statement.limit(max_result_rows)
    else:
        try:
            requested = int(existing_limit.expression.this)
            if requested > max_result_rows:
                statement = statement.limit(max_result_rows)
        except (AttributeError, ValueError, TypeError):
            statement = statement.limit(max_result_rows)

    return ValidatedReadOnlySql(normalized_sql=statement.sql(dialect=dialect), referenced_tables=tables)
