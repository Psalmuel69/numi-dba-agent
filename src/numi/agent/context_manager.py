"""Conversation / investigation state (spec §25, §26, §37, §56).

Kept entirely in the Agent process (never a database credential or policy
decision in sight). Nothing stored here is ever treated as an authorization
grant — `database_context` is a convenience so "check it again" resolves to
the right target, but every tool call is still independently authorized by
the Gateway from scratch on every single request (spec §37).
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from typing import Any, Literal

from numi.agent.llm.fallback import FallbackEvent
from numi.common.ids import new_id

# The stages this codebase's control flow can actually and accurately
# observe an investigation transitioning through. Deliberately a small,
# bounded subset of a much richer 17-state investigation lifecycle from an
# external playbook spec (NEW -> TRIAGED -> ... -> AWAITING_APPROVAL ->
# APPROVED -> EXECUTING -> ... -> RESOLVED/CLOSED): most of those states
# aren't independently observable here (this Agent process has no distinct
# moment where an investigation becomes "TRIAGED" or "EVIDENCE_COLLECTED"
# as opposed to just "still investigating"), and the approval/execution
# richness that spec bakes into its own state machine already lives
# correctly elsewhere in this codebase — `PendingApproval` and the
# Gateway's own audit trail — so duplicating it into a second, parallel
# copy here would only ever be something that could drift out of sync with
# the real decision-maker, never a source of truth of its own.
#
# "AWAITING_VERIFICATION" is deliberately never a value `status` itself is
# ever assigned — see `InvestigationState.effective_status` below.
InvestigationStage = Literal[
    "INVESTIGATING",
    "AWAITING_CLARIFICATION",
    "AWAITING_VERIFICATION",
    "CONCLUDED_VERIFIED",
    "CONCLUDED_UNRESOLVED",
    "CONCLUDED_UNVERIFIED",
    "CONCLUDED_NO_ACTION",
]

# The four terminal stages — used by `InvestigationState.is_concluded` so a
# call site that only cares about "concluded vs. not" never has to
# enumerate all four itself (and can't silently miss one if a fifth were
# ever added later).
_CONCLUDED_STAGES: frozenset[str] = frozenset(
    {"CONCLUDED_VERIFIED", "CONCLUDED_UNRESOLVED", "CONCLUDED_UNVERIFIED", "CONCLUDED_NO_ACTION"}
)


@dataclasses.dataclass
class PendingApproval:
    approval_id: str
    tool_id: str
    summary: str
    # The exact ToolCallRequest (as a plain dict) that produced this
    # approval requirement — resubmitted verbatim (with approval_id filled
    # in) once approved, so the Gateway's action-hash check always matches.
    request: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class InvestigationState:
    investigation_id: str
    problem: str
    target: dict[str, Any] = dataclasses.field(default_factory=dict)
    status: InvestigationStage = "INVESTIGATING"
    evidence: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    hypotheses: list[str] = dataclasses.field(default_factory=list)
    findings: list[str] = dataclasses.field(default_factory=list)
    recommendations: list[str] = dataclasses.field(default_factory=list)
    actions: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    transcript: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    turn_count: int = 0
    # Set once, when the investigation starts, from a deterministic keyword
    # match on the problem text (see agent.playbooks.library.match_playbook);
    # None means a freeform investigation. Only the id is kept (not the
    # Playbook object) so this state stays a plain, serializable dataclass;
    # look the object up via `get_playbook` when needed.
    playbook_id: str | None = None
    playbook_step: int = 0
    # The session the DBA's own message told Numi to end ("kill session 53"),
    # never the model's reading of it; `_end_named_session` acts on it.
    end_session_id: str | None = None
    # Likewise when it said "end the blocking session" without a number:
    # `_end_head_blocker` finds which session that is.
    end_head_blocker: bool = False
    # True only for an investigation nobody is sitting in front of (the
    # scheduled daily digest, an alert-triggered or monitor investigation:
    # see `orchestrator.run_comprehensive_summary` and
    # `run_triggered_investigation`). It may propose read-only diagnostics and
    # nothing else, ever: a write-shaped proposal is dropped before a
    # `ToolCallRequest` is built, and an APPROVAL_REQUIRED response never
    # becomes a `PendingApproval`, so an unattended run can neither execute a
    # write nor leave an approval card for a DBA to rubber-stamp without the
    # context that produced it.
    #
    # On the investigation rather than a parameter threaded through the loop:
    # every enforcement point (`_continue_investigation`'s tool-menu filter,
    # `_submit_and_relay`'s hard gate and its APPROVAL_REQUIRED branch)
    # receives the investigation, and a field that travels with it can't be
    # dropped by one call site the way a defaulted keyword argument can.
    # False for every DBA-driven investigation.
    #
    # Pinned by tests/unit/test_scheduled_digest_never_writes.py.
    read_only: bool = False
    # How many record_observation actions the LLM has proposed *in a row*
    # (reset by any other action) — see orchestrator._MAX_CONSECUTIVE_
    # RECORD_OBSERVATIONS: a real model can get stuck restating the same
    # finding as one observation after another instead of ever calling
    # conclude, burning the whole turn budget on a case that was already
    # answerable after the first one.
    consecutive_record_observations: int = 0
    # Consecutive AskClarification turns — reset by any other action. Kept
    # separate from turn_count: a clarification is the DBA narrowing down a
    # target, not the model looping on diagnostics, so it doesn't spend the
    # shared diagnostic turn budget, but still needs its own bound (see
    # orchestrator._MAX_CLARIFICATION_TURNS) so an unresolved back-and-forth
    # can't run forever across many separate requests.
    clarification_count: int = 0
    # The DBA's raw reply when resuming an in-progress investigation — see
    # orchestrator.handle_message's resume path and _problem_statement_for_
    # llm. Set right before the next decide_next_action call, consumed
    # (cleared) by that same call so it doesn't linger and get repeated on
    # a later turn within the same request that has nothing to do with it.
    last_message: str = ""
    # Set when a write tool with a cheap, correlated read-only re-check (see
    # orchestrator._VERIFICATION_TOOLS_BY_WRITE_TOOL: kill_session /
    # cancel_query against get_blocking_sessions / get_sessions /
    # get_running_queries) executes, and cleared when one of those re-checks
    # executes, whatever it finds (`last_verification` holds the verdict).
    # None means no such write yet, or it has been re-checked. Without it a
    # DBA could get a clean "Completed" when the condition never cleared. See
    # `_finalize_conclude` (which acts on it) and `_submit_and_relay` (where
    # it's set and cleared).
    pending_verification: dict[str, Any] | None = None
    # The outcome of the most recently completed write-then-recheck
    # sequence this investigation has seen: "RESOLVED" (the recheck no
    # longer shows the condition the write targeted), "UNRESOLVED" (it
    # still does — the write executed but did not actually take effect), or
    # None (no such sequence has completed yet). Never set directly by the
    # model — derived structurally from a read tool's own result rows in
    # `_submit_and_relay`. Read by `_format_report` to state the real,
    # independently-checked outcome in the DBA-facing reply rather than
    # trusting the model's own free-text claim of success.
    last_verification: str | None = None
    # Set True the first time this investigation fires its one-time Gateway
    # persistence + memory-recall bootstrap (see
    # orchestrator._continue_investigation) — guards against redoing it on
    # every resumed turn, since the investigation object itself lives only
    # in this process and has no other way to know "have I already told the
    # Gateway about myself."
    remote_bootstrap_done: bool = False
    # Recalled findings from past, concluded investigations on the same
    # server (see gateway.domain.investigation_memory). Deliberately kept
    # separate from `evidence`, never merged into it: `evidence` is what
    # `_ungrounded_identifiers` treats as things *this* investigation
    # actually confirmed via a real tool call — folding a prior
    # investigation's unverified claim in there would let the model cite it
    # as if it had just confirmed it itself. This is prompt background only.
    memory_context: list[dict[str, Any]] = dataclasses.field(default_factory=list)

    @property
    def is_concluded(self) -> bool:
        """True once this investigation has reached any of the four
        CONCLUDED_* stages — the one place that answers "is this
        investigation concluded or not" so a call site that only cares
        about that (e.g. deciding whether a DBA's reply resumes an
        existing investigation or starts a fresh one) never has to
        enumerate all four itself."""
        return self.status in _CONCLUDED_STAGES

    @property
    def effective_status(self) -> InvestigationStage:
        """`status` as stored, with one addition: a write still awaiting
        its independent post-execution re-check (see
        `pending_verification`'s own docstring) reports as
        AWAITING_VERIFICATION here, even though `status` itself is never
        actually written to that value anywhere. Deliberate:
        `pending_verification` is already the one authoritative record of
        whether a re-check is outstanding — set and cleared in exactly one
        place, `orchestrator._update_pending_verification` — so mirroring
        it into a second, independently-written value on `status` would
        just be two things that could drift out of sync. Only ever
        overrides a plain INVESTIGATING: a stage the DBA is actively
        blocking on (AWAITING_CLARIFICATION) or a stage that's already
        final (any CONCLUDED_*) takes precedence over a re-check that can
        simply wait for the loop to get back to it."""
        if self.status == "INVESTIGATING" and self.pending_verification is not None:
            return "AWAITING_VERIFICATION"
        return self.status


@dataclasses.dataclass
class ConversationState:
    conversation_id: str
    channel: str
    channel_thread_id: str
    channel_account_id: str
    database_context: dict[str, Any] = dataclasses.field(default_factory=dict)
    investigation: InvestigationState | None = None
    pending_approval: PendingApproval | None = None
    # Per-conversation LLM choice (set via the `/model` command). None -> use
    # the deployment's configured default. Never an authorization input.
    llm_provider: str | None = None
    llm_model: str | None = None
    # Set when this conversation is a Slack thread under one of the
    # monitor's incidents: what that incident is about, handed to every
    # investigation started here (see AgentOrchestrator.attach_incident_context).
    incident_context: str = ""
    # That incident's id, so "close this" in its thread knows which one.
    incident_id: str = ""
    # A request to write SQL that is waiting for "which engine?" (see
    # AgentOrchestrator._maybe_sql_assist): {"kind": ..., "message": ...}.
    pending_sql_request: dict[str, Any] | None = None
    # A maintenance schedule request waiting on one answer (a change ticket,
    # an end date, when...): {"text", "missing", "at"} — see
    # agent.maintenance_schedules.ScheduleChat.
    pending_schedule_request: dict[str, Any] | None = None
    # The last few exchanges, oldest first: [{"role": "dba"|"numi", "text"}].
    # Context for reading the next message ("rewrite that query", "and on
    # prod?"), never an authorization input. See `remember_turn`.
    history: list[dict[str, str]] = dataclasses.field(default_factory=list)
    # The report or notice Numi posted that this Slack thread is under (see
    # ContextManager.remember_post).
    report: str = ""
    # The engine of the last SQL written or reviewed here, for a follow-up.
    sql_dialect: str | None = None
    # Transient, per-INBOUND-MESSAGE scratch space, not conversation state:
    # every cross-provider LLM fallback that happened while handling the
    # message currently being answered (see agent.llm.fallback). Cleared at
    # the top of `AgentOrchestrator.handle_message` and drained by that same
    # method into the reply text, so a DBA is always told when a different
    # vendor produced their answer. Lives here purely because the
    # ConversationState is the one object already threaded through every
    # layer that can make an LLM call — nothing ever reads it across
    # messages, and it is never an authorization input.
    llm_fallback_notices: list[FallbackEvent] = dataclasses.field(default_factory=list)
    updated_at: dt.datetime = dataclasses.field(
        default_factory=lambda: dt.datetime.now(dt.UTC)
    )


HISTORY_TURNS = 20
_HISTORY_CHARS = 3000
_REPORT_CHARS = 12000


def remember_turn(state: ConversationState, message: str, reply: str) -> None:
    """Add one exchange to `state.history`, keeping the last few, each cut
    to a length an LLM prompt can afford."""
    for role, text in (("dba", message), ("numi", reply)):
        if text and text.strip():
            state.history.append({"role": role, "text": text.strip()[:_HISTORY_CHARS]})
    del state.history[:-HISTORY_TURNS]


def history_text(state: ConversationState) -> str:
    """`state.history` as a transcript for a prompt; empty when there is none."""
    names = {"dba": "DBA", "numi": "Numi"}
    lines = [f"{names.get(t['role'], t['role'])}: {t['text']}" for t in getattr(state, "history", None) or []]
    if report := getattr(state, "report", ""):
        lines.insert(0, f"Numi posted this, and the conversation is in its thread:\n{report}")
    return "\n\n".join(lines)


class ContextManager:
    """The in-process conversation cache. The Agent runs
    `agent.context_store.RedisContextManager`, which keeps it in Redis too so
    it survives a restart; the API layer calls `load` before and `save`
    after each request, which are no-ops here."""

    def __init__(self) -> None:
        self._conversations: dict[str, ConversationState] = {}

    def get_or_create(
        self, conversation_id: str, channel: str, channel_thread_id: str, channel_account_id: str
    ) -> ConversationState:
        state = self._conversations.get(conversation_id)
        if state is None:
            state = ConversationState(
                conversation_id=conversation_id,
                channel=channel,
                channel_thread_id=channel_thread_id,
                channel_account_id=channel_account_id,
            )
            self._conversations[conversation_id] = state
        return state

    def start_investigation(self, state: ConversationState, problem: str) -> InvestigationState:
        state.investigation = InvestigationState(investigation_id=new_id("inv"), problem=problem)
        return state.investigation

    def touch(self, state: ConversationState) -> None:
        state.updated_at = dt.datetime.now(dt.UTC)

    async def remember_post(self, channel_id: str, ts: str, text: str) -> None:
        """Keep a message Numi posted to Slack on its own, so a reply in its
        thread knows what it said. The id is the one Channels gives that
        thread (channels.api.app._slack_conversation_id)."""
        conversation_id = f"slack:{channel_id}:{ts}"
        self.get_or_create(conversation_id, "slack", ts, "").report = text[:_REPORT_CHARS]
        await self.save(conversation_id)

    async def load(self, conversation_id: str) -> None:
        """Bring a conversation this process hasn't seen into memory."""

    async def save(self, conversation_id: str) -> None:
        """Persist a conversation after a request changed it."""
