"""Control-plane database schema (spec §58).

This is the Gateway's own PostgreSQL database — it is NOT a target database
and the Agent has no route to it. It stores identity/role bindings, the
database inventory, tool registry versions, conversations/investigations,
tool requests/executions, approvals, and the append-only audit and security
event logs.

All identifiers are ULIDs stored as text (sortable by creation time). All
timestamps are UTC.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from numi.common.ids import new_id


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class Base(DeclarativeBase):
    pass


# ---------------------------------------------------------------------------
# Identity / authorization
# ---------------------------------------------------------------------------


class UserRecord(Base):
    """A cached, periodically-refreshed projection of an IdP identity.

    This table is a *cache* for audit/display convenience only — it is never
    the authority for whether a user is authorized. Authorization always
    re-resolves against the live `IdentityProvider` (spec §37: "context must
    never override authorization").
    """

    __tablename__ = "users"

    subject_id: Mapped[str] = mapped_column(String, primary_key=True)
    email: Mapped[str] = mapped_column(String, nullable=False, index=True)
    display_name: Mapped[str] = mapped_column(String, nullable=False)
    last_seen_groups: Mapped[list] = mapped_column(JSON, default=list)
    last_seen_roles: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class IdentityGroupRecord(Base):
    __tablename__ = "identity_groups"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: new_id("grp"))
    name: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    description: Mapped[str] = mapped_column(String, default="")


class RoleRecord(Base):
    __tablename__ = "roles"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: new_id("role"))
    name: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    description: Mapped[str] = mapped_column(String, default="")


class RoleBindingRecord(Base):
    """Maps an identity group name to a role name (mirrors config/identity.yaml
    for audit/reporting; the live authorization decision uses the config file
    / IdentityProvider directly, not this table, to avoid drift ambiguity)."""

    __tablename__ = "role_bindings"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: new_id("rb"))
    group_name: Mapped[str] = mapped_column(String, nullable=False, index=True)
    role_name: Mapped[str] = mapped_column(String, nullable=False, index=True)


# ---------------------------------------------------------------------------
# Discovered catalog (populated by the discovery crawler via the Gateway)
# ---------------------------------------------------------------------------


class ServerCatalogRecord(Base):
    """One row per registered server — the latest discovered catalog, as
    JSON (`numi.common.models.catalog.ServerCatalog`). The in-memory
    `CatalogStore` is authoritative at runtime; this table lets the catalog
    survive a Gateway restart and be shared across replicas. The Agent
    never writes here."""

    __tablename__ = "server_catalogs"

    server_id: Mapped[str] = mapped_column(String, primary_key=True)
    discovered_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    engine_version: Mapped[str] = mapped_column(String, default="")
    engine_edition: Mapped[str] = mapped_column(String, default="")
    catalog: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


# ---------------------------------------------------------------------------
# Tool registry
# ---------------------------------------------------------------------------


class ToolRecord(Base):
    __tablename__ = "tools"

    tool_id: Mapped[str] = mapped_column(String, primary_key=True)
    latest_version: Mapped[str] = mapped_column(String, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class ToolVersionRecord(Base):
    __tablename__ = "tool_versions"
    __table_args__ = (Index("ix_tool_versions_tool_id_version", "tool_id", "version", unique=True),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: new_id("tv"))
    tool_id: Mapped[str] = mapped_column(String, nullable=False)
    version: Mapped[str] = mapped_column(String, nullable=False)
    definition: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

# ---------------------------------------------------------------------------
# Conversation / session / investigation state
# ---------------------------------------------------------------------------


class ConversationRecord(Base):
    __tablename__ = "conversations"

    conversation_id: Mapped[str] = mapped_column(
        String, primary_key=True, default=lambda: new_id("conv")
    )
    channel: Mapped[str] = mapped_column(String, nullable=False)
    channel_thread_id: Mapped[str] = mapped_column(String, default="")
    user_subject_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class AgentSessionRecord(Base):
    __tablename__ = "agent_sessions"

    agent_session_id: Mapped[str] = mapped_column(
        String, primary_key=True, default=lambda: new_id("asess")
    )
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.conversation_id"))
    database_context: Mapped[dict] = mapped_column(JSON, default=dict)
    investigation_id: Mapped[str | None] = mapped_column(String, default=None)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class InvestigationRecord(Base):
    __tablename__ = "investigations"

    investigation_id: Mapped[str] = mapped_column(
        String, primary_key=True, default=lambda: new_id("inv")
    )
    conversation_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    user_subject_id: Mapped[str] = mapped_column(String, nullable=False)
    # Indexed separately from `target` (a JSON blob) so memory recall and
    # cross-server correlation can query by server directly rather than
    # scanning/filtering JSON — see migration 0003.
    server_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True, default=None)
    # Same reasoning, for cross-server correlation's other two filters (see
    # migration 0005 and gateway.domain.investigation_store.find_similar).
    # None means either freeform (no playbook matched) or predates this
    # column — never treated as "matches everything".
    playbook_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True, default=None)
    environment: Mapped[str | None] = mapped_column(String, nullable=True, index=True, default=None)
    target: Mapped[dict] = mapped_column(JSON, default=dict)
    problem: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String, default="INVESTIGATING")
    evidence: Mapped[list] = mapped_column(JSON, default=list)
    hypotheses: Mapped[list] = mapped_column(JSON, default=list)
    findings: Mapped[list] = mapped_column(JSON, default=list)
    recommendations: Mapped[list] = mapped_column(JSON, default=list)
    actions: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class InvestigationEventRecord(Base):
    __tablename__ = "investigation_events"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: new_id("ievt"))
    investigation_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String, nullable=False)  # OBSERVATION/HYPOTHESIS/...
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class LlmDecisionEventRecord(Base):
    """Durable counterpart to a handful of structured log lines (see
    gateway.domain.decision_events for exactly which ones and why not all
    of them): a conclusion rejected by grounding/verification/self-critique,
    or a cross-provider fallback substitution. Small, queryable, and meant
    to be reviewed periodically (see the /v1/decision-events/summary
    rollup) — never raw prompts or DBA content, matching the masking
    conventions everywhere else in this schema."""

    __tablename__ = "llm_decision_events"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: new_id("dqe"))
    conversation_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    investigation_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    event_type: Mapped[str] = mapped_column(String, nullable=False, index=True)
    provider: Mapped[str] = mapped_column(String, default="")
    model: Mapped[str] = mapped_column(String, default="")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

# ---------------------------------------------------------------------------
# Tool requests / executions
# ---------------------------------------------------------------------------


class ToolRequestRecord(Base):
    __tablename__ = "tool_requests"

    request_id: Mapped[str] = mapped_column(String, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    investigation_id: Mapped[str | None] = mapped_column(String, default=None)
    user_subject_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    tool_id: Mapped[str] = mapped_column(String, nullable=False)
    tool_version: Mapped[str] = mapped_column(String, nullable=False)
    target: Mapped[dict] = mapped_column(JSON, default=dict)
    arguments: Mapped[dict] = mapped_column(JSON, default=dict)
    reason: Mapped[str] = mapped_column(Text, default="")
    policy_decision: Mapped[str] = mapped_column(String, default="")
    risk: Mapped[dict] = mapped_column(JSON, default=dict)
    approval_id: Mapped[str | None] = mapped_column(String, default=None)
    status: Mapped[str] = mapped_column(String, default="RECEIVED")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

class ToolExecutionRecord(Base):
    __tablename__ = "tool_executions"

    execution_id: Mapped[str] = mapped_column(
        String, primary_key=True, default=lambda: new_id("exec")
    )
    request_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    tool_id: Mapped[str] = mapped_column(String, nullable=False)
    started_at: Mapped[dt.datetime] = mapped_column(default=_utcnow)
    finished_at: Mapped[dt.datetime | None] = mapped_column(default=None)
    success: Mapped[bool | None] = mapped_column(Boolean, default=None)
    result_summary: Mapped[dict] = mapped_column(JSON, default=dict)
    verification_status: Mapped[str] = mapped_column(String, default="NOT_APPLICABLE")
    error_code: Mapped[str | None] = mapped_column(String, default=None)


# ---------------------------------------------------------------------------
# Approvals
# ---------------------------------------------------------------------------


class ApprovalRecord(Base):
    __tablename__ = "approvals"

    approval_id: Mapped[str] = mapped_column(
        String, primary_key=True, default=lambda: new_id("appr")
    )
    request_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    actor_subject_id: Mapped[str] = mapped_column(String, nullable=False)
    tool_id: Mapped[str] = mapped_column(String, nullable=False)
    tool_version: Mapped[str] = mapped_column(String, nullable=False)
    target: Mapped[dict] = mapped_column(JSON, default=dict)
    normalized_arguments: Mapped[dict] = mapped_column(JSON, default=dict)
    risk: Mapped[dict] = mapped_column(JSON, default=dict)
    policy: Mapped[dict] = mapped_column(JSON, default=dict)
    action_hash: Mapped[str] = mapped_column(String, nullable=False)
    requires_dual_approval: Mapped[bool] = mapped_column(Boolean, default=False)
    approver_1_subject_id: Mapped[str | None] = mapped_column(String, default=None)
    approver_2_subject_id: Mapped[str | None] = mapped_column(String, default=None)
    status: Mapped[str] = mapped_column(String, default="PENDING")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), default=None)


class ApprovalEventRecord(Base):
    __tablename__ = "approval_events"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: new_id("aevt"))
    approval_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String, nullable=False)
    actor_subject_id: Mapped[str] = mapped_column(String, default="")
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

# ---------------------------------------------------------------------------
# Audit / security / change management / incidents / knowledge
# ---------------------------------------------------------------------------


class AuditEventRecord(Base):
    """Append-only. No UPDATE/DELETE route is exposed anywhere in the API —
    see gateway.api.routers.audit and gateway.domain.audit."""

    __tablename__ = "audit_events"
    __table_args__ = (Index("ux_audit_events_seq", "seq", unique=True),)

    audit_event_id: Mapped[str] = mapped_column(
        String, primary_key=True, default=lambda: new_id("aud")
    )
    correlation_ids: Mapped[dict] = mapped_column(JSON, default=dict)
    actor_subject_id: Mapped[str] = mapped_column(String, default="")
    identity_provider: Mapped[str] = mapped_column(String, default="")
    channel: Mapped[str] = mapped_column(String, default="")
    agent_version: Mapped[str] = mapped_column(String, default="")
    tool_id: Mapped[str] = mapped_column(String, default="")
    tool_version: Mapped[str] = mapped_column(String, default="")
    target: Mapped[dict] = mapped_column(JSON, default=dict)
    arguments_hash: Mapped[str] = mapped_column(String, default="")
    policy_decision: Mapped[str] = mapped_column(String, default="")
    risk: Mapped[dict] = mapped_column(JSON, default=dict)
    approval_id: Mapped[str | None] = mapped_column(String, default=None)
    execution_result: Mapped[str] = mapped_column(String, default="")
    error_code: Mapped[str | None] = mapped_column(String, default=None)
    duration_ms: Mapped[int | None] = mapped_column(Integer, default=None)
    event_type: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    # Tamper evidence (migration 0008): set by the Gateway's sealer a few
    # seconds after the row is written, never by the write path itself (see
    # gateway.domain.audit_chain). `row_hash` covers every column above plus
    # `seq` and the previous row's hash.
    seq: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    prev_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    row_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)


class AuditChainHeadRecord(Base):
    """The audit chain's last sealed position: one row (id 1). Sealers lock
    it, so concurrent Gateways extend the chain one at a time."""

    __tablename__ = "audit_chain_head"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    head_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ChangeRequestRecord(Base):
    __tablename__ = "change_requests"

    change_id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: new_id("chg"))
    change_type: Mapped[str] = mapped_column(String, default="")
    requested_by: Mapped[str] = mapped_column(String, default="")
    approved_by: Mapped[str] = mapped_column(String, default="")
    scheduled_start: Mapped[dt.datetime | None] = mapped_column(default=None)
    scheduled_end: Mapped[dt.datetime | None] = mapped_column(default=None)
    affected_database: Mapped[str] = mapped_column(String, default="")
    affected_objects: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String, default="OPEN")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class IncidentRecord(Base):
    """One detected operational problem on one server, from first signal to
    resolution. Written by the Agent's monitor (see `agent.autonomy`) via
    `gateway.domain.incident_store`; `status` is the coarse OPEN/CLOSED
    flag, `state` the lifecycle stage (DETECTED, INVESTIGATING, ...).
    Columns after `updated_at` were added by migration 0006."""

    __tablename__ = "incidents"

    incident_id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: new_id("inc"))
    investigation_id: Mapped[str | None] = mapped_column(String, default=None)
    title: Mapped[str] = mapped_column(String, default="")
    status: Mapped[str] = mapped_column(String, default="OPEN")
    severity: Mapped[str] = mapped_column(String, default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )
    server_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True, default=None)
    kind: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # What makes two signals "the same incident" (kind + server + the
    # condition's stable identity, e.g. the head blocker's session id) —
    # indexed because every probe cycle looks an open incident up by it.
    fingerprint: Mapped[str | None] = mapped_column(String, nullable=True, index=True, default=None)
    state: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    evidence: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    diagnosis: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    candidate_action: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    approval_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True, default=None)
    action_request_ids: Mapped[list | None] = mapped_column(JSON, nullable=True, default=None)
    slack_thread_ts: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    source: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    detected_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    last_seen_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    resolved_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    occurrences: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    false_positive: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    # Migration 0007. P1 (most urgent) to P4, computed by the monitor from
    # severity, environment and the server's business impact; and the id of
    # the incident group this one was correlated into, if any.
    priority: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    group_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True, default=None)


class IncidentEventRecord(Base):
    """An incident's timeline: every state change, probe re-sighting worth
    keeping, action, verification and DBA feedback, in order."""

    __tablename__ = "incident_events"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: new_id("incevt"))
    incident_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String, nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class MetricSampleRecord(Base):
    """One numeric reading from a monitor probe (e.g. a server's connection
    count), kept so detectors can compare "now" against that server's own
    recent baseline instead of a fixed threshold alone. Pruned by age."""

    __tablename__ = "metric_samples"
    __table_args__ = (Index("ix_metric_samples_server_metric_ts", "server_id", "metric", "ts"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: new_id("ms"))
    server_id: Mapped[str] = mapped_column(String, nullable=False)
    metric: Mapped[str] = mapped_column(String, nullable=False)
    value: Mapped[float] = mapped_column(Float, nullable=False)
    ts: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class KnowledgeDocumentRecord(Base):
    __tablename__ = "knowledge_documents"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: new_id("kb"))
    doc_type: Mapped[str] = mapped_column(String, default="runbook")
    title: Mapped[str] = mapped_column(String, nullable=False)
    content: Mapped[str] = mapped_column(Text, default="")
    tags: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

class SecurityEventRecord(Base):
    """Append-only record of every security-relevant denial/anomaly (spoofed
    identity attempts, approval tampering, rate-limit abuse, etc.), separate
    from the general audit log so security monitoring can alert on it in
    isolation."""

    __tablename__ = "security_events"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: new_id("sec"))
    event_type: Mapped[str] = mapped_column(String, nullable=False)
    actor_subject_id: Mapped[str] = mapped_column(String, default="")
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    severity: Mapped[str] = mapped_column(String, default="WARNING")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


# ---------------------------------------------------------------------------
# Scheduled jobs (the dashboard's Jobs page)
# ---------------------------------------------------------------------------


class JobScheduleRecord(Base):
    """A scheduled job as its owner (the Agent) last declared it: name,
    schedule, whether it is on, and how to switch it on. Re-declared every
    few minutes, so `updated_at` also says the Agent is alive."""

    __tablename__ = "job_schedules"

    job_id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    category: Mapped[str] = mapped_column(String, nullable=False, default="")
    schedule: Mapped[str] = mapped_column(String, nullable=False, default="")
    trigger: Mapped[dict] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    how_to_enable: Mapped[str] = mapped_column(String, nullable=False, default="")
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    service: Mapped[str] = mapped_column(String, nullable=False, default="agent")
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class JobRunRecord(Base):
    """One run of a scheduled job: when it started and finished, how it
    ended and a one-line outcome. Kept 30 days."""

    __tablename__ = "job_runs"
    __table_args__ = (Index("ix_job_runs_job_started", "job_id", "started_at"),)

    run_id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: new_id("run"))
    job_id: Mapped[str] = mapped_column(String, nullable=False)
    target: Mapped[str | None] = mapped_column(String, nullable=True)
    started_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String, nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)


class MaintenanceScheduleRecord(Base):
    """Maintenance a DBA scheduled from chat: which server and databases,
    what may run (statistics updates, index rebuilds), when, and under
    whose authority. In production it carries a change ticket and the
    approval. The Gateway checks it on every call made under it (see
    gateway.domain.maintenance_schedules)."""

    __tablename__ = "maintenance_schedules"
    __table_args__ = (Index("ix_maintenance_schedules_status", "status"),)

    schedule_id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: new_id("msch"))
    status: Mapped[str] = mapped_column(String, nullable=False)
    owner_subject_id: Mapped[str] = mapped_column(String, nullable=False)
    owner_display: Mapped[str] = mapped_column(String, nullable=False, default="")
    owner_channel: Mapped[str] = mapped_column(String, nullable=False)
    owner_channel_account_id: Mapped[str] = mapped_column(String, nullable=False)
    conversation_id: Mapped[str] = mapped_column(String, nullable=False, default="")
    server_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    environment: Mapped[str] = mapped_column(String, nullable=False)
    databases: Mapped[list] = mapped_column(JSON, default=list)
    operations: Mapped[list] = mapped_column(JSON, default=list)
    cadence: Mapped[dict] = mapped_column(JSON, default=dict)
    change_ticket: Mapped[str | None] = mapped_column(String, nullable=True)
    max_items: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    run_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    needs_approval: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    approver_subject_id: Mapped[str | None] = mapped_column(String, nullable=True)
    approver_display: Mapped[str | None] = mapped_column(String, nullable=True)
    decided_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    request_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    warnings: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    # A schedule waiting to be confirmed or approved lapses at this time.
    expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The start of the last run Numi claimed, and that run's job run id.
    last_occurrence_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_run_id: Mapped[str | None] = mapped_column(String, nullable=True)
