# Read-only: is a given session still connected? Runs inside numi-execution-1;
# prints no credentials.
#   python session_alive.py <server_id> <session_id>
import sys

import yaml

server_id, sid = sys.argv[1], int(sys.argv[2])
creds = yaml.safe_load(open("/app/secrets/credentials/credentials.yaml"))["credentials"][server_id]
servers = yaml.safe_load(open("/app/config/servers.yaml"))["servers"]
srv = next(s for s in servers if s["id"] == server_id)

if srv["platform"] == "postgresql":
    import psycopg

    with psycopg.connect(
        host=srv["host"],
        port=srv["port"],
        user=creds["username"],
        password=creds["password"],
        dbname=creds.get("database", "postgres"),
        connect_timeout=5,
    ) as c:
        row = c.execute(
            "select count(*), max(application_name) from pg_stat_activity where pid = %s", (sid,)
        ).fetchone()
else:
    import pyodbc

    opts = creds.get("options") or {}
    conn = pyodbc.connect(
        f"DRIVER={{{opts.get('driver', 'ODBC Driver 18 for SQL Server')}}};"
        f"SERVER={srv['host']},{srv['port']};"
        f"DATABASE=master;UID={creds['username']};PWD={creds['password']};"
        f"Encrypt={'yes' if opts.get('encrypt', True) else 'no'};"
        f"TrustServerCertificate={'yes' if opts.get('trust_server_certificate', False) else 'no'};",
        timeout=10,
    )
    row = (
        conn.cursor()
        .execute("SELECT COUNT(*), MAX(program_name) FROM sys.dm_exec_sessions WHERE session_id = ?", sid)
        .fetchone()
    )
print(f"{server_id} session {sid}: {'STILL CONNECTED' if row[0] else 'gone'} (program now: {row[1]})")
