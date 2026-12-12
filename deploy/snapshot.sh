#!/bin/bash
# Write a gzipped copy of the live dashboard database to /srv/firedash/, owned by you.
# Run with sudo on the server:  sudo ~/firedash/deploy/snapshot.sh
# The dashboard keeps running; the copy is consistent even during a refresh.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
owner=${SUDO_USER:-root}
out=/srv/firedash/firedash-$(date +%F).db.gz
cd /opt/firedash
runuser -u firedash -- env PYTHONPATH=/opt/firedash python3 -m firedash \
  --db /var/lib/firedash/firedash.db snapshot - > "$out.part"
mv "$out.part" "$out"
chown "$owner" "$out"
ls -la "$out"
