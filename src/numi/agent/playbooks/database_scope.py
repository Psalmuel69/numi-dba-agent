"""Where to run a database-scoped playbook step when the DBA named no
database and the server has several.

Otherwise such a step is refused ("Which database on <server>?") and the
playbook concludes without it.

Two cases, decided per engine from the server's discovered catalog:

- The engine's statistics for that tool cover the whole server, whichever
  database the call connects to (Postgres pg_stat_statements, MySQL's digest
  summary, the WAL / InnoDB redo log). One call answers for every database,
  and N calls would only repeat the same rows. pg_stat_statements can only
  be read from a database where the extension is installed, so that database
  is picked (it may be installed in only one).
- Otherwise (SQL Server's Query Store and log usage are per database) the
  step runs on the few busiest user databases: system databases are left
  out, and "busiest" means most rows in this investigation's own earlier
  results (sessions, running queries, waits), then largest. For top queries,
  a database the catalog shows with Query Store off is passed over.

A step whose database the DBA did name never comes here.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from numi.agent.autonomy.maintenance import SYSTEM_DATABASES

MAX_DATABASES = 5

# (tool, platform) pairs whose result covers every database on the server,
# whichever database the call is made from.
_SERVER_WIDE = frozenset(
    {
        ("database.get_top_queries", "postgresql"),
        ("database.get_top_queries", "mysql"),
        ("database.get_top_queries", "mariadb"),
        ("database.get_transaction_log", "postgresql"),
        ("database.get_transaction_log", "mysql"),
        ("database.get_transaction_log", "mariadb"),
    }
)

# ...and those readable only from a database with this extension installed.
_NEEDS_EXTENSION = {("database.get_top_queries", "postgresql"): "pg_stat_statements"}

# Per-database pairs that only have data where this catalog option is on.
# A database known to have it off is passed over; if all are, the busiest
# one still runs, so the DBA hears that it's off.
_NEEDS_OPTION = {("database.get_top_queries", "sqlserver"): "query_store"}

_USABLE_STATES = frozenset({"online", "unknown"})


def database_activity(transcript: Iterable[dict[str, Any]]) -> dict[str, int]:
    """Rows per database (lower-cased name) in this investigation's earlier
    results — every instance-wide read that knows the database of a row
    (sessions, running queries, waits, blocking) reports it as
    `database_name`."""
    counts: dict[str, int] = {}
    for entry in transcript:
        result = entry.get("result")
        rows = result.get("rows") if isinstance(result, dict) else None
        if not isinstance(rows, list):
            continue
        for row in rows:
            name = row.get("database_name") if isinstance(row, dict) else None
            if name:
                key = str(name).lower()
                counts[key] = counts.get(key, 0) + 1
    return counts


def _has_extension(database: dict[str, Any], extension: str) -> bool:
    return any(
        e.get("name") == extension and e.get("installed_version")
        for e in database.get("extensions") or []
    )


def databases_for_step(
    tool_id: str,
    platform: str,
    databases: list[dict[str, Any]],
    activity: dict[str, int],
) -> tuple[list[str], bool]:
    """The database names to run `tool_id` on, busiest first, and whether
    one call covers the whole server. `databases` is the catalog's own list
    (`ServerCatalog.databases` as JSON). An empty list means there is
    nothing sensible to run it on."""
    usable = [
        d
        for d in databases
        if d.get("name") and str(d.get("state") or "unknown").lower() in _USABLE_STATES
    ]
    usable.sort(
        key=lambda d: (-activity.get(str(d["name"]).lower(), 0), -(d.get("size_bytes") or 0))
    )
    user = [d for d in usable if str(d["name"]).lower() not in SYSTEM_DATABASES]
    key = (tool_id, platform.lower())
    if key in _SERVER_WIDE:
        extension = _NEEDS_EXTENSION.get(key)
        if extension:
            with_extension = [d for d in usable if _has_extension(d, extension)]
            if with_extension:
                return [str(with_extension[0]["name"])], True
        return ([str(user[0]["name"])] if user else []), True
    option = _NEEDS_OPTION.get(key)
    if option:
        enabled = [d for d in user if (d.get("options") or {}).get(option) is not False]
        user = enabled or user[:1]
    return [str(d["name"]) for d in user[:MAX_DATABASES]], False
