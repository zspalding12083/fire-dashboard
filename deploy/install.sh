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
install -d -m 0755 -o "$owner" /srv/firedash/psap

# HTTPS port 9481 for the WordPress plugin: a self-signed certificate (the plugin pins its key)
# and a random key the plugin sends with every request. Made once; kept on updates.
install -d -m 0750 -o root -g firedash /etc/firedash /etc/firedash/tls
if [ ! -f /etc/firedash/tls/key.pem ]; then
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 3650 -subj "/CN=firedash" \
    -keyout /etc/firedash/tls/key.pem -out /etc/firedash/tls/cert.pem 2>/dev/null
fi
[ -f /etc/firedash/api_key ] || python3 -c "import secrets; print(secrets.token_urlsafe(32))" > /etc/firedash/api_key
chown root:firedash /etc/firedash/tls/key.pem /etc/firedash/tls/cert.pem /etc/firedash/api_key
chmod 0640 /etc/firedash/tls/key.pem /etc/firedash/api_key
chmod 0644 /etc/firedash/tls/cert.pem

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
pin=$(openssl x509 -in /etc/firedash/tls/cert.pem -pubkey -noout | openssl pkey -pubin -outform der | openssl dgst -sha256 -binary | base64)
echo "WordPress plugin settings: port 9481, certificate pin sha256//$pin"
echo "  key: sudo cat /etc/firedash/api_key"
echo "NFIRS zips: copy them into /srv/firedash/nfirs (read at the nightly refresh)"
echo "FCC licenses: downloaded every 6 months by the nightly refresh (or copy a newer l_LMpriv.zip into /srv/firedash/fcc)"
echo "911 centers: copy the FCC Master PSAP Registry CSV (fcc.gov/general/9-1-1-master-psap-registry) into /srv/firedash/psap"
command -v unzip >/dev/null || echo "WARNING: install unzip (apt install unzip): the 2020+ NFIRS files need it"
