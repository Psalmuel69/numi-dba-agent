"""Read-only security and compliance checks (capability gap #2).

Asked "is xp_cmdshell enabled, is sa enabled, who has sysadmin, is TDE on",
Numi had no tool that could read logins, roles, encryption or audit
settings on any engine."""

from __future__ import annotations

import pytest

from numi.execution.adapters.security_checks import mysql_checks, postgresql_checks, sqlserver_checks


def _fetch(answers: dict[str, object]):
    """Answers by SQL substring; an Exception value simulates a permission error."""

    async def fetch(sql: str):
        for key, value in answers.items():
            if key in sql:
                if isinstance(value, Exception):
                    raise value
                return value
        raise AssertionError(f"unexpected query: {sql[:80]}")

    return fetch


def _by_check(rows):
    return {r["check"]: (r["status"], r["detail"]) for r in rows}


_SQLSERVER = {
    "FROM sys.configurations": [
        {"name": "xp_cmdshell", "value_in_use": 1},
        {"name": "clr enabled", "value_in_use": 0},
        {"name": "Ole Automation Procedures", "value_in_use": 0},
    ],
    "IsIntegratedSecurityOnly": [{"windows_only": 0}],
    "sid = 0x01": [{"name": "sa", "is_disabled": 0}],
    "sys.server_role_members": [
        {"name": "NUMI_SVC", "type_desc": "SQL_LOGIN"},
        {"name": r"CORP\dba", "type_desc": "WINDOWS_LOGIN"},
    ],
    "is_policy_checked = 0": [{"name": "legacy_app"}],
    "is_encrypted": [{"name": "Sales", "is_encrypted": 1}, {"name": "HR", "is_encrypted": 0}],
    "sys.server_audits": [{"enabled": 0}],
    "MAX(b.backup_finish_date)": [
        {"name": "Sales", "last_full": "2026-10-01"},
        {"name": "HR", "last_full": None},
    ],
    "NOT EXISTS": [{"name": "HR"}],
    "ProductVersion": [{"version": "17.0.1135.8", "level": "RTM", "update_level": None}],
}


@pytest.mark.asyncio
async def test_sqlserver_checks_report_each_finding():
    checks = _by_check(await sqlserver_checks(_fetch(_SQLSERVER)))
    assert checks["xp_cmdshell"][0] == "FAIL" and "operating-system commands" in checks["xp_cmdshell"][1]
    assert checks["clr enabled"] == ("PASS", "disabled")
    assert checks["authentication mode"][0] == "WARN"
    assert checks["sa login"][0] == "FAIL"
    assert checks["sysadmin members"] == (
        "INFO",
        r"2 enabled member(s): NUMI_SVC, CORP\dba; 1 of them SQL logins",
    )
    assert checks["password policy"][0] == "WARN" and "legacy_app" in checks["password policy"][1]
    assert checks["TDE"] == ("WARN", "1 of 2 user database(s) not encrypted at rest: HR")
    assert checks["server audit"][0] == "WARN"
    assert checks["full backups"][0] == "WARN" and "never backed up: HR" in checks["full backups"][1]
    assert checks["version"][0] == "INFO" and "17.0.1135.8 RTM" in checks["version"][1]


@pytest.mark.asyncio
async def test_a_check_numi_cannot_see_is_unknown_and_the_rest_still_run():
    answers = {**_SQLSERVER, "sys.server_role_members": PermissionError("VIEW ANY DEFINITION denied")}
    answers["sid = 0x01"] = [{"name": "dbadmin", "is_disabled": 1}]
    checks = _by_check(await sqlserver_checks(_fetch(answers)))
    assert checks["sysadmin members"] == ("UNKNOWN", "not visible to Numi's login")
    assert checks["sa login"] == ("PASS", "disabled (renamed to dbadmin)")
    assert len(checks) >= 10


_POSTGRES = {
    "rolsuper and rolcanlogin": [{"rolname": "postgres"}],
    "rolcreaterole or rolbypassrls": [],
    "has_schema_privilege": [{"can_create": True}],
    "name = 'password_encryption'": [{"setting": "md5"}],
    "name = 'ssl'": [{"setting": "off"}],
    "pg_extension": [],
    "name = 'log_connections'": [{"setting": "on"}],
    "name = 'log_disconnections'": [{"setting": "off"}],
    "name = 'archive_mode'": [{"setting": "off"}],
    "name = 'data_checksums'": [{"setting": "on"}],
    "name = 'server_version'": [{"setting": "16.4"}],
}


@pytest.mark.asyncio
async def test_postgres_checks_report_each_finding():
    checks = _by_check(await postgresql_checks(_fetch(_POSTGRES)))
    assert checks["superusers"] == ("INFO", "1 login role(s): postgres")
    assert checks["CREATEROLE / BYPASSRLS"][0] == "PASS"
    assert checks["public schema"][0] == "WARN" and "REVOKE CREATE" in checks["public schema"][1]
    assert checks["password hashing"] == ("WARN", "md5: use scram-sha-256")
    assert checks["SSL"][0] == "WARN"
    assert checks["pgaudit"][0] == "WARN"
    assert checks["connection logging"] == ("INFO", "logged: log_connections")
    assert checks["WAL archiving"][0] == "WARN"
    assert checks["data checksums"][0] == "PASS"


@pytest.mark.asyncio
async def test_mysql_checks_read_server_variables():
    variables = [
        {"Variable_name": "require_secure_transport", "Value": "OFF"},
        {"Variable_name": "local_infile", "Value": "ON"},
        {"Variable_name": "default_authentication_plugin", "Value": "mysql_native_password"},
        {"Variable_name": "version", "Value": "8.0.36"},
    ]
    checks = _by_check(await mysql_checks(_fetch({"SHOW GLOBAL VARIABLES": variables})))
    assert checks["require_secure_transport"][0] == "WARN"
    assert checks["local_infile"][0] == "WARN"
    assert checks["authentication plugin"][0] == "WARN"
    assert checks["audit plugin"][0] == "WARN"
    assert checks["version"] == ("INFO", "8.0.36")
    unknown = await mysql_checks(_fetch({"SHOW GLOBAL VARIABLES": PermissionError("denied")}))
    assert [r["status"] for r in unknown] == ["UNKNOWN"]


# --- routing and registration -------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "playbook_id"),
    [
        (
            "Run a security and compliance check on sqlserver-dev-01: is xp_cmdshell enabled, is the sa "
            "login enabled, who has sysadmin, are backups being taken, and is TDE on?",
            "security_compliance",
        ),
        ("Who has sysadmin on sqlserver-dev-01?", "security_compliance"),
        ("Are backups failing on sqlserver-dev-01?", "backups"),
        ("Why are queries on the audit_logs table slow on kika-prod?", "slow_queries"),
    ],
)
def test_compliance_requests_get_the_compliance_playbook_and_nothing_else_does(message, playbook_id):
    from numi.agent.playbooks.library import match_playbook

    assert match_playbook(message).playbook_id == playbook_id


def test_the_tool_is_registered_read_only_instance_wide_and_allowed_for_dbas():
    from pathlib import Path

    import yaml

    from numi.common.config import Settings
    from numi.gateway.domain.tool_catalog import build_tool_catalog

    [tool] = [
        t for t in build_tool_catalog(Settings(_env_file=None)) if t.tool_id == "database.get_security_checks"
    ]
    assert tool.operation_type.value == "READ" and tool.required_target_scope == ["environment", "instance"]
    policy = yaml.safe_load((Path(__file__).resolve().parents[2] / "config" / "policy.yaml").read_text())
    for env in ("development", "uat", "production"):
        assert policy["environments"][env]["database.get_security_checks"]["DBA_L1"] == "ALLOW"
