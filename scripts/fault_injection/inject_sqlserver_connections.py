# Fault injection: hold N idle connections open on a registered SQL Server
# for <seconds> (a connection spike). Runs inside numi-execution-1; prints
# no credentials.
#   python inject_sqlserver_connections.py <server_id> <count> <seconds>
import sys
import time

import pyodbc
import yaml

server_id, count, seconds = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
creds = yaml.safe_load(open("/app/secrets/credentials/credentials.yaml"))["credentials"][server_id]
srv = next(s for s in yaml.safe_load(open("/app/config/servers.yaml"))["servers"] if s["id"] == server_id)
opts = creds.get("options") or {}
pyodbc.pooling = False
conn_str = (
    f"DRIVER={{{opts.get('driver', 'ODBC Driver 18 for SQL Server')}}};SERVER={srv['host']},{srv['port']};"
    f"DATABASE={creds.get('database', 'master')};UID={creds['username']};PWD={creds['password']};"
    f"Encrypt={'yes' if opts.get('encrypt', True) else 'no'};"
    f"TrustServerCertificate={'yes' if opts.get('trust_server_certificate', False) else 'no'};"
    "APP=numi-fault-conn;"
)
conns = []
for _ in range(count):
    try:
        conns.append(pyodbc.connect(conn_str, timeout=10, autocommit=True))
    except Exception as exc:  # noqa: BLE001
        print(f"stopped at {len(conns)}: {type(exc).__name__}", flush=True)
        break
print(f"holding {len(conns)} connections for {seconds}s", flush=True)
time.sleep(seconds)
for c in conns:
    c.close()
print("released", flush=True)
