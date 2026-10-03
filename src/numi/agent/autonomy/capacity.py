"""Capacity risk: is a server running out of room, now or soon?

Deterministic, from `get_storage` (read about hourly) and each database's
size trend (a least-squares line over up to 7 days of samples, computed by
the Gateway). Three kinds of risk:

  file_limit     a SQL Server data/log file with a fixed max_size is 85%+
                 full, or is projected to reach it within 14 days
  rapid_growth   a database is growing 20%+ a day and at least 1 GB a day
  server_limit   the server's total is 85%+ of its configured
                 `capacity_limit_gb`, or projected to reach it within
                 14 days (the registry's own ceiling: Postgres can't see
                 disk free space, so this is the only limit it has)

Projections need enough history (12+ samples over 6+ hours) and are
skipped until then; a fixed file limit that is already nearly full is
reported straight away. The action is always escalation with the
numbers: there is no safe automatic fix for running out of space.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from numi.agent.autonomy.detectors import Signal, SignalKind
from numi.common.blocking import int_or_none

DB_SIZE_METRIC = "db_size_mb:"

FULL_PCT = 85.0
HORIZON_DAYS = 14.0
RAPID_GROWTH_FRACTION = 0.20
RAPID_GROWTH_MIN_MB_PER_DAY = 1024.0
MIN_TREND_SAMPLES = 12
MIN_TREND_SPAN_HOURS = 6.0

# SQL Server `max_size` (8 KB pages): -1 unlimited; 268435456 is the "2 TB"
# default on log files, i.e. effectively unlimited too.
_UNLIMITED_MAX_PAGES = frozenset({-1, 0, 268435456})
# MySQL's own schemas, never a capacity concern.
_MYSQL_SYSTEM_SCHEMAS = frozenset({"mysql", "sys", "information_schema", "performance_schema"})


@dataclass(frozen=True)
class StorageSnapshot:
    db_sizes_mb: dict[str, float] = field(default_factory=dict)
    # SQL Server files that have a fixed ceiling.
    limited_files: list[dict[str, Any]] = field(default_factory=list)


def parse_storage(platform: str, rows: list[dict[str, Any]]) -> StorageSnapshot:
    sizes: dict[str, float] = {}
    limited: list[dict[str, Any]] = []
    if platform == "postgresql":
        for row in rows:
            size_bytes = int_or_none(row.get("database_size_bytes"))
            if row.get("database_name") and size_bytes is not None:
                sizes[str(row["database_name"])] = size_bytes / (1024 * 1024)
        return StorageSnapshot(db_sizes_mb=sizes)
    if platform in ("mysql", "mariadb"):
        # One row per schema (a MySQL "database"), MySQL's own included.
        for row in rows:
            database = str(row.get("database_name") or row.get("schema_name") or "")
            size_bytes = int_or_none(row.get("database_size_bytes"))
            if database and database.lower() not in _MYSQL_SYSTEM_SCHEMAS and size_bytes is not None:
                sizes[database] = size_bytes / (1024 * 1024)
        return StorageSnapshot(db_sizes_mb=sizes)
    if platform == "sqlserver":
        for row in rows:
            database = str(row.get("database_name") or "")
            size_mb = int_or_none(row.get("size_mb"))
            if not database or size_mb is None:
                continue
            file_type = str(row.get("type_desc") or "").upper()
            if file_type == "ROWS":
                sizes[database] = sizes.get(database, 0.0) + size_mb
            max_pages = int_or_none(row.get("max_size"))
            if max_pages is not None and max_pages not in _UNLIMITED_MAX_PAGES and max_pages > 0:
                max_mb = max_pages * 8 / 1024
                limited.append(
                    {
                        "database": database,
                        "file": str(row.get("file_name") or ""),
                        "type": file_type,
                        "size_mb": float(size_mb),
                        "max_mb": max_mb,
                        "used_pct": round(size_mb * 100.0 / max_mb, 1),
                    }
                )
    return StorageSnapshot(db_sizes_mb=sizes, limited_files=limited)


def capacity_signal(server, storage: StorageSnapshot, trends: dict[str, Any]) -> Signal | None:
    """`trends`: database name -> MetricTrend (or None) for its size."""
    risks: list[dict[str, Any]] = []

    for f in storage.limited_files:
        days = _days_until(f["max_mb"] - f["size_mb"], _growth_mb_per_day(trends.get(f["database"])))
        if f["used_pct"] >= FULL_PCT or (days is not None and days <= HORIZON_DAYS):
            risks.append({"risk": "file_limit", **f, "days_left": _round(days)})

    for database, size_mb in storage.db_sizes_mb.items():
        growth = _growth_mb_per_day(trends.get(database))
        if (
            growth is not None
            and size_mb > 0
            and growth >= RAPID_GROWTH_MIN_MB_PER_DAY
            and growth / size_mb >= RAPID_GROWTH_FRACTION
        ):
            risks.append(
                {
                    "risk": "rapid_growth",
                    "database": database,
                    "size_mb": round(size_mb, 1),
                    "growth_mb_per_day": round(growth, 1),
                }
            )

    limit_gb = getattr(server, "capacity_limit_gb", None)
    if limit_gb:
        total_mb = sum(storage.db_sizes_mb.values())
        growths = [_growth_mb_per_day(trends.get(db)) for db in storage.db_sizes_mb]
        total_growth = sum(g for g in growths if g is not None and g > 0) if any(growths) else None
        limit_mb = float(limit_gb) * 1024
        used_pct = total_mb * 100.0 / limit_mb
        days = _days_until(limit_mb - total_mb, total_growth)
        if used_pct >= FULL_PCT or (days is not None and days <= HORIZON_DAYS):
            risks.append(
                {
                    "risk": "server_limit",
                    "size_mb": round(total_mb, 1),
                    "limit_mb": limit_mb,
                    "used_pct": round(used_pct, 1),
                    "days_left": _round(days),
                }
            )

    if not risks:
        return None
    urgent = any(
        (r.get("days_left") is not None and r["days_left"] <= 3) or r.get("used_pct", 0) >= 95
        for r in risks
    )
    return Signal(
        kind=SignalKind.CAPACITY_RISK,
        server_id=server.server_id,
        severity="HIGH" if urgent else "MEDIUM",
        title=f"Storage capacity risk on {server.server_id}",
        summary=_summary(risks),
        evidence={"risks": risks[:10]},
    )


def capacity_lines(evidence: dict[str, Any]) -> list[str]:
    lines = []
    for r in (evidence.get("risks") or [])[:5]:
        if r.get("risk") == "file_limit":
            left = f", about {r['days_left']} days left" if r.get("days_left") is not None else ""
            lines.append(
                f"{r['database']} file {r['file']} ({r['type']}): {r['size_mb']:.0f} of "
                f"{r['max_mb']:.0f} MB ({r['used_pct']}%){left}"
            )
        elif r.get("risk") == "rapid_growth":
            lines.append(
                f"{r['database']}: {r['size_mb']:.0f} MB, growing {r['growth_mb_per_day']:.0f} MB a day"
            )
        elif r.get("risk") == "server_limit":
            left = f", about {r['days_left']} days left" if r.get("days_left") is not None else ""
            lines.append(
                f"All databases: {r['size_mb']:.0f} of {r['limit_mb']:.0f} MB ({r['used_pct']}%){left}"
            )
    return lines


def _summary(risks: list[dict[str, Any]]) -> str:
    first = capacity_lines({"risks": risks[:1]})
    more = f" (and {len(risks) - 1} more)" if len(risks) > 1 else ""
    return (first[0] if first else "Storage is running out") + more + "."


def _growth_mb_per_day(trend) -> float | None:
    if trend is None or trend.count < MIN_TREND_SAMPLES or trend.span_hours < MIN_TREND_SPAN_HOURS:
        return None
    return trend.slope_per_hour * 24


def _days_until(remaining_mb: float, growth_mb_per_day: float | None) -> float | None:
    if growth_mb_per_day is None or growth_mb_per_day <= 0:
        return None
    return max(remaining_mb, 0.0) / growth_mb_per_day


def _round(days: float | None) -> float | None:
    return None if days is None else round(days, 1)
