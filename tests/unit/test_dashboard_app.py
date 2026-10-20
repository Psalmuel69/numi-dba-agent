"""§10 operational dashboard: the dashboard service. Read-only, local with
no login by default, behind a username and password when published beyond
this machine: it serves one page and proxies Gateway reads with its own
token audience, and it must never become a way to change anything."""

from __future__ import annotations

import base64
import re
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from numi.common.service_auth import DASHBOARD_AUDIENCE, ServiceTokenVerifier
from numi.dashboard.app import STATIC_DIR, create_app
from tests.stack import test_settings as build_test_settings

_INCIDENT = "inc_01M41M5S33MXFRH77GAVY8XZY2"
_INVESTIGATION = "inv_01M41M5S33MXFRH77GAVY8XZY3"


def _client(handler, **settings_overrides):
    settings = build_test_settings(**settings_overrides)
    app = create_app(settings, gateway_transport=httpx.MockTransport(handler))
    return TestClient(app, base_url="http://localhost:8004"), settings


def _basic(username: str, password: str) -> dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()}


def test_with_a_login_set_every_page_and_read_needs_it_but_health_does_not():
    client, _ = _client(
        lambda request: httpx.Response(200, json={}),
        dashboard_username="dba-team",
        dashboard_password="a-long-password",
        dashboard_allowed_hosts="localhost,192.0.2.10",
    )
    with client:
        for path in ("/", "/api/overview", "/static/app.js"):
            refused = client.get(path)
            assert refused.status_code == 401, path
            assert refused.headers["www-authenticate"].startswith('Basic realm="Numi dashboard"')
            assert refused.headers["x-frame-options"] == "DENY"
            # Cancelled or never shown, the sign-in box leaves a message, not a blank page.
            if path.startswith("/api/"):
                assert refused.json() == {"error": "Sign-in required."}
            else:
                assert "Sign-in required" in refused.text
            assert client.get(path, headers=_basic("dba-team", "wrong-password")).status_code == 401
            assert client.get(path, headers=_basic("someone", "a-long-password")).status_code == 401
        assert client.get("/api/overview", headers=_basic("dba-team", "a-long-password")).status_code == 200
        # By the server's address too, and health stays open for Docker.
        assert client.get(
            "/", headers={**_basic("dba-team", "a-long-password"), "host": "192.0.2.10:8004"}
        ).status_code == 200
        assert client.get("/health").status_code == 200


def test_the_page_and_its_api_carry_strict_security_headers():
    client, _ = _client(lambda request: httpx.Response(200, json={"summary": {}}))
    with client:
        page = client.get("/")
        api = client.get("/api/overview")
    assert page.status_code == 200 and "<title>Numi Operations</title>" in page.text
    csp = page.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert page.headers["x-content-type-options"] == "nosniff"
    assert page.headers["x-frame-options"] == "DENY"
    assert api.headers["cache-control"] == "no-store"


def test_reads_go_to_the_gateway_with_a_dashboard_only_token():
    seen = []

    def gateway(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"incident_id": _INCIDENT})

    client, settings = _client(gateway)
    with client:
        assert client.get("/api/overview").status_code == 200
        assert client.get(f"/api/incidents/{_INCIDENT}").json() == {"incident_id": _INCIDENT}
    assert [r.url.path for r in seen] == ["/v1/dashboard/overview", f"/v1/dashboard/incidents/{_INCIDENT}"]
    assert all(r.method == "GET" for r in seen)
    verifier = ServiceTokenVerifier(settings.service_jwt_secret, settings.service_jwt_issuer)
    identity = verifier.verify(seen[0].headers["X-Service-Token"], expected_audience=DASHBOARD_AUDIENCE)
    assert identity.service_name == "dashboard"


def test_a_malformed_incident_id_never_reaches_the_gateway():
    seen = []
    client, _ = _client(lambda request: seen.append(request) or httpx.Response(200, json={}))
    with client:
        for bad in ("nope", "inc_..%2F..%2Fv1%2Ftool-calls", "inc_x;drop"):
            assert client.get(f"/api/incidents/{bad}").status_code == 404
    assert seen == []


def test_a_gateway_outage_is_a_clear_error_not_a_crash():
    def down(request):
        raise httpx.ConnectError("refused")

    client, _ = _client(down)
    with client:
        response = client.get("/api/overview")
    assert response.status_code == 502
    assert response.json() == {"error": "The Gateway didn't answer."}


def test_any_host_but_localhost_is_refused():
    """No login, so a site pointing its own name at 127.0.0.1 (DNS
    rebinding) must not be able to read the page."""
    client, _ = _client(lambda request: httpx.Response(200, json={}))
    with client:
        assert client.get("/api/overview", headers={"host": "attacker.example"}).status_code == 400
        assert client.get("/health", headers={"host": "127.0.0.1:8004"}).status_code == 200


def test_through_an_ssh_tunnel_on_any_local_port_it_opens_with_no_login():
    """ssh -L <port>:127.0.0.1:8004 <server>: the browser asks for
    localhost:<port>, which the default settings answer, with no login
    (SSH already authenticated the person)."""
    client, _ = _client(lambda request: httpx.Response(200, json={}))
    with client:
        for host in ("localhost:8004", "localhost:9004", "127.0.0.1:18004"):
            assert client.get("/", headers={"host": host}).status_code == 200, host
            assert client.get("/api/overview", headers={"host": host}).status_code == 200, host


def test_there_is_no_way_to_change_anything():
    client, _ = _client(lambda request: httpx.Response(200, json={}))
    with client:
        for path in ("/api/overview", f"/api/incidents/{_INCIDENT}"):
            for method in ("post", "put", "patch", "delete"):
                assert getattr(client, method)(path).status_code == 405
    routes = {
        (method, route.path)
        for route in client.app.routes
        for method in getattr(route, "methods", None) or ()
    }
    assert {m for m, _ in routes} <= {"GET", "HEAD"}


@pytest.mark.parametrize("name", ["index.html", "app.js", "app.css"])
def test_the_page_loads_nothing_from_elsewhere_and_never_injects_html(name):
    text = (Path(STATIC_DIR) / name).read_text(encoding="utf-8")
    assert not re.search(r"https?://(?!www\.w3\.org/2000/svg)", text), "external URL in " + name
    if name == "app.js":
        assert "innerHTML" not in text and "insertAdjacentHTML" not in text and "eval(" not in text


def test_only_allow_listed_reads_reach_the_gateway_with_their_filters():
    seen = []

    def gateway(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    client, _ = _client(gateway)
    with client:
        assert client.get("/api/audit?risk=HIGH&environment=production&page=2").status_code == 200
        assert client.get("/api/audit/facets").status_code == 200
        assert client.get("/api/metrics?metric=connections&hours=24").status_code == 200
        assert client.get("/api/report-card?days=30&environment=development").status_code == 200
        assert client.get("/api/incident-spans?hours=24").status_code == 200
        assert client.get("/api/jobs?hours=24").status_code == 200
        assert client.get("/api/jobs/daily_report/runs?limit=50").status_code == 200
        assert client.get("/api/investigations?source=chat&hours=168&page=2").status_code == 200
        assert client.get(f"/api/investigations/{_INVESTIGATION}").status_code == 200
        for bad in ("/api/investigations/inv_x", "/api/investigations/x%2F..%2F..%2Ftool-calls"):
            assert client.get(bad).status_code == 404
        for bad in ("/api/jobs/Daily-Report/runs", "/api/jobs/x%2F..%2F..%2Ftool-calls/runs"):
            assert client.get(bad).status_code == 404
        for path in ("/api/tool-calls", "/api/approvals%2F..%2F..%2Ftool-calls", "/api/incidents/x"):
            assert client.get(path).status_code == 404
    assert [str(r.url).split("/v1/dashboard/", 1)[1] for r in seen] == [
        "audit?risk=HIGH&environment=production&page=2",
        "audit/facets",
        "metrics?metric=connections&hours=24",
        "report-card?days=30&environment=development",
        "incident-spans?hours=24",
        "jobs?hours=24",
        "jobs/daily_report/runs?limit=50",
        "investigations?source=chat&hours=168&page=2",
        f"investigations/{_INVESTIGATION}",
    ]


def test_an_invalid_filter_comes_back_as_a_422_the_page_can_show():
    client, _ = _client(lambda request: httpx.Response(422, json={"detail": [{"msg": "bad risk"}]}))
    with client:
        response = client.get("/api/audit?risk=nope")
    assert response.status_code == 422
    assert response.json()["error"] == "That filter isn't valid."


def test_the_csv_export_streams_through_as_a_download():
    def gateway(request):
        assert request.url.path == "/v1/dashboard/audit/export.csv"
        return httpx.Response(
            200,
            content=b"at,user\n2026-10-04T00:00:00+00:00,Numi\n",
            headers={
                "content-type": "text/csv",
                "content-disposition": 'attachment; filename="numi-audit.csv"',
            },
        )

    client, _ = _client(gateway)
    with client:
        response = client.get("/api/audit/export.csv?outcome=executed")
    assert response.status_code == 200
    assert response.headers["content-disposition"] == 'attachment; filename="numi-audit.csv"'
    assert response.text.startswith("at,user")


def test_playbooks_are_served_locally():
    seen = []
    client, _ = _client(lambda request: seen.append(request) or httpx.Response(200, json={}))
    with client:
        playbooks = client.get("/api/playbooks").json()["playbooks"]
    assert seen == []
    assert any(p["playbook_id"] == "slow_queries" and p["steps"] for p in playbooks)


def test_the_dashboard_does_not_show_which_ai_numi_uses():
    """Removed at the user's request: no AI provider, model or fallback
    anywhere on the dashboard, and no endpoint that reports them."""
    client, _ = _client(lambda request: httpx.Response(200, json={}))
    with client:
        assert client.get("/api/meta").status_code == 404
        page = client.get("/").text
    script = (Path(STATIC_DIR) / "app.js").read_text(encoding="utf-8")
    assert 'id="ai"' not in page
    assert '"meta"' not in script and "fallback ${" not in script


def test_the_page_and_its_files_are_revalidated_so_a_deploy_shows_up():
    client, _ = _client(lambda request: httpx.Response(200, json={}))
    with client:
        assert client.get("/").headers["cache-control"] == "no-cache"
        assert client.get("/static/app.js").headers["cache-control"] == "no-cache"
        assert client.get("/api/overview").headers["cache-control"] == "no-store"
