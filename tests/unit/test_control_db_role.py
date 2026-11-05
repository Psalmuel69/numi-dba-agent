"""The Gateway's database login can't change the schema or rewrite history."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import yaml

from numi.gateway.infrastructure.db.models import Base

_ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location("app_role", _ROOT / "migrations/app_role.py")
app_role = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(app_role)
_SERVICES = yaml.safe_load((_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]


def _secret_sources(service: str) -> set[str]:
    return {s if isinstance(s, str) else s["source"] for s in _SERVICES[service].get("secrets", [])}


def test_audit_events_can_only_be_added_to_and_sealed():
    table_grant, seal = app_role.grants("audit_events", "audit_events")
    assert table_grant == "GRANT SELECT, INSERT ON audit_events TO numi_app"
    assert seal == "GRANT UPDATE (seq, prev_hash, row_hash) ON audit_events TO numi_app"


def test_every_event_table_is_append_only():
    tables = set(Base.metadata.tables)
    assert app_role.APPEND_ONLY <= tables
    assert {t for t in tables if t.endswith("_events")} == app_role.APPEND_ONLY
    for table in app_role.APPEND_ONLY - {"audit_events"}:
        assert app_role.grants(table, table) == [f"GRANT SELECT, INSERT ON {table} TO numi_app"]


def test_the_seal_columns_exist():
    assert set(app_role.SEAL_COLUMNS) <= set(Base.metadata.tables["audit_events"].columns.keys())


def test_only_the_migrate_service_has_the_schema_owners_login():
    assert [n for n in _SERVICES if "migrate_db_url" in _secret_sources(n)] == ["migrate"]
    assert [n for n in _SERVICES if "app_db_password" in _secret_sources(n)] == ["migrate"]
    assert "control_db_url" in _secret_sources("gateway")
    migrate = _SERVICES["migrate"]["secrets"][0]
    assert migrate == {"source": "migrate_db_url", "target": "control_db_url"}
