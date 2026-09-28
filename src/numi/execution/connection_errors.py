"""DBA-facing reasons for a failure to open a database connection.

Shared by `ExecutionService.execute` and `discovery.engine.run_discovery` —
the two places a connection is opened. Only the *category* of failure ever
reaches a channel, never the raw driver text (which carries hosts, IPs and
login names); the raw exception is still logged server-side by each caller.
"""

from __future__ import annotations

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


def connection_failure_detail(exc: BaseException) -> str | None:
    """A DBA-facing reason for a failure to *open* a connection, or None if
    the exception doesn't look like one. Verified live: an unreachable
    server reached the DBA as "The database operation failed. See
    server-side logs for detail." — logs a Slack user can't see, for what
    was simply "connection refused"."""
    message = str(exc).lower()
    if any(marker in message for marker in _AUTH_FAILURE_MARKERS):
        return (
            "The database server rejected Numi's diagnostic login (authentication "
            "or an access rule such as an IP allow-list) — the server is reachable, "
            "but its credentials or allow-list need checking."
        )
    for marker, reason in _UNREACHABLE_MARKERS:
        if marker in message:
            return (
                f"Could not connect to the database server ({reason}) — it may be "
                "down, or not reachable from where Numi runs."
            )
    return None
