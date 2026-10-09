"""The Gateway pipeline (spec's central diagram, §1/§74).

This is the ONLY path from an Agent tool call to an actual database
operation. Every stage below is mandatory and none can be skipped by
anything the Agent, the LLM, or a chat message claims:

  Tool Registry -> Argument Validation -> Target Validation -> Authorization
  -> Rate Limiting -> Policy Engine -> Risk Engine -> Approval Engine
  -> Execution -> Data Minimization -> Audit

If a required approval doesn't exist yet, execution stops and an
`APPROVAL_REQUIRED` response is returned instead of ever reaching the
Execution Service.
"""

from __future__ import annotations

import datetime as dt
import time

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from numi.common.ids import new_id
from numi.common.models.execution import ExecutionRequest
from numi.common.models.failures import FailureCode, NumiError
from numi.common.models.identity import VerifiedIdentity
from numi.common.models.target import DatabaseTarget
from numi.common.models.tool import OperationType, ToolCallRequest, ToolCallResponse, ToolCallStatus
from numi.gateway.domain.approval import ApprovalContext, ApprovalEngine
from numi.gateway.domain.audit import AuditLog
from numi.gateway.domain.authorization import authorize
from numi.gateway.domain.autonomy import (
    AUTONOMOUS_ACTION_OUTCOME,
    AUTONOMOUS_EXECUTION,
    OUTCOME_FAILED,
    AutonomyConfig,
    AutonomyGate,
    fresh_maintenance_listing,
    is_autonomous,
    maintenance_item,
)
from numi.gateway.domain.data_policy import DataMinimizer, sqlglot_dialect_for_platform
from numi.gateway.domain.maintenance_schedules import check_call as check_schedule_call
from numi.gateway.domain.policy_engine import PolicyDecision, PolicyEngine
from numi.gateway.domain.rate_limiter import RateLimiter
from numi.gateway.domain.risk_engine import RiskEngine
from numi.gateway.domain.servers import ServerRegistry
from numi.gateway.domain.sql_validator import validate_readonly_sql
from numi.gateway.domain.target_validation import TargetValidator
from numi.gateway.domain.tool_catalog import ARGUMENT_MODELS
from numi.gateway.domain.tool_registry import ToolRegistry
from numi.gateway.infrastructure.execution_client import ExecutionClient

# Approved actions that act on one session: before one runs, the Gateway
# re-reads that session and refuses if it has ended or its id now belongs to
# a different session. Found in a live test: a kill approved after its
# target had gone was run anyway (against a pid Postgres could have handed
# to someone else) and reported as "completed successfully".
_SESSION_TOOLS = frozenset({"database.kill_session", "database.cancel_query"})
_SESSION_START_FIELDS = ("backend_start", "login_time")
# Enough for any real server's session list (the target mustn't be cut off).
_SESSION_READ_ROWS = 20000

# Audited before a write runs under a DBA's maintenance schedule (see
# gateway.domain.maintenance_schedules), like AUTONOMOUS_EXECUTION.
SCHEDULED_EXECUTION = "SCHEDULED_EXECUTION"


def session_identity_from_rows(rows: list[dict], session_id: str) -> dict | None:
    """{"session_id", "started"} for that session, or None when it isn't there."""
    row = next((r for r in rows if str(r.get("session_id")) == str(session_id)), None)
    if row is None:
        return None
    started = next((row.get(f) for f in _SESSION_START_FIELDS if row.get(f)), None)
    return {"session_id": str(session_id), "started": str(started) if started else None}


# server_id -> monotonic time of the last forced re-discovery (see
# ToolCallHandler._validate_target). Process-wide: a burst of calls naming
# objects that don't exist can re-crawl a server at most once per cooldown.
_FORCED_REFRESHES: dict[str, float] = {}
_FORCED_REFRESH_COOLDOWN_SECONDS = 300.0


def _enrich_target(target: DatabaseTarget, args_dict: dict) -> DatabaseTarget:
    """Fills object/session/query-level target fields from validated
    arguments when the caller only supplied them there — a single source of
    truth (the validated arguments model) rather than requiring the Agent to
    duplicate values across `target` and `arguments`."""
    updates = {}
    if args_dict.get("schema_name") and not target.schema_name:
        updates["schema"] = args_dict["schema_name"]
    if args_dict.get("table") and not target.object_name:
        updates["object"] = args_dict["table"]
    if args_dict.get("session_id") and not target.session_id:
        updates["session_id"] = args_dict["session_id"]
    if args_dict.get("query_id") and not target.query_id:
        updates["query_id"] = args_dict["query_id"]
    if not updates:
        return target
    return target.model_copy(update=updates)


class ToolCallHandler:
    def __init__(
        self,
        *,
        tool_registry: ToolRegistry,
        registry: ServerRegistry,
        target_validator: TargetValidator,
        policy_engine: PolicyEngine,
        risk_engine: RiskEngine,
        rate_limiter: RateLimiter,
        data_minimizer: DataMinimizer,
        execution_client: ExecutionClient,
        session: AsyncSession,
        discovery=None,
        agent_version: str = "unknown",
        channel: str = "unknown",
        identity_provider_name: str = "unknown",
        autonomy: AutonomyConfig | None = None,
    ):
        self._autonomy = autonomy
        # Set once a level-3 waiver lets an action run unattended.
        self._autonomous_waiver: dict | None = None
        self._tools = tool_registry
        self._registry = registry
        self._discovery = discovery
        self._targets = target_validator
        self._policy = policy_engine
        self._risk = risk_engine
        self._rate_limiter = rate_limiter
        self._minimizer = data_minimizer
        self._execution = execution_client
        self._session = session
        self._approvals = ApprovalEngine(session)
        self._audit = AuditLog(session)
        self._agent_version = agent_version
        self._channel = channel
        self._identity_provider_name = identity_provider_name

    async def handle(
        self, identity: VerifiedIdentity, request: ToolCallRequest
    ) -> ToolCallResponse:
        start = time.monotonic()
        correlation = {
            "conversation_id": request.conversation_id,
            "request_id": request.request_id,
            "investigation_id": request.investigation_id or "",
        }
        if request.schedule_id:
            correlation["schedule_id"] = request.schedule_id
        try:
            response = await self._handle_inner(identity, request, correlation)
            return response
        except NumiError as exc:
            # `_handle_inner` raises `NumiError` from two structurally different
            # places, and this is the one place that tells them apart: a
            # pre-execution refusal (target/auth/policy/risk/approval — the
            # Gateway never even attempted the operation) vs. the single
            # raise site after `self._execution.execute(...)` returns
            # `success=False` (step 9) — a real execution attempt that was
            # made and didn't succeed. Only `EXECUTION_FAILED`,
            # `EXECUTION_TIMEOUT`, and `DATABASE_UNAVAILABLE` can be raised
            # from that post-execution site (see the `FailureCode(result.error_code)`
            # construction there); every other code is necessarily a
            # pre-execution refusal. Centralizing the split here (rather than
            # threading a status distinction through every raise site in
            # `_handle_inner`) keeps `_handle_inner` reading as a linear
            # pipeline while still letting the Agent's orchestrator apply the
            # already-correct, already-tested distinction downstream: DENIED
            # is a policy fact that ends the turn, FAILED is evidence the
            # investigation records and continues past (see
            # `_submit_and_relay` in agent/orchestrator.py). Live-verified:
            # a real `database.get_error_logs` adapter failure against
            # sqlserver-dev-01 was previously misreported as DENIED and
            # aborted the whole investigation.
            #
            # DATABASE_OFFLINE, from either side, is not a failure: the
            # database is offline (restoring, single-user...) on purpose, and
            # that is the answer (numi.common.database_states).
            is_execution_outcome = exc.code in (
                FailureCode.EXECUTION_FAILED,
                FailureCode.EXECUTION_TIMEOUT,
                FailureCode.DATABASE_UNAVAILABLE,
            )
            status = ToolCallStatus.FAILED if is_execution_outcome else ToolCallStatus.DENIED
            if is_execution_outcome and self._autonomous_waiver is not None:
                # An unattended action that failed counts against the
                # server's circuit breaker (gateway.domain.autonomy).
                await self._audit.record(
                    event_type=AUTONOMOUS_ACTION_OUTCOME,
                    correlation_ids={**correlation, "server_id": self._autonomous_waiver["server_id"]},
                    actor_subject_id=identity.subject_id,
                    channel=self._channel,
                    tool_id=request.tool_id,
                    execution_result=OUTCOME_FAILED,
                    error_code=exc.code.value,
                )
            await self._audit.record(
                event_type="TOOL_CALL_FAILED" if is_execution_outcome else "TOOL_CALL_DENIED",
                correlation_ids=correlation,
                actor_subject_id=identity.subject_id,
                identity_provider=self._identity_provider_name,
                channel=self._channel,
                agent_version=self._agent_version,
                tool_id=request.tool_id,
                target=request.target,
                arguments=request.arguments,
                error_code=exc.code.value,
                duration_ms=int((time.monotonic() - start) * 1000),
            )
            if exc.code in (
                FailureCode.UNAUTHORIZED,
                FailureCode.AUTHENTICATION_FAILED,
                FailureCode.APPROVAL_MISMATCH,
                FailureCode.APPROVAL_INVALID,
                FailureCode.SEPARATION_OF_DUTIES_VIOLATION,
            ):
                await self._audit.record_security_event(
                    event_type=exc.code.value,
                    actor_subject_id=identity.subject_id,
                    detail={"tool_id": request.tool_id, "detail": exc.detail},
                )
            return ToolCallResponse(
                status=status,
                failure_code=exc.code.value,
                message=exc.detail,
            )

    async def _validate_target(self, target, scope):
        """Validate against the discovered catalog; if the database/object
        "was not found", re-discover that one server once and try again.
        Found live: a table created after the last discovery was rejected
        for a maintenance write although a live read had just listed it —
        the same would hit a DBA working on a new table. Reads already
        refresh lazily (above); this covers writes, rate-limited per server
        so naming objects that really don't exist can't force re-crawls."""
        try:
            return await self._targets.validate(target, scope)
        except NumiError as exc:
            if exc.code == FailureCode.DATABASE_OFFLINE and self._discovery is not None:
                # Answered from the catalog; have it re-checked soon so a
                # database brought back online is noticed within a minute.
                try:
                    server = self._registry.resolve(target)
                    await self._discovery.refresh_soon(server.id, older_than=dt.timedelta(minutes=1))
                except Exception:  # noqa: BLE001 — the answer stands either way
                    pass
                raise
            if (
                self._discovery is None
                or exc.code != FailureCode.INVALID_TARGET
                or "was not found" not in (exc.detail or "")
            ):
                raise
            try:
                server = self._registry.resolve(target)
            except Exception:  # noqa: BLE001
                raise exc from None
            last = _FORCED_REFRESHES.get(server.id)
            if last is not None and time.monotonic() - last < _FORCED_REFRESH_COOLDOWN_SECONDS:
                raise
            _FORCED_REFRESHES[server.id] = time.monotonic()
            try:
                await self._discovery.refresh_server(server.id)
            except Exception:  # noqa: BLE001 — no fresher catalog; the original answer stands
                raise exc from None
            return await self._targets.validate(target, scope)

    async def _autonomy_verdict(self, tool, ctx, target, evaluation, args_dict):
        """What the autonomy policy says about this call (only ever asked
        for the autonomous principal). Raises when Numi may not make the
        call at all, so the incident escalates with a recommendation."""
        if self._autonomy is None:
            raise NumiError(
                FailureCode.AUTONOMY_NOT_PERMITTED, "Autonomous operation is not configured."
            )
        gate = AutonomyGate(self._autonomy, self._session, self._fresh_rows)
        return await gate.evaluate(
            tool=tool,
            ctx=ctx,
            target=target,
            requires_dual_approval=evaluation.requires_dual_approval,
            arguments=args_dict,
        )

    async def _session_identity(self, ctx, session_id: str) -> dict | None:
        rows = await self._fresh_rows(ctx, "database.get_sessions", max_rows=_SESSION_READ_ROWS)
        return session_identity_from_rows(rows, session_id)

    async def _recheck_session(self, ctx, session_id: str, approved: dict | None) -> None:
        """Refuse an approved session action whose target changed since."""
        try:
            current = await self._session_identity(ctx, session_id)
        except Exception as exc:  # noqa: BLE001 — a destructive action fails closed
            raise NumiError(
                FailureCode.DEPENDENCY_UNAVAILABLE,
                f"Couldn't re-check session {session_id} before running the approved action, "
                "so nothing was run. Try the approval again.",
            ) from exc
        if current is None:
            raise NumiError(
                FailureCode.STATE_CHANGED_REAPPROVAL_REQUIRED,
                f"Session {session_id} has ended since this was approved, so nothing was run.",
            )
        if approved and approved.get("started") and current.get("started") != approved["started"]:
            raise NumiError(
                FailureCode.STATE_CHANGED_REAPPROVAL_REQUIRED,
                f"Session id {session_id} now belongs to a different session (the approved one "
                "ended and the id was reused), so nothing was run.",
            )

    async def _fresh_rows(self, ctx, tool_id: str, max_rows: int = 500) -> list[dict]:
        """The Gateway's own read of a read-only tool on the target, for the
        autonomy gate's preconditions — straight to the Execution Service,
        never through the Agent."""
        tool = self._tools.get(tool_id)
        result = await self._execution.execute(
            ExecutionRequest(
                execution_id=new_id("exec"),
                tool_id=tool.tool_id,
                tool_version=tool.version,
                platform=ctx.platform,
                server_id=ctx.server.id,
                database=ctx.database,
                arguments={},
                max_execution_time=tool.max_execution_time,
                max_result_rows=max_rows,
            )
        )
        if not result.success:
            raise RuntimeError(result.error_code or "blocking read failed")
        return list(result.rows)

    async def _handle_inner(
        self, identity: VerifiedIdentity, request: ToolCallRequest, correlation: dict
    ) -> ToolCallResponse:
        # 1. Tool Registry
        tool = self._tools.get(request.tool_id, request.tool_version)

        # 2. Argument validation — strict, schema-bound, no arbitrary fields
        args_model = ARGUMENT_MODELS.get(tool.tool_id)
        if args_model is None:
            raise NumiError(FailureCode.TOOL_NOT_FOUND, f"No argument schema for '{tool.tool_id}'.")
        try:
            validated_args = args_model.model_validate(request.arguments)
        except ValidationError as exc:
            raise NumiError(
                FailureCode.INVALID_ARGUMENTS, f"Invalid arguments for '{tool.tool_id}': {exc.errors()[:3]}"
            ) from exc
        args_dict = validated_args.model_dump(mode="json")

        # 3. Target parsing + enrichment + resolution against inventory
        try:
            raw_target = DatabaseTarget.model_validate(request.target)
        except ValidationError as exc:
            raise NumiError(FailureCode.INVALID_TARGET, f"Invalid target: {exc.errors()[:3]}") from exc
        target = _enrich_target(raw_target, args_dict)

        # Lazily (re)discover the target server's catalog so validation can
        # check the database/object against real, current metadata. Only for
        # read-only operations, and never fatal.
        if self._discovery is not None and tool.operation_type.value == "READ":
            try:
                server = self._registry.resolve(target)
                await self._discovery.ensure_fresh(server.id)
            except Exception:  # noqa: BLE001 — validate() will surface the real error
                pass

        ctx = await self._validate_target(target, tool.required_target_scope)

        # 3.5. Real-parser SQL validation for the (disabled-by-default) read-only
        # SQL tool — never reached for typed tools, and args_dict["sql"] is
        # replaced with the normalized, row-capped statement before it goes
        # anywhere near the Execution Service.
        if tool.tool_id == "database.execute_readonly_sql":
            dialect = "tsql" if ctx.platform.value == "sqlserver" else "postgres"
            validated_sql = validate_readonly_sql(
                args_dict["sql"], dialect=dialect, max_result_rows=tool.max_result_rows
            )
            args_dict = {**args_dict, "sql": validated_sql.normalized_sql}

        # 4. Authorization (independent of policy; hard identity/role gate)
        authorize(identity, tool, ctx)

        # 5. Rate limiting
        await self._rate_limiter.check(
            operation_type=tool.operation_type.value,
            requires_approval=tool.requires_approval,
            user_subject_id=identity.subject_id,
            conversation_id=request.conversation_id,
            tool_id=tool.tool_id,
            database_id=ctx.server.id,
            environment=ctx.environment.value,
        )

        # 5.5. A maintenance schedule a DBA set up in chat: only for its
        # owner, server, databases and operations, during the run Numi's
        # scheduler claimed (and, in production, inside the window). Its
        # change ticket is the one the policy sees — never the request's.
        schedule = None
        if request.schedule_id and tool.operation_type != OperationType.READ:
            if is_autonomous(self._channel):
                raise NumiError(
                    FailureCode.SCHEDULE_NOT_PERMITTED,
                    "Numi's own monitor can't act under a DBA's maintenance schedule.",
                )
            schedule = await check_schedule_call(self._session, request.schedule_id, identity, tool, ctx)
        change_id = schedule.change_ticket if schedule is not None else request.change_id

        # 6. Policy Engine
        role = identity.highest_role()
        evaluation = self._policy.evaluate(
            environment=ctx.environment,
            tool=tool,
            role=role,
            ctx=ctx,
            change_id=change_id,
        )
        if evaluation.decision == PolicyDecision.DENY:
            raise NumiError(
                FailureCode.POLICY_DENIED, f"Policy denies '{tool.tool_id}' for role {role.value}."
            )
        if evaluation.requires_change_ticket and not change_id:
            raise NumiError(
                FailureCode.CHANGE_TICKET_REQUIRED,
                f"'{tool.tool_id}' in {ctx.environment.value} requires an approved change ticket.",
            )

        # 6.5. Autonomy gate — only for Numi's own autonomous principal (see
        # gateway.domain.autonomy). It only tightens, with one exception:
        # a level-3 action whose preconditions, limits and breaker all pass
        # has the policy's approval requirement waived.
        verdict = None
        if is_autonomous(self._channel):
            verdict = await self._autonomy_verdict(tool, ctx, target, evaluation, args_dict)

        # 7. Risk Engine
        risk = self._risk.assess(tool=tool, environment=ctx.environment, ctx=ctx)

        # 8. Approval Engine
        needs_approval = evaluation.decision == PolicyDecision.REQUIRES_APPROVAL
        if verdict is not None:
            needs_approval = verdict.requires_approval or (needs_approval and not verdict.waived)
        schedule_evidence = None
        if schedule is not None:
            # The schedule's approval stands for the one the policy asks
            # for — if it was approved. A schedule only its owner confirmed
            # (no approval was needed then) never covers one needed now.
            if needs_approval and schedule.approver_subject_id is None:
                raise NumiError(
                    FailureCode.SCHEDULE_NOT_PERMITTED,
                    f"Numi won't run this under maintenance schedule {schedule.schedule_id}: the policy "
                    "now asks for approval, and the schedule was confirmed but never approved. "
                    "Schedule it again to have it approved.",
                )
            match = await fresh_maintenance_listing(self._fresh_rows, ctx, target, args_dict)
            if match is None:
                raise NumiError(
                    FailureCode.SCHEDULE_NOT_PERMITTED,
                    f"Numi won't run this maintenance on {maintenance_item(target, args_dict)}: "
                    "a fresh check no longer lists it as needing maintenance.",
                )
            schedule_evidence = {"candidate": match}
            needs_approval = False
        approval_ctx = ApprovalContext(
            request_id=request.request_id,
            actor=identity,
            tool=tool,
            target=target,
            normalized_arguments=args_dict,
            environment=ctx.environment.value,
            database_id=f"{ctx.server.id}/{ctx.database}" if ctx.database else ctx.server.id,
            risk=risk,
        )
        session_action = tool.tool_id in _SESSION_TOOLS and bool(target.session_id)
        if needs_approval:
            if not request.approval_id:
                session_identity = None
                if session_action:
                    try:
                        session_identity = await self._session_identity(ctx, str(target.session_id))
                    except Exception:  # noqa: BLE001 — unknown now; execution still re-checks
                        session_identity = None
                record = await self._approvals.create(
                    approval_ctx,
                    requires_dual_approval=evaluation.requires_dual_approval,
                    session_identity=session_identity,
                )
                await self._audit.record(
                    event_type="APPROVAL_REQUESTED",
                    correlation_ids=correlation,
                    actor_subject_id=identity.subject_id,
                    identity_provider=self._identity_provider_name,
                    channel=self._channel,
                    agent_version=self._agent_version,
                    tool_id=tool.tool_id,
                    tool_version=tool.version,
                    target=target.model_dump(mode="json"),
                    arguments=args_dict,
                    policy_decision=evaluation.decision.value,
                    risk=risk.model_dump(mode="json"),
                    approval_id=record.approval_id,
                )
                return ToolCallResponse(
                    status=ToolCallStatus.APPROVAL_REQUIRED,
                    approval_id=record.approval_id,
                    message="This action requires DBA approval before it will run.",
                    risk=risk.model_dump(mode="json"),
                    policy_decision=evaluation.decision.value,
                )
            # Approval must have been granted for THIS EXACT action already.
            approved = await self._approvals.verify_for_execution(
                approval_id=request.approval_id,
                expected_action_hash=approval_ctx.action_hash(),
            )
            if session_action:
                await self._recheck_session(
                    ctx, str(target.session_id), (approved.risk or {}).get("session_identity")
                )

        # 9. Execution (only reachable once ALLOW, or REQUIRES_APPROVAL + verified)
        if schedule is not None:
            approved = (
                f"approved by {schedule.approver_display}"
                if schedule.approver_subject_id
                else "confirmed by its owner"
            )
            await self._audit.record(
                event_type=SCHEDULED_EXECUTION,
                correlation_ids={**correlation, "server_id": ctx.server.id},
                actor_subject_id=identity.subject_id,
                identity_provider=self._identity_provider_name,
                channel=self._channel,
                agent_version=self._agent_version,
                tool_id=tool.tool_id,
                tool_version=tool.version,
                target=target.model_dump(mode="json"),
                arguments=args_dict,
                policy_decision=(
                    f"{evaluation.decision.value}; under maintenance schedule "
                    f"{schedule.schedule_id}, {approved}"
                ),
                risk={
                    **risk.model_dump(mode="json"),
                    "schedule": {
                        "schedule_id": schedule.schedule_id,
                        "change_ticket": schedule.change_ticket,
                        "approver": schedule.approver_display,
                    },
                    "preconditions": schedule_evidence,
                },
            )
        if verdict is not None and verdict.waived:
            # Recorded before the attempt: the hourly limit counts attempts,
            # and a crash mid-execution must still leave a trace.
            self._autonomous_waiver = {"server_id": ctx.server.id, "level": verdict.level}
            await self._audit.record(
                event_type=AUTONOMOUS_EXECUTION,
                correlation_ids={**correlation, "server_id": ctx.server.id},
                actor_subject_id=identity.subject_id,
                identity_provider=self._identity_provider_name,
                channel=self._channel,
                agent_version=self._agent_version,
                tool_id=tool.tool_id,
                tool_version=tool.version,
                target=target.model_dump(mode="json"),
                arguments=args_dict,
                policy_decision=f"{evaluation.decision.value}; waived at autonomy level {verdict.level}",
                risk={**risk.model_dump(mode="json"), "autonomy_preconditions": verdict.evidence},
            )
        execution_id = new_id("exec")
        exec_request = ExecutionRequest(
            execution_id=execution_id,
            tool_id=tool.tool_id,
            tool_version=tool.version,
            platform=ctx.platform,
            server_id=ctx.server.id,
            database=ctx.database,
            schema_name=target.schema_name,
            object_name=target.object_name,
            session_id=target.session_id,
            query_id=target.query_id,
            arguments={
                **args_dict,
                **{
                    k: v
                    for k, v in {
                        "schema_name": target.schema_name,
                        "table": target.object_name,
                        "session_id": target.session_id,
                        "query_id": target.query_id,
                    }.items()
                    if v is not None
                },
            },
            max_execution_time=tool.max_execution_time,
            max_result_rows=tool.max_result_rows,
        )
        result = await self._execution.execute(exec_request)

        if not result.success:
            raise NumiError(
                FailureCode(result.error_code) if result.error_code else FailureCode.EXECUTION_FAILED,
                result.error_detail or "Execution failed.",
            )

        if needs_approval:
            # Consume the approval so it cannot authorize a second execution
            # (spec §43 — duplicate execution / replay of an approved action).
            await self._approvals.mark_executed(request.approval_id)

        # 10. Data Minimization (applied here, once, before anything reaches the Agent)
        # `minimize` rather than `apply` so the literal-scrubbing outcome is
        # reported too (see data_policy.py's MinimizedResult). The platform's
        # sqlglot dialect is passed through so `query_text`-style fields are
        # parsed with the engine's own syntax rather than the generic
        # fallback — same mapping idea as the `validate_readonly_sql` call in
        # step 3.5 above, now shared via `sqlglot_dialect_for_platform`.
        minimized = self._minimizer.minimize(
            result.rows,
            max_rows=tool.max_result_rows,
            dialect=sqlglot_dialect_for_platform(ctx.platform.value),
        )
        masked_rows = minimized.rows
        masked_fields = minimized.masked_fields
        truncated = minimized.truncated

        # 11. Audit (success)
        await self._audit.record(
            event_type="TOOL_CALL_EXECUTED",
            correlation_ids=correlation,
            actor_subject_id=identity.subject_id,
            identity_provider=self._identity_provider_name,
            channel=self._channel,
            agent_version=self._agent_version,
            tool_id=tool.tool_id,
            tool_version=tool.version,
            target=target.model_dump(mode="json"),
            arguments=args_dict,
            policy_decision=evaluation.decision.value,
            risk=risk.model_dump(mode="json"),
            approval_id=request.approval_id,
            execution_result="SUCCESS",
        )

        return ToolCallResponse(
            status=ToolCallStatus.EXECUTED,
            execution_id=execution_id,
            result={
                "columns": result.columns,
                "rows": masked_rows,
                "row_count": len(masked_rows),
                "truncated": truncated or result.truncated,
                "masked_fields": masked_fields,
                # Distinct from `masked_fields`: these fields are still
                # present and still readable — only their literal VALUES
                # were replaced. Reported separately so a DBA can tell a
                # scrubbed statement from one that genuinely had no
                # literals (see data_policy.py's MinimizedResult).
                "literal_scrubbed_fields": minimized.literal_scrubbed_fields,
                "affected": result.affected,
            },
            risk=risk.model_dump(mode="json"),
            policy_decision=evaluation.decision.value,
            message="Completed.",
        )
