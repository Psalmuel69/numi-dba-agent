#!/usr/bin/env bash
# Copy a fault-injection script into numi-execution-1 and run it in the
# background there; its output goes to /tmp/<script>.log in the container.
#   scripts/fault_injection/run.sh <script.py> [args...]
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
script="$1"; shift
container="${NUMI_EXECUTION_CONTAINER:-numi-execution-1}"
docker cp "$here/$script" "$container:/tmp/$script"
docker exec -d "$container" sh -c "python /tmp/$script $* > /tmp/${script%.py}.log 2>&1"
sleep 3
docker exec "$container" cat "/tmp/${script%.py}.log"
