#!/bin/bash
# Install or update firedash on this machine. Run from the folder that holds
# firedash/ and deploy/:   sudo ./deploy/install.sh
set -euo pipefail
cd "$(dirname "$0")/.."
[ "$(id -u)" -eq 0 ] || { echo "run with sudo"; exit 1; }
[ -f firedash/__main__.py ] || { echo "firedash/ package not found next to deploy/"; exit 1; }

id firedash >/dev/null 2>&1 || useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin firedash

# code: root-owned, readable by the service
install -d -m 0755 /opt/firedash
rm -rf /opt/firedash/firedash
cp -r firedash /opt/firedash/firedash
find /opt/firedash -name __pycache__ -prune -exec rm -rf {} +
chown -R root:root /opt/firedash
chmod -R u=rwX,go=rX /opt/firedash

# NFIRS zips go here (copied in by hand; the services only read them)
owner="${SUDO_USER:-root}"
install -d -m 0755 /srv/firedash
install -d -m 0755 -o "$owner" /srv/firedash/nfirs
install -d -m 0755 -o "$owner" /srv/firedash/fcc

install -m 0644 deploy/firedash.service deploy/firedash-refresh.service deploy/firedash-refresh.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now firedash-refresh.timer
systemctl enable firedash.service
systemctl restart firedash.service

# --refresh: refresh every loaded state now instead of waiting for the night
# (a new install has no states: pick one on the dashboard's settings page)
if [ "${1:-}" = "--refresh" ]; then
  systemctl start --no-block firedash-refresh.service
  echo "loading data from NERIS in the background; follow it with: journalctl -fu firedash-refresh"
fi

systemctl --no-pager --lines=0 status firedash.service
systemctl list-timers --no-pager firedash-refresh.timer
echo "dashboard: http://$(hostname -I | awk '{print $1}'):9480/"
echo "NFIRS zips: copy them into /srv/firedash/nfirs (read at the nightly refresh)"
echo "FCC licenses: copy l_LMpriv.zip into /srv/firedash/fcc (weekly file; read at the nightly refresh)"
command -v unzip >/dev/null || echo "WARNING: install unzip (apt install unzip): the 2020+ NFIRS files need it"
