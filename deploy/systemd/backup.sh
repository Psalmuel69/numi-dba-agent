#!/usr/bin/env bash
# Back up Numi's own database (audit trail, approvals, history) to backups/,
# check the file can be read back, and keep the last 14. Run daily by
# numi-backup.timer; run it by hand any time with sudo.
set -euo pipefail
umask 077
dir="$(cd "$(dirname "$0")/../.." && pwd)/backups"
mkdir -p "$dir"
file="$dir/numi_control-$(date -u +%Y%m%d-%H%M%S).dump"
trap 'rm -f "$file.part"' EXIT
(cd / && runuser -u postgres -- pg_dump -Fc numi_control) > "$file.part"
pg_restore -l "$file.part" | grep 'TABLE DATA public audit_events' >/dev/null
mv "$file.part" "$file"
ls -1t "$dir"/numi_control-*.dump | tail -n +15 | xargs -r rm --
echo "Backed up to $file ($(du -h "$file" | cut -f1))"
