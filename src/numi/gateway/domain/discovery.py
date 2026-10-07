"""Discovery orchestration (Gateway side).

Asks the Execution Service to crawl each registered server and stores the
resulting catalog. Triggered on Gateway startup (best-effort background),
by `POST /v1/catalog/refresh` (DBA_MANAGER), and lazily the first time a
server with no catalog is targeted by a read-only operation.
"""

from __future__ import annotations

import asyncio
import datetime as dt

import httpx

from numi.common.config import Settings
from numi.common.models.catalog import ServerCatalog
from numi.common.models.execution import DiscoveryRequest
from numi.common.observability import get_logger
from numi.gateway.domain.catalog import CatalogStore
from numi.gateway.domain.servers import ServerRegistry
from numi.gateway.infrastructure.execution_client import ExecutionClient

logger = get_logger(__name__)

# Background catalog refreshes in flight, keyed by server id (see
# `DiscoveryOrchestrator.ensure_fresh`). Module-level rather than on the
# instance because a DiscoveryOrchestrator is constructed per request, and
# the dedup has to hold across requests; holding the task here is also the
# strong reference that keeps it alive until it finishes.
_BACKGROUND_REFRESHES: dict[str, asyncio.Task] = {}


def clean_discovery_error(exc: Exception) -> str:
    """Map a discovery failure to a short, DBA-facing message.

    The DBA never sees a stack trace or raw exception text (same invariant
    already enforced for `ToolCallResponse` denials, adapter `FAILED`
    messages, and the Agent's own timeout/self-correction messaging — see
    `ExecutionService.execute`'s `except Exception` branch for the
    established style: log the real exception, return a clean fallback).
    An `httpx.HTTPStatusError`'s own `__str__` bakes in the raw request URL
    and an MDN documentation link, which must never reach a channel.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return f"execution service returned an error (status {exc.response.status_code})"
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return "could not reach the execution service"
    if isinstance(exc, (httpx.ReadTimeout, httpx.TimeoutException)):
        return "discovery timed out"
    return f"discovery failed ({type(exc).__name__})"


class DiscoveryOrchestrator:
    def __init__(
        self,
        *,
        registry: ServerRegistry,
        catalog_store: CatalogStore,
        execution_client: ExecutionClient,
        settings: Settings,
    ):
        self._registry = registry
        self._store = catalog_store
        self._execution = execution_client
        self._settings = settings

    async def refresh_server(self, server_id: str) -> ServerCatalog:
        server = self._registry.by_id(server_id)
        if server is None:
            raise LookupError(f"No registered server '{server_id}'.")
        catalog = await self._execution.discover(
            DiscoveryRequest(
                server_id=server.id,
                platform=server.platform,
                max_objects_per_database=self._settings.discovery_max_objects_per_database,
            )
        )
        await self._store.put(catalog)
        logger.info(
            "catalog_refreshed",
            server_id=server_id,
            databases=len(catalog.databases),
            warnings=len(catalog.warnings),
        )
        # A login that can read user data is a real, actionable security
        # finding, not a routine discovery detail — it gets its own
        # WARNING-level record so it shows up in log-based alerting without
        # anyone having to read a catalog. The DBA-facing copy of the same
        # finding goes out through `/catalog <server>`; both render
        # `warning_text()` so they can never disagree.
        finding = catalog.least_privilege
        if finding is not None and finding.warning_text():
            logger.warning(
                "least_privilege_violation",
                server_id=server_id,
                login=finding.login,
                granted_object_count=finding.granted_object_count,
                count_is_lower_bound=finding.count_is_lower_bound,
                scope=finding.scope_note,
            )
        return catalog

    async def refresh_all(self) -> dict[str, str]:
        results: dict[str, str] = {}
        for server in self._registry.all():
            if server.status != "active":
                continue
            try:
                cat = await self.refresh_server(server.id)
                if not cat.databases and cat.warnings:
                    # An unreachable server's crawl comes back as zero
                    # databases plus a warning, not an exception — verified
                    # live, it used to be listed as "ok (0 databases)".
                    results[server.id] = f"failed: {cat.warnings[0]}"
                else:
                    results[server.id] = f"ok ({len(cat.databases)} databases)"
            except Exception as exc:  # noqa: BLE001 — one bad server never blocks the rest
                results[server.id] = f"failed: {clean_discovery_error(exc)}"
                # Real exception goes to the log only — never to the DBA
                # (matches ExecutionService.execute's precedent).
                logger.warning(
                    "catalog_refresh_failed",
                    server_id=server.id,
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
        return results

    async def ensure_fresh(self, server_id: str) -> None:
        """Make sure `server_id` has a catalog, and keep it fresh.

        - **Missing** (never discovered): discovered synchronously — target
          validation needs *some* catalog to check a database/object against.
        - **Stale** (older than `discovery_refresh_minutes`): the existing
          catalog is used as-is for this call, and a refresh runs in the
          background — at most one per server at a time.

        Stale-while-revalidate rather than the old synchronous re-crawl,
        because of a live finding: kika-prod (a remote managed Postgres)
        takes ~27s to re-crawl, and re-crawling synchronously on every
        hour-old catalog pushed the first tool call after any idle hour past
        the Agent's 15s submit timeout — a perfectly healthy health check
        failed, and the DBA was told the database "may be under heavy load".
        An hour-old catalog was already what every call inside the refresh
        window validated against, so serving it for one more call while the
        refresh runs changes nothing about what validation can trust."""
        existing = await self._store.get(server_id)
        if existing is None or existing.discovered_at is None:
            try:
                await self.refresh_server(server_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "lazy_discovery_failed",
                    server_id=server_id,
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
            return
        age = dt.datetime.now(dt.UTC) - existing.discovered_at.replace(
            tzinfo=existing.discovered_at.tzinfo or dt.UTC
        )
        if age < dt.timedelta(minutes=self._settings.discovery_refresh_minutes):
            return
        self._refresh_in_background(server_id)

    async def refresh_soon(self, server_id: str, *, older_than: dt.timedelta) -> None:
        """Re-crawl in the background if the catalog is older than
        `older_than`, so a state it reports (a database offline) is
        re-checked soon instead of trusted for the whole refresh window."""
        existing = await self._store.get(server_id)
        if existing is None or existing.discovered_at is None:
            return
        seen = existing.discovered_at.replace(tzinfo=existing.discovered_at.tzinfo or dt.UTC)
        if dt.datetime.now(dt.UTC) - seen > older_than:
            self._refresh_in_background(server_id)

    def _refresh_in_background(self, server_id: str) -> None:
        in_flight = _BACKGROUND_REFRESHES.get(server_id)
        if in_flight is not None and not in_flight.done():
            return
        task = asyncio.create_task(self._background_refresh(server_id))
        _BACKGROUND_REFRESHES[server_id] = task

        def _forget(done: asyncio.Task, sid: str = server_id) -> None:
            if _BACKGROUND_REFRESHES.get(sid) is done:
                del _BACKGROUND_REFRESHES[sid]

        task.add_done_callback(_forget)

    async def _background_refresh(self, server_id: str) -> None:
        try:
            await self.refresh_server(server_id)
        except Exception as exc:  # noqa: BLE001 — the stale catalog stays in place
            logger.warning(
                "background_discovery_failed",
                server_id=server_id,
                error_type=type(exc).__name__,
                error=str(exc),
            )
