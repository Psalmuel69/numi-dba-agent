"""DBA-facing reasons for a failure to open a database connection.

Shared by `ExecutionService.execute` and `discovery.engine.run_discovery` —
the two places a connection is opened. Only the *category* of failure ever
reaches a channel, never the raw driver text (which carries hosts, IPs and
login names); the raw exception is still logged server-side by each caller.
"""

from __future__ import annotations

import re

# The server accepted the connection but wouldn't open this one database.
# Checked before the login markers: SQL Server's 4060 ("Cannot open database
# ... requested by the login. The login failed.") also says "login failed",
# but it isn't a credentials problem. Found live: an offline database was
# reported as "credentials or an IP allow-list need checking".
_DATABASE_UNAVAILABLE_MARKERS = (
    "cannot open database",  # SQL Server 4060
    "because it is offline",  # SQL Server 942
    "in the middle of a restore",  # SQL Server 927
    "can only have one user",  # SQL Server 924 (single-user mode)
    "is not currently accepting connections",  # Postgres (datallowconn = false)
    "unknown database",  # MySQL / MariaDB 1049
)
# Postgres' missing database — not `relation "x" does not exist`, which is an
# ordinary query error.
_PG_MISSING_DATABASE = re.compile(r'database "[^"]*" does not exist')

# Driver-message fragments (psycopg / asyncmy / pyodbc) that identify why a
# connection couldn't be opened.
_AUTH_FAILURE_MARKERS = (
    "password authentication failed",
    "authentication failed",
    "login failed",
    "access denied",
    "pg_hba",
)
_UNREACHABLE_MARKERS = (
    ("connection refused", "connection refused"),
    ("can't connect", "connection refused"),
    ("timeout expired", "connection timed out"),
    ("timed out", "connection timed out"),
    ("could not translate host", "host name could not be resolved"),
    ("name or service not known", "host name could not be resolved"),
    ("getaddrinfo", "host name could not be resolved"),
    ("no route to host", "network unreachable"),
    ("network is unreachable", "network unreachable"),
    ("tcp provider", "network error"),
    ("server closed the connection", "connection closed by the server"),
    ("connection failed", "connection failed"),
    ("could not connect", "connection failed"),
)


def is_database_refusal(exc: BaseException) -> bool:
    """The server accepted the connection but wouldn't open this database."""
    message = str(exc).lower()
    return "pg_hba" not in message and (
        any(marker in message for marker in _DATABASE_UNAVAILABLE_MARKERS)
        or bool(_PG_MISSING_DATABASE.search(message))
    )


def connection_failure_detail(exc: BaseException) -> str | None:
    """A DBA-facing reason for a failure to *open* a connection, or None if
    the exception doesn't look like one. Verified live: an unreachable
    server reached the DBA as "The database operation failed. See
    server-side logs for detail." — logs a Slack user can't see, for what
    was simply "connection refused"."""
    message = str(exc).lower()
    if "pg_hba" not in message and (
        any(marker in message for marker in _DATABASE_UNAVAILABLE_MARKERS)
        or _PG_MISSING_DATABASE.search(message)
    ):
        if "offline" in message:
            return (
                "The database is offline on the server, so Numi can't read it. Once it is "
                "back online, Numi can check it again."
            )
        return (
            "The server is reachable, but it wouldn't open this database for Numi: the "
            "database may be offline, restoring, in single-user mode or missing, or Numi's "
            "login isn't mapped to it. Check the database's state on the server."
        )
    if any(marker in message for marker in _AUTH_FAILURE_MARKERS):
        return (
            "The database server rejected Numi's diagnostic login (authentication "
            "or an access rule such as an IP allow-list) — the server is reachable, "
            "but its credentials or allow-list need checking."
        )
    for marker, reason in _UNREACHABLE_MARKERS:
        if marker in message:
            if reason == "connection timed out":
                # Found live: a runaway query saturated a small server, a
                # login timed out seconds after a health check had answered,
                # and "down or not reachable" sent the diagnosis to the network.
                return (
                    "Could not connect to the database server (connection timed out) — "
                    "it may be down, not reachable from where Numi runs, or too busy to "
                    "accept new connections (if it answered moments ago, it is likely "
                    "overloaded)."
                )
            return (
                f"Could not connect to the database server ({reason}) — it may be "
                "down, or not reachable from where Numi runs."
            )
    return None
