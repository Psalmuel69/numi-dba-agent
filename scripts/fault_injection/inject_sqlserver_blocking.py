# Fault injection: a blocking chain on a registered SQL Server.
# Runs inside numi-execution-1 (which holds the database credentials);
# prints no credentials. Uses only an application lock (sp_getapplock) - no table
# writes or special privileges.
#
#   python inject_sqlserver_blocking.py <server_id> <idle|active> <seconds> [waiters] [database]
#
# idle   -> head takes the lock in an open transaction, then sits idle
#           ("sleeping" with an open transaction: the orphaned-transaction case)
# active -> head takes the lock, then runs WAITFOR DELAY (a running request)
import sys
import threading
import time

import pyodbc
import yaml

server_id, mode, seconds = sys.argv[1], sys.argv[2], int(sys.argv[3])
waiters = int(sys.argv[4]) if len(sys.argv) > 4 else 2
database = sys.argv[5] if len(sys.argv) > 5 else None

creds = yaml.safe_load(open("/app/secrets/credentials/credentials.yaml"))["credentials"][server_id]
servers = yaml.safe_load(open("/app/config/servers.yaml"))["servers"]
srv = next(s for s in servers if s["id"] == server_id)
opts = creds.get("options") or {}


def connect(tag):
    conn_str = (
        f"DRIVER={{{opts.get('driver', 'ODBC Driver 18 for SQL Server')}}};"
        f"SERVER={srv['host']},{srv['port']};"
        f"DATABASE={database or creds.get('database', 'master')};"
        f"UID={creds['username']};PWD={creds['password']};"
        f"Encrypt={'yes' if opts.get('encrypt', True) else 'no'};"
        f"TrustServerCertificate={'yes' if opts.get('trust_server_certificate', False) else 'no'};"
        f"APP=numi-fault-{tag};"
    )
    return pyodbc.connect(conn_str, timeout=10, autocommit=False)


LOCK = (
    "EXEC sp_getapplock @Resource = 'numi_fault_lock', @LockMode = 'Exclusive', "
    "@LockOwner = 'Transaction', @LockTimeout = -1"
)

head = connect("head")
cur = head.cursor()
cur.execute(LOCK)
spid = head.cursor().execute("SELECT @@SPID").fetchone()[0]
print(f"head spid {spid} holds lock ({mode})", flush=True)


def waiter(i):
    try:
        c = connect(f"waiter{i}")
        c.timeout = seconds + 120
        c.cursor().execute(LOCK)
        wspid = c.cursor().execute("SELECT @@SPID").fetchone()[0]
        print(f"waiter {i} (spid {wspid}) acquired", flush=True)
        c.rollback()
        c.close()
    except Exception as exc:  # noqa: BLE001
        print(f"waiter {i} ended: {type(exc).__name__}", flush=True)


threads = [threading.Thread(target=waiter, args=(i,), daemon=True) for i in range(waiters)]
for t in threads:
    t.start()

try:
    if mode == "active":
        head.timeout = seconds + 30
        head.cursor().execute(f"WAITFOR DELAY '00:{seconds // 60:02d}:{seconds % 60:02d}'")
    else:
        time.sleep(seconds)
    head.rollback()
    print("head released", flush=True)
except Exception as exc:  # noqa: BLE001
    print(f"head ended: {type(exc).__name__}: {str(exc)[:120]}", flush=True)
for t in threads:
    t.join(timeout=15)
print("done", flush=True)
