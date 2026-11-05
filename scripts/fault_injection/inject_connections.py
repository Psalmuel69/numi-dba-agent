# Fault injection: hold N idle connections open on a registered Postgres
# server for <seconds>, to push it towards max_connections. Runs inside
# numi-execution-1; prints no credentials.
#
#   python inject_connections.py <server_id> <count> <seconds>
import sys
import time

import psycopg
import yaml

server_id, count, seconds = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
creds = yaml.safe_load(open("/app/secrets/credentials/credentials.yaml"))["credentials"][server_id]
servers = yaml.safe_load(open("/app/config/servers.yaml"))["servers"]
srv = next(s for s in servers if s["id"] == server_id)

conns = []
for i in range(count):
    try:
        conns.append(
            psycopg.connect(
                host=srv["host"],
                port=srv["port"],
                user=creds["username"],
                password=creds["password"],
                dbname=creds.get("database", "postgres"),
                connect_timeout=5,
                application_name=f"numi-fault-conn{i}",
            )
        )
    except Exception as exc:  # noqa: BLE001
        print(f"stopped at {len(conns)} connections: {type(exc).__name__}", flush=True)
        break
print(f"holding {len(conns)} connections for {seconds}s", flush=True)
time.sleep(seconds)
for c in conns:
    c.close()
print("released", flush=True)
