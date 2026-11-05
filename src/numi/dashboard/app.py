"""The operational dashboard (§10): read-only pages showing what Numi is
monitoring, investigating, executing, waiting on approval for and
escalating, plus the audit trail.

Local by default: docker-compose publishes it on 127.0.0.1:8004, with no
login. Published beyond this machine (DASHBOARD_BIND_ADDRESS), it requires a
username and password (HTTP Basic auth), and the service refuses to start
without them. Either way it refuses any Host header not in
DASHBOARD_ALLOWED_HOSTS (a malicious site pointing its own name at this
machine can't read it). It reads
through the Gateway's /v1/dashboard routes with its own token audience,
which opens nothing else on the Gateway, and only for an allow-list of
paths; it has no write routes of its own. Approving stays in Slack, where
the approver is verified.
"""

from __future__ import annotations

import base64
import contextlib
import re
import secrets
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from numi.common.config import Settings, get_settings
from numi.common.service_auth import DASHBOARD_AUDIENCE, ServiceTokenIssuer

STATIC_DIR = Path(__file__).parent / "static"
_INCIDENT_ID = re.compile(r"^inc_[0-9A-Za-z]{10,40}$")
_AUDIT_ID = re.compile(r"^aud_[0-9A-Za-z]{10,40}$")
# A Numi job's id, or a maintenance schedule's (msch_...).
_JOB_ID = re.compile(r"^(?:[a-z][a-z0-9_]{0,63}|msch_[0-9A-Za-z]{10,40})$")
_INVESTIGATION_ID = re.compile(r"^inv_[0-9A-Za-z]{10,40}$")
# Gateway reads the page may make, by name. Query strings are passed through
# and validated by the Gateway.
_READS = (
    "overview",
    "metrics",
    "incident-timeline",
    "incidents",
    "servers",
    "approvals",
    "audit",
    "audit/facets",
    "audit/integrity",
    "search",
    "policies",
    "report-card",
    "incident-spans",
    "jobs",
    "investigations",
)
_SIGN_IN_PAGE = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Sign-in required · Numi</title></head>
<body>
<h1>Sign-in required</h1>
<p>This dashboard asks for a username and password. Reload the page to sign in.</p>
<p>No sign-in box? Open it in Chrome, Edge or Firefox: some embedded browsers can't show one.</p>
</body>
</html>
"""
_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


def create_app(
    settings: Settings | None = None, *, gateway_transport: httpx.AsyncBaseTransport | None = None
) -> FastAPI:
    if settings is None:  # started by uvicorn --factory; tests pass their own
        settings = get_settings()
        settings.validate_startup(dashboard=True, token_audiences=(DASHBOARD_AUDIENCE,))
    issuer = ServiceTokenIssuer(settings.service_token_secret, settings.service_jwt_issuer)
    gateway = httpx.AsyncClient(base_url=settings.gateway_base_url, transport=gateway_transport, timeout=30.0)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        yield
        await gateway.aclose()

    app = FastAPI(title="Numi dashboard", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=[h.strip() for h in settings.dashboard_allowed_hosts.split(",") if h.strip()],
    )

    if settings.dashboard_login_required():
        expected = "Basic " + base64.b64encode(
            f"{settings.dashboard_username}:{settings.dashboard_password}".encode()
        ).decode()

        @app.middleware("http")
        async def require_login(request, call_next):
            # /health stays open for Docker's and the deploy's checks.
            given = request.headers.get("authorization", "").encode()
            if request.url.path == "/health" or secrets.compare_digest(given, expected.encode()):
                return await call_next(request)
            challenge = {"WWW-Authenticate": 'Basic realm="Numi dashboard", charset="UTF-8"'}
            # What shows when the sign-in box is cancelled, or never appears.
            if request.url.path.startswith("/api/"):
                return JSONResponse({"error": "Sign-in required."}, status_code=401, headers=challenge)
            return Response(_SIGN_IN_PAGE, status_code=401, headers=challenge, media_type="text/html")

    @app.middleware("http")
    async def security_headers(request, call_next):
        response = await call_next(request)
        for name, value in _SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        else:
            # The page and its script are revalidated on every load, so a
            # deployed change shows up without a hard refresh.
            response.headers["Cache-Control"] = "no-cache"
        return response

    def _headers() -> dict[str, str]:
        return {"X-Service-Token": issuer.issue(service_name="dashboard", audience=DASHBOARD_AUDIENCE)}

    async def read(path: str, query: str = "") -> JSONResponse:
        url = f"/v1/dashboard/{path}" + (f"?{query}" if query else "")
        try:
            response = await gateway.get(url, headers=_headers())
        except httpx.HTTPError:
            return JSONResponse({"error": "The Gateway didn't answer."}, status_code=502)
        if response.status_code == 404:
            raise HTTPException(status_code=404, detail="Not found.")
        if response.status_code == 422:
            return JSONResponse(
                {"error": "That filter isn't valid.", "detail": response.json()}, status_code=422
            )
        if response.status_code != 200:
            return JSONResponse({"error": f"The Gateway answered {response.status_code}."}, status_code=502)
        return JSONResponse(response.json())

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", media_type="text/html")

    @app.get("/api/playbooks")
    async def playbooks() -> dict:
        from numi.agent.playbooks.library import PLAYBOOKS

        return {
            "playbooks": [
                {
                    "playbook_id": p.playbook_id,
                    "name": p.name,
                    "description": p.description,
                    "triggers": list(p.triggers),
                    "steps": [{"tool_id": s.tool_id, "purpose": s.purpose} for s in p.steps],
                }
                for p in PLAYBOOKS
            ]
        }

    @app.get("/api/audit/export.csv")
    async def audit_export(request: Request):
        url = "/v1/dashboard/audit/export.csv" + (f"?{request.url.query}" if request.url.query else "")
        upstream = gateway.build_request("GET", url, headers=_headers())
        try:
            response = await gateway.send(upstream, stream=True)
        except httpx.HTTPError:
            return JSONResponse({"error": "The Gateway didn't answer."}, status_code=502)
        if response.status_code != 200:
            await response.aclose()
            return JSONResponse({"error": f"The Gateway answered {response.status_code}."}, status_code=502)
        async def body() -> AsyncIterator[bytes]:
            try:
                async for chunk in response.aiter_bytes():
                    yield chunk
            finally:
                await response.aclose()

        return StreamingResponse(
            body(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": response.headers.get("content-disposition", "attachment")},
        )

    @app.get("/api/incidents/{incident_id}")
    async def incident(incident_id: str) -> JSONResponse:
        if not _INCIDENT_ID.match(incident_id):
            raise HTTPException(status_code=404, detail="Not found.")
        return await read(f"incidents/{incident_id}")

    @app.get("/api/investigations/{investigation_id}")
    async def investigation(investigation_id: str) -> JSONResponse:
        if not _INVESTIGATION_ID.match(investigation_id):
            raise HTTPException(status_code=404, detail="Not found.")
        return await read(f"investigations/{investigation_id}")

    @app.get("/api/jobs/{job_id}/runs")
    async def job_runs(job_id: str, request: Request) -> JSONResponse:
        if not _JOB_ID.match(job_id):
            raise HTTPException(status_code=404, detail="Not found.")
        return await read(f"jobs/{job_id}/runs", request.url.query)

    @app.get("/api/audit/{audit_event_id}")
    async def audit_event(audit_event_id: str, request: Request) -> JSONResponse:
        if audit_event_id in ("facets", "integrity"):
            return await read(f"audit/{audit_event_id}", request.url.query)
        if not _AUDIT_ID.match(audit_event_id):
            raise HTTPException(status_code=404, detail="Not found.")
        return await read(f"audit/{audit_event_id}")

    @app.get("/api/{name}")
    async def gateway_read(name: str, request: Request) -> JSONResponse:
        if name not in _READS:
            raise HTTPException(status_code=404, detail="Not found.")
        return await read(name, request.url.query)

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app

