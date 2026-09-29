"""incident lifecycle columns, incident_events, metric_samples

Revision ID: 0006
Revises: 0005
Create Date: 2026-09-28

The `incidents` table has existed since 0001 but nothing wrote to it. The
Agent's continuous monitor (agent.autonomy) now opens, deduplicates and
closes incidents, so the table gains the lifecycle columns that needs, plus
an `incident_events` timeline and a `metric_samples` table for per-server
baselines. Same existence-checked shape as 0003/0005 (columns) and 0004
(tables): 0001's `create_all()` snapshots live metadata, so on a fresh
database all of this already exists by the time this revision runs.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

_INCIDENT_COLUMNS: list[tuple[str, sa.types.TypeEngine]] = [
    ("server_id", sa.String()),
    ("kind", sa.String()),
    ("fingerprint", sa.String()),
    ("state", sa.String()),
    ("summary", sa.Text()),
    ("evidence", sa.JSON()),
    ("diagnosis", sa.Text()),
    ("candidate_action", sa.JSON()),
    ("approval_id", sa.String()),
    ("action_request_ids", sa.JSON()),
    ("slack_thread_ts", sa.String()),
    ("source", sa.String()),
    ("detected_at", sa.DateTime(timezone=True)),
    ("last_seen_at", sa.DateTime(timezone=True)),
    ("resolved_at", sa.DateTime(timezone=True)),
    ("occurrences", sa.Integer()),
    ("false_positive", sa.Boolean()),
]

_INCIDENT_INDEXED = ("server_id", "fingerprint", "approval_id")


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    columns = {c["name"] for c in inspector.get_columns("incidents")}
    for name, type_ in _INCIDENT_COLUMNS:
        if name not in columns:
            op.add_column("incidents", sa.Column(name, type_, nullable=True))
    indexes = {i["name"] for i in inspector.get_indexes("incidents")}
    for name in _INCIDENT_INDEXED:
        index_name = f"ix_incidents_{name}"
        if index_name not in indexes:
            op.create_index(index_name, "incidents", [name])

    tables = set(inspector.get_table_names())
    if "incident_events" not in tables:
        op.create_table(
            "incident_events",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("incident_id", sa.String(), nullable=False),
            sa.Column("event_type", sa.String(), nullable=False),
            sa.Column("payload", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_incident_events_incident_id", "incident_events", ["incident_id"])
    if "metric_samples" not in tables:
        op.create_table(
            "metric_samples",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("server_id", sa.String(), nullable=False),
            sa.Column("metric", sa.String(), nullable=False),
            sa.Column("value", sa.Float(), nullable=False),
            sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index(
            "ix_metric_samples_server_metric_ts", "metric_samples", ["server_id", "metric", "ts"]
        )


def downgrade() -> None:
    op.drop_table("metric_samples")
    op.drop_table("incident_events")
    for name in _INCIDENT_INDEXED:
        op.drop_index(f"ix_incidents_{name}", table_name="incidents")
    for name, _type in reversed(_INCIDENT_COLUMNS):
        op.drop_column("incidents", name)
