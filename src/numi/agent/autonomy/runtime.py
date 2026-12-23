"""The monitor's runtime: one probe loop per monitored server.

Started from the Agent's lifespan only when `MONITOR_SERVERS` names at
least one server — the same one-switch shape as the daily digest. Each
server gets its own asyncio task on its own interval, started staggered so
a fleet isn't probed in one burst, and one slow or dead server never delays
another's checks.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from dataclasses import dataclass

from numi.agent.autonomy.capacity import (
    DB_SIZE_METRIC,
    StorageSnapshot,
    capacity_signal,
    parse_storage,
)
from numi.agent.autonomy.detectors import (
    Detection,
    ServerHistory,
    SignalKind,
    Thresholds,
    detect,
)
from numi.agent.autonomy.incidents import IncidentManager, IncidentNotifier
from numi.agent.autonomy.maintenance import MAINTENANCE_KIND, MaintenanceManager
from numi.agent.autonomy.probes import (
    MONITOR_ACCOUNT,
    STORAGE_TOOL,
    MonitoredServer,
    Prober,
    ProbeResult,
)
from numi.agent.autonomy.responder import RESUMABLE_STATES, IncidentResponder
from numi.agent.autonomy.review import weekly_review
from numi.agent.jobs import unrecorded
from numi.common.config import Settings
from numi.common.models.identity import AUTONOMOUS_CHANNEL
from numi.common.models.incident import IncidentState, IncidentView, MetricBaseline, MetricSample
from numi.common.observability import get_logger

logger = get_logger(__name__)

# Replication and backup status change slowly; read them every N-th cycle
# (and on the first one).
SLOW_CHECK_EVERY = 5
# How long a fetched baseline is reused before asking the Gateway again.
_BASELINE_TTL = dt.timedelta(minutes=30)
_BASELINE_METRICS = ("connections",)
_SAMPLE_RETENTION_DAYS = 14
# Storage is read about once an hour (and on the first cycle).
_CAPACITY_CHECK_SECONDS = 3600
_STAGGER_SECONDS = 5.0
# A restart reviews a server's maintenance only if its last review is older
# than this: a review can load a big server for minutes, and a deploy
# shouldn't add one the daily review has already done.
_REVIEW_CATCH_UP_AFTER = dt.timedelta(hours=24)
# A DBA asking in chat gets a review no older than this.
_REVIEW_FRESH_FOR = dt.timedelta(minutes=10)


def parse_interval_overrides(raw: str) -> dict[str, int]:
    """"kika-prod:300,other:600" -> {"kika-prod": 300, "other": 600}.
    Malformed entries are skipped with a warning rather than failing
    startup: the server still gets the default interval."""
    overrides: dict[str, int] = {}
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        name, _, seconds = item.rpartition(":")
        try:
            overrides[name.strip().lower()] = max(int(seconds), 15)
        except ValueError:
            logger.warning("monitor_interval_override_invalid", entry=item)
    return overrides


def select_monitored_servers(
    registered: list[dict],
    configured: str,
    *,
    default_interval: int,
    overrides: dict[str, int],
    watch_all: bool = False,
    warn: bool = True,
) -> list[MonitoredServer]:
    """The servers to watch, in this order:
    - those named in `MONITOR_SERVERS` (ids or aliases), as before;
    - with `watch_all` (MONITOR_ENABLED=true), every active server in
      servers.yaml; otherwise only those marked `monitor: true` there.
    A server marked `monitor: false` is never watched. Anything the
    registry doesn't know is logged and skipped; the Gateway would refuse
    to probe it anyway.

    Interval: a MONITOR_SLOW_SERVERS entry, else the server's own
    `monitor_interval_seconds`, else the default."""
    wanted = [w.strip() for w in (configured or "").split(",") if w.strip()]
    chosen: list[MonitoredServer] = []
    seen: set[str] = set()
    excluded = {str(s.get("id", "")) for s in registered if s.get("monitor") is False}

    def add(match: dict, name: str) -> None:
        server_id = str(match["id"])
        if server_id in seen:
            return
        seen.add(server_id)
        own = match.get("monitor_interval_seconds")
        interval = overrides.get(
            server_id.lower(), overrides.get(name.lower(), int(own) if own else default_interval)
        )
        chosen.append(
            MonitoredServer(
                server_id=server_id,
                platform=str(match.get("platform", "")),
                environment=str(match.get("environment", "")),
                interval_seconds=interval,
                criticality=str(match.get("criticality") or "standard"),
                classification=str(match.get("classification") or "internal"),
                related_servers=tuple(str(s) for s in (match.get("related_servers") or ())),
                maintenance_window=dict(match.get("maintenance_window") or {}),
                capacity_limit_gb=match.get("capacity_limit_gb"),
                excluded_databases=tuple(
                    sorted({str(d).lower() for d in (match.get("monitor_exclude_databases") or ())})
                ),
            )
        )

    for name in wanted:
        match = next(
            (
                s
                for s in registered
                if str(s.get("id", "")).lower() == name.lower()
                or name.lower() in [str(a).lower() for a in (s.get("aliases") or [])]
            ),
            None,
        )
        if match is None:
            if warn:
                logger.warning("monitor_server_not_registered", server=name)
            continue
        if str(match["id"]) in excluded:
            if warn:
                logger.info("monitor_server_excluded", server=match["id"])
            continue
        add(match, name)
    for match in registered:
        marked = match.get("monitor")
        if marked is False or not (marked is True or (watch_all and marked is None)):
            continue
        if str(match.get("status") or "active") != "active":
            if warn:
                logger.warning(
                    "monitor_server_not_active", server=match.get("id"), status=match.get("status")
                )
            continue
        add(match, str(match["id"]))
    return chosen


def _signature(server: MonitoredServer) -> tuple:
    """Everything a server's loop depends on (the maintenance window is
    left out of MonitoredServer's own equality)."""
    return (server, json.dumps(server.maintenance_window, sort_keys=True, default=str))


@dataclass
class _ServerState:
    history: ServerHistory
    cycles: int = 0


class AutonomyRuntime:
    def __init__(
        self,
        *,
        settings: Settings,
        tool_client,
        notifier: IncidentNotifier | None,
        orchestrator=None,
        thresholds: Thresholds | None = None,
    ):
        self._settings = settings
        self._tools = tool_client
        self._orchestrator = orchestrator
        self._prober = Prober(tool_client)
        # server_id -> (when, result) of the latest backup-status read, for
        # the weekly review.
        self.latest_backups: dict[str, tuple[dt.datetime, ProbeResult]] = {}
        self._thresholds = thresholds or Thresholds(
            long_query_seconds=settings.monitor_long_query_seconds
        )
        self.incidents = IncidentManager(
            tool_client=tool_client,
            notifier=notifier,
            channel_id=settings.incident_slack_channel or settings.daily_report_slack_channel,
        )
        self.maintenance = MaintenanceManager(
            tool_client=tool_client,
            incidents=self.incidents,
            prober=self._prober,
            mode=settings.maintenance_mode,
        )
        # server_id -> the UTC date of its last maintenance review.
        self._last_review: dict[str, dt.date] = {}
        # No orchestrator (tests of the monitor alone) = detect only.
        self.responder = (
            IncidentResponder(
                orchestrator=orchestrator,
                tool_client=tool_client,
                incidents=self.incidents,
                max_concurrent=settings.monitor_max_concurrent_investigations,
                investigations_per_hour=settings.monitor_investigations_per_hour,
            )
            if orchestrator is not None
            else None
        )
        self._states: dict[str, _ServerState] = {}
        self._baselines: dict[tuple[str, str], tuple[dt.datetime, MetricBaseline]] = {}
        self._tasks: list[asyncio.Task] = []
        # One loop per watched server, so the list can change while running.
        self._loops: dict[str, asyncio.Task] = {}
        self.servers: list[MonitoredServer] = []
        # Records the monitor's scheduled jobs for the dashboard (agent.jobs);
        # set by the Agent app. None: runs aren't recorded.
        self.jobs = None

    @property
    def enabled(self) -> bool:
        if self._settings.monitor_enabled is not None:
            return self._settings.monitor_enabled
        return bool(self._settings.monitor_servers.strip())

    def start(self) -> None:
        if not self.enabled:
            logger.info("monitor_disabled")
            return
        self._tasks.append(asyncio.create_task(self._bootstrap(), name="monitor-bootstrap"))

    async def stop(self) -> None:
        if self.responder is not None:
            await self.responder.stop()
        tasks = [*self._tasks, *self._loops.values()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._tasks.clear()
        self._loops.clear()

    async def _bootstrap(self) -> None:
        """Wait for the Gateway, resolve the server list, then start one
        loop per server. The Agent can start before the Gateway is ready,
        so this retries instead of giving up."""
        delay = 5.0
        while True:
            try:
                registered = await self._tools.list_servers()
                # Also learns each probe tool's time limit, and fails fast
                # (401) if the Gateway has no autonomy config.
                await self._tools.available_tools(AUTONOMOUS_CHANNEL, MONITOR_ACCOUNT)
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "monitor_bootstrap_retry",
                    error_type=type(exc).__name__,
                    error=str(exc),
                    retry_in_seconds=delay,
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, 120.0)

        self.servers = self._select(registered, warn=True)
        logger.info(
            "monitor_started",
            servers=[f"{s.server_id}@{s.interval_seconds}s" for s in self.servers],
        )
        self._publish(self.servers)
        await self._close_unwatched()
        await self._resume_open_incidents()
        for index, server in enumerate(self.servers):
            self._start_loop(server, index * _STAGGER_SECONDS)
        self._tasks.append(asyncio.create_task(self._housekeeping(), name="monitor-housekeeping"))
        self._tasks.append(asyncio.create_task(self._refresh_loop(), name="monitor-refresh"))

    def _select(self, registered: list[dict], *, warn: bool) -> list[MonitoredServer]:
        return select_monitored_servers(
            registered,
            self._settings.monitor_servers,
            default_interval=self._settings.monitor_interval_seconds,
            overrides=parse_interval_overrides(self._settings.monitor_slow_servers),
            watch_all=self._settings.monitor_enabled is True,
            warn=warn,
        )

    def _publish(self, servers: list[MonitoredServer]) -> None:
        """Make the servers known to incident handling. Entries are only
        ever added or updated: an incident open on a server that has just
        stopped being watched still needs its details."""
        by_id = {**self.incidents.servers, **{s.server_id: s for s in servers}}
        self.incidents.servers = by_id
        if self.responder is not None:
            self.responder.servers = by_id

    def _start_loop(self, server: MonitoredServer, offset: float) -> None:
        self._loops[server.server_id] = asyncio.create_task(
            self._server_loop(server, offset), name=f"monitor-{server.server_id}"
        )

    async def _stop_loop(self, server_id: str) -> None:
        task = self._loops.pop(server_id, None)
        if task is None:
            return
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass

    async def refresh_servers(self, registered: list[dict]) -> dict[str, list[str]]:
        """Bring the watched servers in line with the Gateway's current list:
        start watching newly marked servers, stop watching unmarked ones,
        and restart a server's loop when its settings changed."""
        wanted = self._select(registered, warn=False)
        current = {s.server_id: s for s in self.servers}
        new = {s.server_id: s for s in wanted}
        removed = sorted(set(current) - set(new))
        added = sorted(set(new) - set(current))
        changed = sorted(
            sid for sid in set(new) & set(current) if _signature(new[sid]) != _signature(current[sid])
        )
        for server_id in removed + changed:
            await self._stop_loop(server_id)
        self.servers = wanted
        self._publish(wanted)
        for index, server_id in enumerate(added + changed):
            self._start_loop(new[server_id], index * _STAGGER_SECONDS)
        if added or removed or changed:
            logger.info("monitor_servers_changed", added=added, removed=removed, changed=changed)
        await self._close_unwatched()
        return {"added": added, "removed": removed, "changed": changed}

    async def _close_unwatched(self) -> None:
        """See `IncidentManager.close_unwatched`. A convenience: failing here
        must never stop monitoring."""
        try:
            await self.incidents.close_unwatched({s.server_id for s in self.servers})
        except Exception as exc:  # noqa: BLE001
            logger.warning("close_unwatched_failed", error_type=type(exc).__name__, error=str(exc))

    def _job(self, job_id: str, target: str | None = None):
        return self.jobs.run(job_id, target) if self.jobs is not None else unrecorded()

    async def _refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(self._settings.monitor_refresh_seconds)
            try:
                async with self._job("watchlist_refresh") as run:
                    changes = await self.refresh_servers(await self._tools.list_servers())
                    parts = [f"{what}: {', '.join(ids)}" for what, ids in changes.items() if ids]
                    run.detail = "; ".join(parts) if parts else "No change"
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — keep watching the current list
                logger.warning(
                    "monitor_refresh_failed", error_type=type(exc).__name__, error=str(exc)
                )

    async def _server_loop(self, server: MonitoredServer, offset: float) -> None:
        await asyncio.sleep(offset)
        while True:
            try:
                await self.run_cycle(server)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — one bad cycle must never end the loop
                logger.warning(
                    "monitor_cycle_failed",
                    server_id=server.server_id,
                    error_type=type(exc).__name__,
                    error=str(exc),
                    exc_info=True,
                )
            await asyncio.sleep(server.interval_seconds)

    async def run_cycle(self, server: MonitoredServer) -> Detection:
        state = self._states.setdefault(server.server_id, _ServerState(history=ServerHistory()))
        state.cycles += 1
        include_slow = state.cycles % SLOW_CHECK_EVERY == 1
        snapshot = await self._prober.probe(server, include_slow_checks=include_slow)
        if snapshot.backups is not None:
            self.latest_backups[server.server_id] = (snapshot.taken_at, snapshot.backups)
        baselines = await self._baselines_for(server) if snapshot.reachable else {}
        detection = detect(
            snapshot, state.history, baselines=baselines, thresholds=self._thresholds
        )
        capacity_every = max(1, _CAPACITY_CHECK_SECONDS // max(server.interval_seconds, 1))
        if snapshot.reachable and snapshot.health.ok and state.cycles % capacity_every == 1 % capacity_every:
            detection = await self._with_capacity(server, detection, snapshot.taken_at)
        await self._tools.add_metric_samples(
            [
                MetricSample(
                    server_id=server.server_id, metric=metric, value=value, ts=snapshot.taken_at
                )
                for metric, value in detection.metrics.items()
            ]
        )
        logger.info(
            "monitor_cycle",
            server_id=server.server_id,
            cycle=state.cycles,
            reachable=snapshot.reachable,
            signals=[s.kind.value for s in detection.signals],
            metrics=detection.metrics,
        )
        opened = await self.incidents.process(server, detection)
        if self.responder is not None:
            for incident in opened:
                self.responder.submit(incident, server)
            if detection.signals:
                await self._reconsider_escalated(server)
        if snapshot.reachable and snapshot.health.ok:
            await self._maintenance_step(server, first_cycle=state.cycles == 1)
        return detection

    async def _maintenance_step(self, server: MonitoredServer, *, first_cycle: bool) -> None:
        """The daily review when it's due (and at startup, if the last one is
        over a day old), then (only in "auto" maintenance mode) one step of
        in-window maintenance. In "propose" mode the review only suggests;
        DBAs schedule it from chat. Never lets a maintenance problem disturb
        the monitoring cycle."""
        try:
            now = dt.datetime.now(dt.UTC)
            due = (first_cycle and await self._review_is_stale(server, now)) or (
                now.hour == self._settings.maintenance_review_hour_utc
                and self._last_review.get(server.server_id) != now.date()
            )
            if due:
                await self.review_maintenance(server)
            if not self.maintenance.proposing:
                await self.maintenance.run_window(server, now)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "maintenance_step_failed",
                server_id=server.server_id,
                error_type=type(exc).__name__,
                error=str(exc),
            )

    async def last_reviewed(self, server: MonitoredServer) -> dt.datetime | None:
        """When this server's maintenance review last succeeded, from the
        Gateway's job history; None if never, or unknown."""
        try:
            return await self._tools.last_job_success("maintenance_review", server.server_id)
        except Exception as exc:  # noqa: BLE001 — unknown counts as never
            logger.warning("last_review_unknown", server_id=server.server_id, error=str(exc))
            return None

    async def _review_is_stale(self, server: MonitoredServer, now: dt.datetime) -> bool:
        """True unless a review of this server succeeded within
        _REVIEW_CATCH_UP_AFTER."""
        last = await self.last_reviewed(server)
        if last is None or now - last > _REVIEW_CATCH_UP_AFTER:
            return True
        self._last_review[server.server_id] = last.date()
        logger.info("maintenance_review_skipped_at_start", server_id=server.server_id, last=last.isoformat())
        return False

    async def current_maintenance(self, server: MonitoredServer) -> tuple[IncidentView | None, dt.datetime]:
        """The server's open maintenance task as of a review a few minutes old
        at most (run now if the last one is older, or unknown), and when that
        review ran. For a DBA asking in chat what a server needs."""
        now = dt.datetime.now(dt.UTC)
        reviewed = await self.last_reviewed(server)
        if reviewed is None or now - reviewed > _REVIEW_FRESH_FOR:
            await self.review_maintenance(server)
            reviewed = now
        return await self.maintenance.open_task(server.server_id), reviewed

    async def review_maintenance(self, server: MonitoredServer):
        self._last_review[server.server_id] = dt.datetime.now(dt.UTC).date()
        async with self._job("maintenance_review", server.server_id) as run:
            registered = await self._tools.list_servers()
            entry: dict = next((s for s in registered if s.get("id") == server.server_id), {})
            databases = [
                d
                for d in ((entry.get("catalog") or {}).get("databases") or [])
                if str(d).lower() not in server.excluded_databases
            ]
            task = await self.maintenance.review(server, databases)
            items = len(((getattr(task, "evidence", None) or {}).get("items")) or [])
            run.detail = f"{len(databases)} database(s) reviewed; " + (
                f"{items} item(s) in the maintenance plan" if task else "nothing due"
            )
            return task

    async def post_weekly_review(self) -> None:
        """The scheduled weekly review (agent.autonomy.review)."""
        async with self._job("weekly_review") as run:
            try:
                text = await weekly_review(self._tools, monitor=self, llm=self.review_llm())
            except Exception as exc:  # noqa: BLE001 — a missed review is logged, never fatal
                logger.warning("weekly_review_failed", error_type=type(exc).__name__, error=str(exc))
                run.status, run.detail = "failed", f"Couldn't build the review ({type(exc).__name__})"
                return
            await self.incidents.post(text)
            run.detail = "Posted to the incident channel"
            logger.info("weekly_review_posted")

    def review_llm(self):
        registry = getattr(self._orchestrator, "_llm_registry", None)
        if registry is None:
            return None
        return registry.resilient_for_conversation(provider=None, model=None, notices=[])

    async def handle_incident_approval(self, incident, **decision):
        """A DBA's click on a card the monitor posted: a maintenance item or
        an incident's remediation."""
        if incident.kind == MAINTENANCE_KIND:
            server = next((s for s in self.servers if s.server_id == incident.server_id), None)
            return await self.maintenance.handle_approval(incident, server, **decision)
        return await self.responder.handle_approval(incident, **decision)

    async def _with_capacity(self, server: MonitoredServer, detection: Detection, taken_at) -> Detection:
        """Read storage, record each database's size, and add a capacity
        signal (see agent.autonomy.capacity) when growth or limits say so."""
        result = await self._prober.call(server, STORAGE_TOOL, reason="Numi capacity check")
        if not result.ok:
            return detection
        storage = parse_storage(server.platform, result.rows)
        if server.excluded_databases:
            storage = StorageSnapshot(
                db_sizes_mb={
                    db: mb
                    for db, mb in storage.db_sizes_mb.items()
                    if db.lower() not in server.excluded_databases
                },
                limited_files=[
                    f
                    for f in storage.limited_files
                    if str(f.get("database", "")).lower() not in server.excluded_databases
                ],
            )
        await self._tools.add_metric_samples(
            [
                MetricSample(
                    server_id=server.server_id, metric=f"{DB_SIZE_METRIC}{db}", value=mb, ts=taken_at
                )
                for db, mb in storage.db_sizes_mb.items()
            ]
        )
        trends = {
            db: await self._tools.metric_trend(server.server_id, f"{DB_SIZE_METRIC}{db}")
            for db in storage.db_sizes_mb
        }
        signal = capacity_signal(server, storage, trends)
        metrics = {**detection.metrics, "total_size_mb": round(sum(storage.db_sizes_mb.values()), 1)}
        return Detection(
            signals=[*detection.signals, *([signal] if signal else [])],
            evaluated=detection.evaluated | {SignalKind.CAPACITY_RISK},
            metrics=metrics,
        )

    async def _reconsider_escalated(self, server: MonitoredServer) -> None:
        """See `IncidentResponder.reconsider`: an escalated incident Numi
        never acted on, whose fresh evidence now allows a safe action."""
        if self.responder is None:
            return
        for incident in await self._tools.list_incidents(
            open_only=True, server_id=server.server_id, limit=100
        ):
            if incident.state == IncidentState.ESCALATED:
                await self.responder.reconsider(incident, server)

    async def incident_for_approval(self, approval_id: str):
        """The open incident waiting on this approval, if any — how a DBA's
        click on an incident's card finds its way back here (by approval
        id, which survives restarts of every service, unlike Slack thread
        bookkeeping)."""
        if self.responder is None or not approval_id:
            return None
        matches = await self._tools.list_incidents(approval_id=approval_id, limit=1)
        return matches[0] if matches else None

    async def incident_for_thread(self, thread_ts: str):
        """The incident whose Slack thread this is, if any — so a DBA's reply
        in an incident thread ("terminate the blocking session") arrives
        with the incident's context. Stateless: incidents store their
        thread's ts, so this survives restarts of every service."""
        if not thread_ts:
            return None
        matches = await self._tools.list_incidents(slack_thread_ts=thread_ts, limit=1)
        return matches[0] if matches else None

    async def _resume_open_incidents(self) -> None:
        """After a restart: pick up every open incident that was never
        investigated, or whose investigation the restart interrupted.
        (Investigations only read, so re-running one is always safe.)"""
        if self.responder is None:
            return
        by_id = {s.server_id: s for s in self.servers}
        try:
            open_incidents = await self._tools.list_incidents(open_only=True, limit=200)
        except Exception as exc:  # noqa: BLE001
            logger.warning("monitor_resume_failed", error_type=type(exc).__name__, error=str(exc))
            return
        resumed = []
        for incident in open_incidents:
            server = by_id.get(incident.server_id or "")
            if server is not None and incident.state in RESUMABLE_STATES:
                if self.responder.submit(incident, server) is not None:
                    resumed.append(incident.incident_id)
        if resumed:
            logger.info("monitor_resumed_incidents", incident_ids=resumed)

    async def _baselines_for(self, server: MonitoredServer) -> dict[str, MetricBaseline]:
        now = dt.datetime.now(dt.UTC)
        out: dict[str, MetricBaseline] = {}
        for metric in _BASELINE_METRICS:
            key = (server.server_id, metric)
            cached = self._baselines.get(key)
            if cached is None or now - cached[0] > _BASELINE_TTL:
                baseline = await self._tools.metric_baseline(server.server_id, metric)
                if baseline is None:
                    continue
                cached = (now, baseline)
                self._baselines[key] = cached
            out[metric] = cached[1]
        return out

    async def _housekeeping(self) -> None:
        while True:
            async with self._job("metrics_housekeeping") as run:
                deleted = await self._tools.prune_metric_samples(older_than_days=_SAMPLE_RETENTION_DAYS)
                if deleted is None:
                    run.status, run.detail = "failed", "The Gateway didn't confirm the clean-up"
                else:
                    run.detail = f"Removed {deleted} sample(s) older than {_SAMPLE_RETENTION_DAYS} days"
            await asyncio.sleep(24 * 3600)
