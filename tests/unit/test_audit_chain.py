"""Tamper evidence for the audit trail: rows written by the unchanged audit
writer are sealed into a hash chain afterwards, and any later edit,
deletion or truncation of a sealed row is reported at the exact place."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import delete, select, update

from numi.gateway.domain.audit import AuditLog
from numi.gateway.domain.audit_chain import GENESIS, seal_pending, verify_chain
from numi.gateway.infrastructure.db.models import AuditChainHeadRecord, AuditEventRecord
from numi.gateway.infrastructure.db.session import Database


async def _db(tmp_path, rows: int = 5) -> Database:
    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'audit.db').as_posix()}")
    await db.create_all()
    await _write(db, rows)
    return db


async def _write(db: Database, rows: int, start: int = 0) -> None:
    async with db.session() as session:
        for i in range(start, start + rows):
            await AuditLog(session).record(
                event_type="TOOL_CALL_EXECUTED",
                correlation_ids={"request_id": f"req_{i}"},
                actor_subject_id="dev-sub-l2-002",
                channel="dev",
                tool_id="database.kill_session" if i % 2 else "database.get_health",
                target={"environment": "development", "instance": "mysql-dev-01", "session_id": str(100 + i)},
                arguments={"session_id": str(100 + i)},
                execution_result="SUCCESS",
                duration_ms=10 + i,
            )
        await session.commit()


async def _rows(db: Database) -> list[AuditEventRecord]:
    async with db.session() as session:
        return list(
            (await session.execute(select(AuditEventRecord).order_by(AuditEventRecord.seq))).scalars()
        )


@pytest.mark.asyncio
async def test_the_write_path_is_unchanged_and_sealing_chains_every_row(tmp_path):
    db = await _db(tmp_path)
    assert all(r.seq is None and r.row_hash is None for r in await _rows(db))  # written as before

    assert await seal_pending(db.session_factory) == 5
    rows = await _rows(db)
    assert [r.seq for r in rows] == [1, 2, 3, 4, 5]
    assert rows[0].prev_hash == GENESIS
    assert all(rows[i].prev_hash == rows[i - 1].row_hash for i in range(1, 5))
    result = await verify_chain(db.session_factory)
    assert result["intact"] is True and result["sealed"] == 5 and result["unsealed"] == 0
    assert result["head_seq"] == 5 and result["head_hash"] == rows[-1].row_hash
    assert await seal_pending(db.session_factory) == 0  # idempotent


@pytest.mark.asyncio
async def test_new_rows_extend_the_chain(tmp_path):
    db = await _db(tmp_path, rows=3)
    await seal_pending(db.session_factory)
    await _write(db, 2, start=3)
    before = await verify_chain(db.session_factory)
    assert before["intact"] is True and before["unsealed"] == 2
    assert await seal_pending(db.session_factory) == 2
    after = await verify_chain(db.session_factory)
    assert after["intact"] is True and after["sealed"] == 5 and after["head_seq"] == 5


@pytest.mark.asyncio
async def test_an_edited_row_is_reported_at_that_row(tmp_path):
    db = await _db(tmp_path)
    await seal_pending(db.session_factory)
    async with db.session() as session:
        await session.execute(
            update(AuditEventRecord).where(AuditEventRecord.seq == 3).values(execution_result="FAILED")
        )
        await session.commit()
    result = await verify_chain(db.session_factory)
    assert result["intact"] is False
    assert result["first_problem"]["seq"] == 3
    assert "contents changed" in result["first_problem"]["reason"]


@pytest.mark.asyncio
async def test_a_deleted_row_is_reported_as_missing(tmp_path):
    db = await _db(tmp_path)
    await seal_pending(db.session_factory)
    async with db.session() as session:
        await session.execute(delete(AuditEventRecord).where(AuditEventRecord.seq == 2))
        await session.commit()
    result = await verify_chain(db.session_factory)
    assert result["intact"] is False
    assert result["first_problem"] == {
        "seq": 2,
        "audit_event_id": None,
        "reason": "row 2 is missing (deleted)",
    }


@pytest.mark.asyncio
async def test_rows_cut_off_the_end_are_reported(tmp_path):
    db = await _db(tmp_path)
    await seal_pending(db.session_factory)
    async with db.session() as session:
        await session.execute(delete(AuditEventRecord).where(AuditEventRecord.seq >= 4))
        await session.commit()
    result = await verify_chain(db.session_factory)
    assert result["intact"] is False
    assert result["first_problem"]["reason"] == "rows 4..5 were removed from the end"


@pytest.mark.asyncio
async def test_a_rewritten_hash_is_still_caught_by_the_next_link(tmp_path):
    """Changing a row and recomputing only its own hash breaks the next
    row's link."""
    db = await _db(tmp_path)
    await seal_pending(db.session_factory)
    async with db.session() as session:
        await session.execute(
            update(AuditEventRecord).where(AuditEventRecord.seq == 2).values(row_hash="f" * 64)
        )
        await session.commit()
    result = await verify_chain(db.session_factory)
    assert result["intact"] is False and result["first_problem"]["seq"] == 2


@pytest.mark.asyncio
async def test_concurrent_sealers_never_fork_the_chain(tmp_path):
    db = await _db(tmp_path, rows=40)
    counts = await asyncio.gather(*(seal_pending(db.session_factory, batch=7) for _ in range(3)))
    assert sum(counts) == 40
    result = await verify_chain(db.session_factory)
    assert result["intact"] is True and result["sealed"] == 40
    async with db.session() as session:
        heads = list((await session.execute(select(AuditChainHeadRecord))).scalars())
    assert len(heads) == 1 and heads[0].seq == 40


@pytest.mark.asyncio
async def test_an_empty_trail_is_intact(tmp_path):
    db = await _db(tmp_path, rows=0)
    assert await seal_pending(db.session_factory) == 0
    result = await verify_chain(db.session_factory)
    assert result["intact"] is True and result["sealed"] == 0 and result["head_hash"] == GENESIS


def test_the_gateway_seals_rows_in_the_background_and_shuts_down_cleanly(tmp_path):
    """Found in testing: the sealer was cancelled but not awaited before the
    database closed, and shutdown hung on it."""
    import time

    from fastapi.testclient import TestClient

    from numi.gateway.api.app import create_app
    from tests.stack import test_settings

    settings = test_settings(
        control_db_url=f"sqlite+aiosqlite:///{(tmp_path / 'gw.db').as_posix()}",
        audit_seal_interval_seconds=1,
    )
    app = create_app(settings)
    gateway = app.state.gateway
    started = time.monotonic()
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        client.portal.call(_write, gateway.db, 3)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result = client.portal.call(verify_chain, gateway.db.session_factory)
            if result["sealed"] == 3:
                break
            time.sleep(0.2)
    assert result["intact"] is True and result["sealed"] == 3 and result["unsealed"] == 0
    assert time.monotonic() - started < 20  # no hang on shutdown


@pytest.mark.asyncio
async def test_rows_sealed_while_verifying_are_not_a_false_alarm(tmp_path):
    """Found live: the verifier read the head, the sealer then sealed more
    rows, and the walk saw them past that head: "rows 14232..14228 were
    removed from the end". Rows beyond the head read at the start are left
    for the next check. Simulated by rewinding the head to row 3 of 5."""
    db = await _db(tmp_path)
    await seal_pending(db.session_factory)
    rows = await _rows(db)
    async with db.session() as session:
        await session.execute(
            update(AuditChainHeadRecord)
            .where(AuditChainHeadRecord.id == 1)
            .values(seq=3, head_hash=rows[2].row_hash)
        )
        await session.commit()
    result = await verify_chain(db.session_factory)
    assert result["intact"] is True and result["sealed"] == 3 and result["head_seq"] == 3


@pytest.mark.asyncio
async def test_a_head_that_does_not_match_its_row_is_reported(tmp_path):
    db = await _db(tmp_path)
    await seal_pending(db.session_factory)
    async with db.session() as session:
        await session.execute(
            update(AuditChainHeadRecord).where(AuditChainHeadRecord.id == 1).values(head_hash="e" * 64)
        )
        await session.commit()
    result = await verify_chain(db.session_factory)
    assert result["intact"] is False
    assert result["first_problem"]["reason"] == "the last row doesn't match the recorded chain head"
