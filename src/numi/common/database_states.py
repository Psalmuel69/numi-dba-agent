"""What a database's state means for Numi, in a DBA's words.

A database a DBA has taken offline on purpose (OFFLINE, being restored, an
offline secondary, single-user or restricted access) is reported as exactly
that, under `DATABASE_OFFLINE`, and is not a failure. A state that means
something is wrong (RECOVERY_PENDING, SUSPECT, EMERGENCY, still recovering)
stays a failure (`DATABASE_UNAVAILABLE`), because a DBA has to look at it.

Found live: an intentionally offline database was reported as "may be
offline, restoring, in single-user mode or missing, or Numi's login isn't
mapped to it" at every maintenance review, although the Gateway's own
catalog already said it was offline.

Shared by the Gateway (catalog states, before any connection is tried) and
the Execution Service (the live state, looked up when a connection to one
database is refused). States are SQL Server's `sys.databases` values.
"""

from __future__ import annotations

import datetime as dt

DATABASE_OFFLINE = "DATABASE_OFFLINE"
DATABASE_UNAVAILABLE = "DATABASE_UNAVAILABLE"

# Set on purpose by a DBA (or a restore / HA process they started).
DELIBERATE_STATES = frozenset({"OFFLINE", "RESTORING", "OFFLINE_SECONDARY", "COPYING"})

_STATE_WORDS = {
    "OFFLINE": "offline",
    "RESTORING": "being restored (RESTORING)",
    "OFFLINE_SECONDARY": "an offline secondary replica",
    "COPYING": "still being copied",
    "RECOVERING": "still recovering (starting up)",
    "RECOVERY_PENDING": "in RECOVERY_PENDING: SQL Server could not start recovering it",
    "SUSPECT": "marked SUSPECT: its recovery failed, so it may be damaged",
    "EMERGENCY": "in EMERGENCY mode",
}


def state_words(state: str) -> str:
    key = (state or "").upper()
    return _STATE_WORDS.get(key, key.lower().replace("_", " ") or "unavailable")


def is_deliberate(state: str) -> bool:
    return (state or "").upper() in DELIBERATE_STATES


def catalog_state_detail(
    database: str, server_id: str, state: str, seen_at: dt.datetime | None
) -> str:
    """The Gateway's answer when its catalog shows a database in a
    deliberate state: no connection is tried."""
    when = ""
    if seen_at is not None:
        aware = seen_at if seen_at.tzinfo else seen_at.replace(tzinfo=dt.UTC)
        when = f" (as of {aware.astimezone(dt.UTC):%H:%M} UTC)"
    return (
        f"{database} is {state_words(state)} on {server_id}{when}, so Numi didn't try to "
        "connect to it. If it has just been brought back online, ask again in a minute."
    )


def live_state_detail(
    database: str, server_id: str, state: str | None, user_access: str | None
) -> tuple[str, str]:
    """(failure code, DBA-facing reason) for a database the server refused
    to open, from its live state. `state` is None when the server has no
    such database."""
    if state is None:
        return DATABASE_UNAVAILABLE, (
            f"{database} doesn't exist on {server_id} (it may have been renamed or dropped)."
        )
    state = state.upper()
    access = (user_access or "").upper()
    if state in DELIBERATE_STATES:
        return DATABASE_OFFLINE, (
            f"{database} is {state_words(state)} on {server_id}, so Numi can't read it. "
            "Once it is back online, Numi can check it again."
        )
    if state != "ONLINE":
        return DATABASE_UNAVAILABLE, (
            f"{database} is {state_words(state)} on {server_id}. A DBA needs to look at it."
        )
    if access == "SINGLE_USER":
        return DATABASE_OFFLINE, (
            f"{database} is in single-user mode on {server_id} and another session holds its "
            "only connection, so Numi can't open it."
        )
    if access == "RESTRICTED_USER":
        return DATABASE_OFFLINE, (
            f"{database} is restricted to administrators (RESTRICTED_USER) on {server_id}, so "
            "Numi's login can't open it."
        )
    return DATABASE_UNAVAILABLE, (
        f"{database} is online on {server_id}, but Numi's login can't open it: the login "
        "isn't mapped to a user in that database (or lacks CONNECT)."
    )


def driver_refusal_detail(message: str, database: str, server_id: str) -> tuple[str, str] | None:
    """Postgres and MySQL already say why in their own error; no lookup
    needed. None when the message isn't one of these."""
    text = message.lower()
    if "is not currently accepting connections" in text:  # Postgres ALLOW_CONNECTIONS false
        return DATABASE_OFFLINE, (
            f"{database} isn't accepting connections on {server_id} (connections to it are "
            "switched off), so Numi can't read it."
        )
    if ('database "' in text and "does not exist" in text) or "unknown database" in text:
        return live_state_detail(database, server_id, None, None)
    return None
