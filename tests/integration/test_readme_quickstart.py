"""The README quick start, as a new user runs it: no AI key (the offline
planner), the example server list, the /dev/chat example. Through the full
stack (channels -> agent -> gateway -> execution, canned engine)."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi.testclient import TestClient

from tests.integration.test_channels_api import _build_full_stack, _settings


def _chat(client, message: str) -> dict:
    return client.post("/dev/chat", json={"user": "dba_l2@example.com", "message": message}).json()


def _readme_example() -> str:
    readme = Path("README.md").read_text(encoding="utf-8")
    match = re.search(r'"message": "([^"]+)"', readme)
    assert match, "the README's /dev/chat example moved"
    return match.group(1)


def test_the_readme_chat_example_works_on_a_fresh_install():
    _, channels_app = _build_full_stack(_settings(servers_config_path="config/servers.example.yaml"))
    with TestClient(channels_app) as client:
        reply = _chat(client, _readme_example())
    assert reply["status"] == "ok", reply
    assert reply["text"].startswith("Summary:")


def test_naming_a_server_answers_which_server_did_you_mean():
    _, channels_app = _build_full_stack(_settings(servers_config_path="config/servers.example.yaml"))
    with TestClient(channels_app) as client:
        asked = _chat(client, "Check blocking on the production PostgreSQL cluster.")
        assert asked["status"] == "clarification"
        assert "analytics-postgres-prod" in asked["text"] and "corebanking-sqlserver-prod" in asked["text"]

        answered = _chat(client, "analytics-postgres-prod")
    assert answered["status"] == "ok", answered
    assert answered["text"].startswith("Summary:")
