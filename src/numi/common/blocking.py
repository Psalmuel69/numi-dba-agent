"""Blocking-chain analysis, shared by the Agent's monitor (which detects and
reports a chain) and the Gateway's autonomy gate (which re-reads blocking
itself before it lets Numi end a session unattended). One implementation,
so the two can never disagree about who the head blocker is or whether it
is idle.

Input rows are what `database.get_blocking_sessions` returns on any
engine: one row per (blocked, blocking) pair, plus the blocking session's
state. Postgres reports `blocking_state` ('idle in transaction', 'active',
...); SQL Server reports `blocking_status` ('sleeping', 'running', ...)
with `blocking_open_transactions` and `blocking_has_request`; MySQL reports
`blocking_state` too, 'idle in transaction' for a Sleep connection that
still holds an InnoDB transaction.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# A head blocker in one of these states holds its locks while doing no
# work: the forgotten or abandoned transaction.
DEFAULT_IDLE_HEAD_STATES = frozenset(
    {"sleeping", "idle in transaction", "idle in transaction (aborted)"}
)

# The head's current statement is nothing but a timer: Postgres `pg_sleep`
# (wait event PgSleep), SQL Server `WAITFOR DELAY` (wait type WAITFOR),
# MySQL `SELECT SLEEP()` (processlist state 'User sleep').
# Reported as 'active'/'suspended', but it holds its locks while doing
# nothing useful. Whether that counts as idle is a policy choice per
# environment (see `head_is_idle`'s `timer_wait_is_idle`).
TIMER_WAITS = frozenset({"pgsleep", "waitfor", "user sleep"})


@dataclass(frozen=True)
class BlockingChain:
    """One head blocker and everything waiting behind it."""

    head_session_id: str
    blocked_session_ids: tuple[str, ...]
    max_blocked_seconds: int
    head_state: str
    head_idle_seconds: int | None
    head_transaction_seconds: int | None
    head_open_transactions: int | None
    head_has_request: bool | None
    head_query: str
    database_name: str
    # The head's own current wait: Postgres wait_event, SQL Server wait_type.
    head_wait: str = ""

    @property
    def head_is_idle(self) -> bool:
        return head_is_idle(self)

    @property
    def head_is_timer_wait(self) -> bool:
        return self.head_wait.strip().lower() in TIMER_WAITS

    @property
    def head_is_real_session(self) -> bool:
        """SQL Server reports special negative blocker ids (-2 orphaned DTC,
        -3 deferred recovery, -4/-5 latch owners). They head a chain, but
        there is no session to end."""
        number = int_or_none(self.head_session_id)
        return number is not None and number > 0


def head_is_idle(
    chain: BlockingChain,
    idle_states: frozenset[str] = DEFAULT_IDLE_HEAD_STATES,
    *,
    timer_wait_is_idle: bool = False,
) -> bool:
    """The head is holding locks while doing no work — the one kind of
    blocker that is safe to end without cutting off real work in progress.
    Postgres: 'idle in transaction' (its statement finished, the
    transaction was never committed or rolled back). SQL Server: a
    'sleeping' session with an open transaction and no running request.
    With `timer_wait_is_idle`, also a head whose current statement is only
    a timer wait (`pg_sleep`, `WAITFOR`, `SLEEP()`)."""
    if timer_wait_is_idle and chain.head_is_timer_wait:
        return True
    state = chain.head_state.strip().lower()
    if state not in idle_states:
        return False
    if state == "sleeping":
        return chain.head_has_request is not True and (chain.head_open_transactions or 0) > 0
    return True


def analyze_blocking(rows: list[dict[str, Any]]) -> list[BlockingChain]:
    """Group (blocked, blocking) pairs into chains by head blocker — a
    blocking session that is not itself waiting on anyone. Largest chain
    first."""
    edges: dict[str, set[str]] = {}
    blocked_ids: set[str] = set()
    blocked_seconds: dict[str, int] = {}
    head_rows: dict[str, dict[str, Any]] = {}
    for row in rows:
        blocked = _sid(row.get("blocked_session_id"))
        blocking = _sid(row.get("blocking_session_id"))
        if not blocked or not blocking or blocked == blocking:
            continue
        edges.setdefault(blocking, set()).add(blocked)
        blocked_ids.add(blocked)
        blocked_seconds[blocked] = max(blocked_seconds.get(blocked, 0), _blocked_seconds(row))
        head_rows.setdefault(blocking, row)

    chains: list[BlockingChain] = []
    for head in sorted(set(edges) - blocked_ids, key=_sort_key):
        tree = _descendants(head, edges)
        row = head_rows[head]
        chains.append(
            BlockingChain(
                head_session_id=head,
                blocked_session_ids=tuple(sorted(tree, key=_sort_key)),
                max_blocked_seconds=max((blocked_seconds.get(s, 0) for s in tree), default=0),
                head_state=str(row.get("blocking_state") or row.get("blocking_status") or ""),
                head_idle_seconds=int_or_none(
                    row.get("blocking_state_seconds", row.get("blocking_idle_seconds"))
                ),
                head_transaction_seconds=int_or_none(row.get("blocking_xact_seconds")),
                head_open_transactions=int_or_none(row.get("blocking_open_transactions")),
                head_has_request=bool_or_none(row.get("blocking_has_request")),
                head_query=str(row.get("blocking_query") or "")[:300],
                database_name=str(row.get("database_name") or ""),
                head_wait=str(row.get("blocking_wait_event") or row.get("blocking_wait_type") or ""),
            )
        )
    chains.sort(key=lambda c: (-len(c.blocked_session_ids), -c.max_blocked_seconds))
    return chains


def chain_headed_by(chains: list[BlockingChain], session_id: str) -> BlockingChain | None:
    wanted = str(session_id).strip()
    return next((c for c in chains if c.head_session_id == wanted), None)


def _descendants(head: str, edges: dict[str, set[str]]) -> set[str]:
    seen: set[str] = set()
    stack = list(edges.get(head, ()))
    while stack:
        node = stack.pop()
        if node in seen or node == head:
            continue
        seen.add(node)
        stack.extend(edges.get(node, ()))
    return seen


def _blocked_seconds(row: dict[str, Any]) -> int:
    seconds = int_or_none(row.get("blocked_seconds"))
    if seconds is not None:
        return seconds
    for key in ("wait_time", "wait_time_ms"):
        ms = int_or_none(row.get(key))
        if ms is not None:
            return ms // 1000
    return 0


# Rows arrive as JSON, so numbers may be strings.


def int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def bool_or_none(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in ("1", "true", "t", "yes"):
        return True
    if text in ("0", "false", "f", "no"):
        return False
    return None


def _sid(value: Any) -> str:
    """A session id, or "" for none."""
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text in ("", "0") else text


def _sort_key(session_id: str) -> tuple[int, str]:
    number = int_or_none(session_id)
    return (0, f"{number:012d}") if number is not None and number >= 0 else (1, session_id)
