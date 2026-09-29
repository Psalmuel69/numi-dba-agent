"""Incident persistence (Gateway side).

Write-through like `investigation_store`: incidents are few but every probe
cycle may touch one, so there is no cache to keep coherent across replicas.
The Gateway only stores and serves what the Agent's monitor recorded; it
never opens or closes an incident on its own.
"""

from __future__ import annotations

import datetime as dt
import math
from abc import ABC, abstractmethod
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from numi.common.models.incident import (
    CLOSED_STATES,
    IncidentState,
    IncidentStateConflict,
    MetricBaseline,
    MetricSample,
    MetricTrend,
)
from numi.gateway.infrastructure.db.models import (
    IncidentEventRecord,
    IncidentRecord,
    MetricSampleRecord,
)

# Upper bound on rows read to compute one baseline. At the default 2-minute
# probe interval a day is 720 samples, so this covers a multi-day window
# without an unbounded scan.
_BASELINE_MAX_ROWS = 5000

_CLOSED_STATE_VALUES = frozenset(s.value for s in CLOSED_STATES)


def _state_value(value: Any) -> Any:
    return value.value if isinstance(value, IncidentState) else value


class IncidentStore(ABC):
    @abstractmethod
    async def create(self, **fields: Any) -> IncidentRecord: ...

    @abstractmethod
    async def update(self, incident_id: str, **fields: Any) -> IncidentRecord | None: ...

    @abstractmethod
    async def get(self, incident_id: str) -> IncidentRecord | None: ...

    @abstractmethod
    async def list_incidents(
        self,
        *,
        open_only: bool = False,
        server_id: str | None = None,
        fingerprint: str | None = None,
        approval_id: str | None = None,
        since: dt.datetime | None = None,
        slack_thread_ts: str | None = None,
        group_id: str | None = None,
        limit: int = 50,
    ) -> list[IncidentRecord]: ...

    @abstractmethod
    async def append_event(self, incident_id: str, event_type: str, payload: dict) -> None: ...

    @abstractmethod
    async def events(self, incident_id: str, *, limit: int = 200) -> list[IncidentEventRecord]: ...

    @abstractmethod
    async def event_counts(self, *, since: dt.datetime) -> dict[str, int]: ...

    @abstractmethod
    async def investigations_marked_wrong(self) -> set[str]: ...

    @abstractmethod
    async def events_since(
        self, *, since: dt.datetime, event_types: list[str], limit: int = 20000
    ) -> list[IncidentEventRecord]: ...

    @abstractmethod
    async def add_samples(self, samples: list[MetricSample]) -> None: ...

    @abstractmethod
    async def baseline(
        self, server_id: str, metric: str, *, since: dt.datetime
    ) -> MetricBaseline: ...

    @abstractmethod
    async def trend(self, server_id: str, metric: str, *, since: dt.datetime) -> MetricTrend: ...

    @abstractmethod
    async def prune_samples(self, *, before: dt.datetime) -> int: ...


class DbIncidentStore(IncidentStore):
    def __init__(self, session_factory: async_sessionmaker):
        self._sf = session_factory

    async def create(self, **fields: Any) -> IncidentRecord:
        async with self._sf() as session:
            existing = await session.get(IncidentRecord, fields.get("incident_id"))
            if existing is not None:
                # Idempotent on a duplicate id, same as investigations: a
                # retried create must not 500 or open a second incident.
                return existing
            fields = {k: _state_value(v) for k, v in fields.items()}
            fields.setdefault("status", "OPEN")
            fields.setdefault("occurrences", 1)
            fields.setdefault("last_seen_at", fields.get("detected_at"))
            record = IncidentRecord(**fields)
            session.add(record)
            await session.commit()
            await session.refresh(record)
            return record

    async def update(self, incident_id: str, **fields: Any) -> IncidentRecord | None:
        """Raises `IncidentStateConflict` when `expected_state` is given and
        the incident has moved on. The row is locked for the check, so two
        concurrent compare-and-sets on the same incident can't both win."""
        expected_state = _state_value(fields.pop("expected_state", None))
        async with self._sf() as session:
            stmt = select(IncidentRecord).where(IncidentRecord.incident_id == incident_id)
            if expected_state is not None:
                stmt = stmt.with_for_update()
            record = (await session.execute(stmt)).scalar_one_or_none()
            if record is None:
                return None
            if expected_state is not None and record.state != expected_state:
                raise IncidentStateConflict(
                    f"Incident {incident_id} is {record.state}, not {expected_state}."
                )
            for key, value in fields.items():
                if value is not None:
                    setattr(record, key, _state_value(value))
            if record.state in _CLOSED_STATE_VALUES:
                record.status = "CLOSED"
                if record.resolved_at is None:
                    record.resolved_at = dt.datetime.now(dt.UTC)
            else:
                record.status = "OPEN"
            await session.commit()
            await session.refresh(record)
            return record

    async def get(self, incident_id: str) -> IncidentRecord | None:
        async with self._sf() as session:
            return await session.get(IncidentRecord, incident_id)

    async def list_incidents(
        self,
        *,
        open_only: bool = False,
        server_id: str | None = None,
        fingerprint: str | None = None,
        approval_id: str | None = None,
        since: dt.datetime | None = None,
        slack_thread_ts: str | None = None,
        group_id: str | None = None,
        limit: int = 50,
    ) -> list[IncidentRecord]:
        stmt = select(IncidentRecord).where(IncidentRecord.kind.is_not(None))
        if group_id is not None:
            stmt = stmt.where(IncidentRecord.group_id == group_id)
        if slack_thread_ts is not None:
            stmt = stmt.where(IncidentRecord.slack_thread_ts == slack_thread_ts)
        if open_only:
            stmt = stmt.where(IncidentRecord.status == "OPEN")
        if server_id is not None:
            stmt = stmt.where(IncidentRecord.server_id == server_id)
        if fingerprint is not None:
            stmt = stmt.where(IncidentRecord.fingerprint == fingerprint)
        if approval_id is not None:
            stmt = stmt.where(IncidentRecord.approval_id == approval_id)
        if since is not None:
            stmt = stmt.where(IncidentRecord.created_at >= since)
        stmt = stmt.order_by(IncidentRecord.created_at.desc()).limit(limit)
        async with self._sf() as session:
            return list((await session.execute(stmt)).scalars().all())

    async def append_event(self, incident_id: str, event_type: str, payload: dict) -> None:
        async with self._sf() as session:
            session.add(
                IncidentEventRecord(incident_id=incident_id, event_type=event_type, payload=payload)
            )
            await session.commit()

    async def events(self, incident_id: str, *, limit: int = 200) -> list[IncidentEventRecord]:
        stmt = (
            select(IncidentEventRecord)
            .where(IncidentEventRecord.incident_id == incident_id)
            .order_by(IncidentEventRecord.created_at.asc(), IncidentEventRecord.id.asc())
            .limit(limit)
        )
        async with self._sf() as session:
            return list((await session.execute(stmt)).scalars().all())

    async def event_counts(self, *, since: dt.datetime) -> dict[str, int]:
        """How many timeline events of each type since a time — e.g. how
        many incidents were ever escalated, not just how many are now."""
        stmt = (
            select(IncidentEventRecord.event_type, func.count())
            .where(IncidentEventRecord.created_at >= since)
            .group_by(IncidentEventRecord.event_type)
        )
        async with self._sf() as session:
            return {event_type: int(n) for event_type, n in (await session.execute(stmt)).all()}

    async def investigations_marked_wrong(self) -> set[str]:
        """Investigations behind incidents whose latest DBA verdict
        (`/incident <id> diagnosis-wrong`) is "wrong" — kept out of memory
        recall (gateway.domain.investigation_memory)."""
        stmt = (
            select(IncidentEventRecord.incident_id, IncidentEventRecord.payload)
            .where(IncidentEventRecord.event_type == "DIAGNOSIS_FEEDBACK")
            .order_by(IncidentEventRecord.created_at.asc(), IncidentEventRecord.id.asc())
        )
        async with self._sf() as session:
            latest: dict[str, str] = {}
            for incident_id, payload in (await session.execute(stmt)).all():
                latest[incident_id] = str((payload or {}).get("verdict") or "")
            wrong = [incident_id for incident_id, verdict in latest.items() if verdict == "wrong"]
            if not wrong:
                return set()
            rows = await session.execute(
                select(IncidentRecord.investigation_id).where(
                    IncidentRecord.incident_id.in_(wrong), IncidentRecord.investigation_id.is_not(None)
                )
            )
            return {investigation_id for (investigation_id,) in rows.all()}

    async def events_since(
        self, *, since: dt.datetime, event_types: list[str], limit: int = 20000
    ) -> list[IncidentEventRecord]:
        """Timeline events of some types across all incidents, oldest first
        — one query for the weekly review instead of one per incident."""
        stmt = (
            select(IncidentEventRecord)
            .where(
                IncidentEventRecord.created_at >= since,
                IncidentEventRecord.event_type.in_(event_types),
            )
            .order_by(IncidentEventRecord.created_at.asc(), IncidentEventRecord.id.asc())
            .limit(limit)
        )
        async with self._sf() as session:
            return list((await session.execute(stmt)).scalars().all())

    async def add_samples(self, samples: list[MetricSample]) -> None:
        if not samples:
            return
        async with self._sf() as session:
            session.add_all(
                MetricSampleRecord(
                    server_id=s.server_id, metric=s.metric, value=float(s.value), ts=s.ts
                )
                for s in samples
            )
            await session.commit()

    async def baseline(
        self, server_id: str, metric: str, *, since: dt.datetime
    ) -> MetricBaseline:
        stmt = (
            select(MetricSampleRecord.value)
            .where(
                MetricSampleRecord.server_id == server_id,
                MetricSampleRecord.metric == metric,
                MetricSampleRecord.ts >= since,
            )
            .order_by(MetricSampleRecord.ts.desc())
            .limit(_BASELINE_MAX_ROWS)
        )
        async with self._sf() as session:
            values = [float(v) for v in (await session.execute(stmt)).scalars().all()]
        if not values:
            return MetricBaseline(server_id=server_id, metric=metric)
        mean = sum(values) / len(values)
        variance = sum((v - mean) ** 2 for v in values) / len(values)
        return MetricBaseline(
            server_id=server_id,
            metric=metric,
            count=len(values),
            mean=mean,
            stddev=math.sqrt(variance),
        )

    async def trend(self, server_id: str, metric: str, *, since: dt.datetime) -> MetricTrend:
        stmt = (
            select(MetricSampleRecord.ts, MetricSampleRecord.value)
            .where(
                MetricSampleRecord.server_id == server_id,
                MetricSampleRecord.metric == metric,
                MetricSampleRecord.ts >= since,
            )
            .order_by(MetricSampleRecord.ts.asc())
            .limit(_BASELINE_MAX_ROWS)
        )
        async with self._sf() as session:
            rows = [(ts, float(v)) for ts, v in (await session.execute(stmt)).all()]
        return least_squares_trend(server_id, metric, rows)

    async def prune_samples(self, *, before: dt.datetime) -> int:
        async with self._sf() as session:
            result = await session.execute(
                delete(MetricSampleRecord).where(MetricSampleRecord.ts < before)
            )
            await session.commit()
            return int(result.rowcount or 0)


def least_squares_trend(
    server_id: str, metric: str, rows: list[tuple[dt.datetime, float]]
) -> MetricTrend:
    """Slope of the best-fit line through (hours, value) points."""
    if len(rows) < 2:
        latest = rows[-1][1] if rows else None
        return MetricTrend(server_id=server_id, metric=metric, count=len(rows), latest=latest)

    def hours(ts: dt.datetime) -> float:
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=dt.UTC)
        return ts.timestamp() / 3600

    xs = [hours(ts) for ts, _ in rows]
    ys = [v for _, v in rows]
    n = len(rows)
    mean_x, mean_y = sum(xs) / n, sum(ys) / n
    var_x = sum((x - mean_x) ** 2 for x in xs)
    covariance = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True))
    slope = 0.0 if var_x == 0 else covariance / var_x
    return MetricTrend(
        server_id=server_id,
        metric=metric,
        count=n,
        span_hours=xs[-1] - xs[0],
        latest=ys[-1],
        slope_per_hour=slope,
    )
