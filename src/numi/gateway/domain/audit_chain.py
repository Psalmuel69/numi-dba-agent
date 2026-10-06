"""Tamper evidence for the audit trail (the dashboard's Audit Explorer).

Every audit row is sealed into a hash chain: row N's hash covers all of its
columns, its sequence number and row N-1's hash, so editing or deleting a
sealed row (or cutting rows off the end) breaks the chain at that point.

Sealing happens here, a few seconds after a row is written, in short
transactions of its own, never in `AuditLog.record`: hashing inline would
have to lock the chain head until each request's transaction ended, and a
tool call can run for minutes, which would stall every other audit write.

What this proves, and what it doesn't: a sealed row that is later changed or
removed is detected. A row inserted straight into the database by someone
with write access to it would be sealed like any other.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import random
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from numi.gateway.infrastructure.db.models import AuditChainHeadRecord, AuditEventRecord

GENESIS = "0" * 64
SEAL_BATCH = 500
VERIFY_BATCH = 2000
_HEAD_ID = 1

# Every column a row's hash covers, in a fixed order.
_HASHED = (
    "audit_event_id",
    "correlation_ids",
    "actor_subject_id",
    "identity_provider",
    "channel",
    "agent_version",
    "tool_id",
    "tool_version",
    "target",
    "arguments_hash",
    "policy_decision",
    "risk",
    "approval_id",
    "execution_result",
    "error_code",
    "duration_ms",
    "event_type",
    "created_at",
)


def _timestamp(value: dt.datetime | None) -> str | None:
    if value is None:
        return None
    aware = value if value.tzinfo else value.replace(tzinfo=dt.UTC)
    return aware.astimezone(dt.UTC).isoformat(timespec="microseconds")


def row_hash(record: AuditEventRecord, *, seq: int, prev_hash: str) -> str:
    fields: dict[str, Any] = {name: getattr(record, name) for name in _HASHED}
    fields["created_at"] = _timestamp(record.created_at)
    canonical = json.dumps(
        {"seq": seq, "prev": prev_hash, "row": fields},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def _locked_head(session) -> AuditChainHeadRecord:
    stmt = select(AuditChainHeadRecord).where(AuditChainHeadRecord.id == _HEAD_ID).with_for_update()
    head = (await session.execute(stmt)).scalar_one_or_none()
    if head is None:
        try:
            async with session.begin_nested():
                session.add(AuditChainHeadRecord(id=_HEAD_ID, seq=0, head_hash=GENESIS))
        except IntegrityError:
            pass  # another Gateway created it first
        head = (await session.execute(stmt)).scalar_one()
    return head


async def seal_pending(session_factory, *, batch: int = SEAL_BATCH) -> int:
    """Seal every unsealed row, oldest first. Returns how many were sealed.

    Each batch is one short transaction, and a compare-and-set: a row is
    sealed only while it is still unsealed, and the head only moves from the
    position this sealer read. When another sealer got there first (where
    the database can't lock the head, e.g. SQLite), the batch is rolled back
    and retried from the new head after a short random pause. A head that
    conflicts on every attempt is damaged: after that many in a row, stop and
    let verification report it (ordinary contention succeeds in between)."""
    total = 0
    conflicts = 0
    while True:
        try:
            sealed = await _seal_batch(session_factory, batch)
        except (_Conflict, IntegrityError):
            conflicts += 1
            if conflicts > _MAX_CONFLICTS:
                raise
            await asyncio.sleep(random.uniform(0.01, 0.05))
            continue
        conflicts = 0
        if not sealed:
            return total
        total += sealed


_MAX_CONFLICTS = 5


class _Conflict(Exception):
    """Another sealer extended the chain first."""


async def _seal_batch(session_factory, batch: int) -> int:
    """One short transaction: read the head, seal up to `batch` rows."""
    async with session_factory() as session:
        head = await _locked_head(session)
        old_seq, old_hash = head.seq, head.head_hash
        rows = (
            (
                await session.execute(
                    select(AuditEventRecord)
                    .where(AuditEventRecord.seq.is_(None))
                    .order_by(AuditEventRecord.created_at, AuditEventRecord.audit_event_id)
                    .limit(batch)
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            await session.rollback()
            return 0
        seq, prev = old_seq, old_hash
        sealed: list[tuple[str, int, str, str]] = []
        for record in rows:
            seq += 1
            digest = row_hash(record, seq=seq, prev_hash=prev)
            sealed.append((record.audit_event_id, seq, prev, digest))
            prev = digest
        for audit_event_id, row_seq, row_prev, digest in sealed:
            result = await session.execute(
                update(AuditEventRecord)
                .where(AuditEventRecord.audit_event_id == audit_event_id, AuditEventRecord.seq.is_(None))
                .values(seq=row_seq, prev_hash=row_prev, row_hash=digest)
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                await session.rollback()
                raise _Conflict(audit_event_id)
        moved = await session.execute(
            update(AuditChainHeadRecord)
            .where(
                AuditChainHeadRecord.id == _HEAD_ID,
                AuditChainHeadRecord.seq == old_seq,
                AuditChainHeadRecord.head_hash == old_hash,
            )
            .values(seq=seq, head_hash=prev, updated_at=dt.datetime.now(dt.UTC))
            .execution_options(synchronize_session=False)
        )
        if moved.rowcount != 1:
            await session.rollback()
            raise _Conflict("head")
        await session.commit()
        return len(sealed)


async def verify_chain(session_factory, *, batch: int = VERIFY_BATCH) -> dict[str, Any]:
    """Walk the sealed rows in order, up to the head as read at the start,
    and report the first break: a changed row, a missing one, or rows cut off
    before that head. Rows a sealer adds while this runs are beyond that
    head and simply not checked this time (found live: counting them raised
    a false "removed from the end" alarm)."""
    async with session_factory() as session:
        head = (
            await session.execute(select(AuditChainHeadRecord).where(AuditChainHeadRecord.id == _HEAD_ID))
        ).scalar_one_or_none()
        unsealed = (
            await session.execute(select(func.count()).where(AuditEventRecord.seq.is_(None)))
        ).scalar_one()
        head_seq = head.seq if head else 0
        expected_seq, prev, checked = 1, GENESIS, 0
        problem: dict[str, Any] | None = None
        last_seq = 0
        while problem is None and expected_seq <= head_seq:
            rows = (
                (
                    await session.execute(
                        select(AuditEventRecord)
                        .where(AuditEventRecord.seq >= expected_seq, AuditEventRecord.seq <= head_seq)
                        .order_by(AuditEventRecord.seq)
                        .limit(batch)
                    )
                )
                .scalars()
                .all()
            )
            if not rows:
                break
            for record in rows:
                if record.seq != expected_seq:
                    problem = _problem(expected_seq, None, f"row {expected_seq} is missing (deleted)")
                    break
                if record.prev_hash != prev:
                    problem = _problem(record.seq, record, "its link to the previous row doesn't match")
                    break
                if row_hash(record, seq=record.seq, prev_hash=prev) != record.row_hash:
                    problem = _problem(record.seq, record, "its contents changed after it was sealed")
                    break
                prev, last_seq = record.row_hash, record.seq
                expected_seq += 1
                checked += 1
        if problem is None and head is not None and last_seq < head_seq:
            problem = _problem(
                last_seq + 1, None, f"rows {last_seq + 1}..{head_seq} were removed from the end"
            )
        elif problem is None and head is not None and head.head_hash != prev:
            problem = _problem(head_seq, None, "the last row doesn't match the recorded chain head")
        return {
            "intact": problem is None,
            "sealed": checked,
            "unsealed": unsealed,
            "head_seq": head_seq,
            "head_hash": head.head_hash if head else GENESIS,
            "first_problem": problem,
            "checked_at": dt.datetime.now(dt.UTC).isoformat(),
        }


def _problem(seq: int, record: AuditEventRecord | None, reason: str) -> dict[str, Any]:
    return {
        "seq": seq,
        "audit_event_id": record.audit_event_id if record else None,
        "reason": reason,
    }
