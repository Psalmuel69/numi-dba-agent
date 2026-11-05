# Read-only: which injected fault sessions are still connected on a SQL Server,
# and which session this check itself is. Prints no credentials.
import sys

import pyodbc
import yaml

server_id = sys.argv[1]
creds = yaml.safe_load(open("/app/secrets/credentials/credentials.yaml"))["credentials"][server_id]
srv = next(s for s in yaml.safe_load(open("/app/config/servers.yaml"))["servers"] if s["id"] == server_id)
opts = creds.get("options") or {}
conn = pyodbc.connect(
    f"DRIVER={{{opts.get('driver', 'ODBC Driver 18 for SQL Server')}}};SERVER={srv['host']},{srv['port']};"
    f"DATABASE=master;UID={creds['username']};PWD={creds['password']};"
    f"Encrypt={'yes' if opts.get('encrypt', True) else 'no'};"
    f"TrustServerCertificate={'yes' if opts.get('trust_server_certificate', False) else 'no'};",
    timeout=10,
)
cur = conn.cursor()
print("this check is spid", cur.execute("SELECT @@SPID").fetchone()[0])
rows = cur.execute(
    "SELECT session_id, program_name, status, open_transaction_count FROM sys.dm_exec_sessions "
    "WHERE program_name LIKE 'numi-fault%' ORDER BY session_id"
).fetchall()
print("fault sessions still connected:", [tuple(r) for r in rows] or "none")
