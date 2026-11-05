# Fault injection: a blocking chain on a registered Postgres server.
# Runs inside numi-execution-1 (which holds the database credentials); prints
# no credentials. Uses only advisory locks (no table writes, no privileges).
#
#   python inject_blocking.py <server_id> <idle|active> <seconds> [waiters] [database]
#
# idle   -> head blocker takes the lock, then sits "idle in transaction"
#           (the forgotten-transaction case Numi may kill on dev)
# active -> head blocker takes the lock, then runs pg_sleep (busy; must NOT
#           be killed autonomously)
# The head releases after <seconds> (or dies if Numi kills it).
import sys
import threading
import time

import psycopg
import yaml

server_id, mode, seconds = sys.argv[1], sys.argv[2], int(sys.argv[3])
waiters = int(sys.argv[4]) if len(sys.argv) > 4 else 2
database = sys.argv[5] if len(sys.argv) > 5 else None
LOCK_KEY = 424242

creds = yaml.safe_load(open("/app/secrets/credentials/credentials.yaml"))["credentials"][server_id]
servers = yaml.safe_load(open("/app/config/servers.yaml"))["servers"]
srv = next(s for s in servers if s["id"] == server_id)


def connect(tag):
    return psycopg.connect(
        host=srv["host"],
        port=srv["port"],
        user=creds["username"],
        password=creds["password"],
        dbname=database or creds.get("database", "postgres"),
        connect_timeout=5,
        application_name=f"numi-fault-{tag}",
    )


head = connect("head")
head.execute("begin")
head.execute(f"select pg_advisory_xact_lock({LOCK_KEY}) /* numi fault head */")
print(f"head pid {head.info.backend_pid} holds lock ({mode})", flush=True)


def waiter(i):
    try:
        with connect(f"waiter{i}") as c:
            c.execute(f"select pg_advisory_xact_lock({LOCK_KEY}) /* numi fault waiter {i} */")
            print(f"waiter {i} (pid {c.info.backend_pid}) acquired", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"waiter {i} ended: {type(exc).__name__}", flush=True)


threads = [threading.Thread(target=waiter, args=(i,), daemon=True) for i in range(waiters)]
for t in threads:
    t.start()

try:
    if mode == "active":
        head.execute(f"select pg_sleep({seconds}) /* numi fault active head */")
    else:
        time.sleep(seconds)
    head.execute("rollback")
    print("head released", flush=True)
except Exception as exc:  # noqa: BLE001
    print(f"head ended: {type(exc).__name__}: {str(exc)[:120]}", flush=True)
for t in threads:
    t.join(timeout=10)
print("done", flush=True)
