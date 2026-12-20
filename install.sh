#!/usr/bin/env bash
# Installs Recall Crawler on a Raspberry Pi (Raspberry Pi OS / Debian, 64-bit).
# Run from the folder with the files:  sudo bash install.sh            (no browser fallback)
#                                      sudo bash install.sh --browser  (with Chromium for JavaScript pages)
# Can be run again to update; the secret token is kept.
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "Run with sudo: sudo bash install.sh"; exit 1; }
SRC="$(cd "$(dirname "$0")" && pwd)"
DIR=/opt/recall-crawler
ENV=/etc/recall-crawler.env
PORT=8787
BROWSER=0
[ "${1:-}" = "--browser" ] && BROWSER=1

echo "== 1/5 Packages"
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip curl jq >/dev/null
[ $BROWSER -eq 1 ] && apt-get install -y -qq chromium >/dev/null || true

echo "== 2/5 The program"
id recall >/dev/null 2>&1 || useradd --system --home "$DIR" --shell /usr/sbin/nologin recall
mkdir -p "$DIR"
cp "$SRC"/recall_crawler.py "$SRC"/recall_social.py "$SRC"/server.py "$SRC"/requirements.txt "$DIR"/
[ -d "$DIR/venv" ] || python3 -m venv "$DIR/venv"
"$DIR/venv/bin/pip" install -q --upgrade pip
"$DIR/venv/bin/pip" install -q -r "$DIR/requirements.txt"
[ $BROWSER -eq 1 ] && "$DIR/venv/bin/pip" install -q playwright || true
chown -R recall:recall "$DIR"

echo "== 3/5 Secret key"
if [ ! -f "$ENV" ]; then
  TOKEN="$("$DIR/venv/bin/python" "$DIR/server.py" token)"
  cat > "$ENV" <<EOF
RECALL_TOKEN=$TOKEN
RECALL_PORT=$PORT
RECALL_DOMAIN_DELAY=1.0
RECALL_BROWSER=$([ $BROWSER -eq 1 ] && echo auto || echo off)
RECALL_DB=$DIR/recall-watch.db
# RECALL_SAVE_WAYBACK=1   (optional: also ask the Wayback Machine to save each watched address daily)
# BRAVE_API_KEY=   (optional: better web search; Brave Search API has a free tier)
EOF
  chmod 600 "$ENV"
fi

echo "== 4/5 The service"
cat > /etc/systemd/system/recall-crawler.service <<EOF
[Unit]
Description=Recall Crawler (MCP connector for Recall)
After=network-online.target
Wants=network-online.target

[Service]
User=recall
EnvironmentFile=$ENV
WorkingDirectory=$DIR
ExecStart=$DIR/venv/bin/python $DIR/server.py
Restart=always
RestartSec=5
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=$DIR
MemoryMax=600M

[Install]
WantedBy=multi-user.target
EOF
grep -q '^RECALL_DB=' "$ENV" || echo "RECALL_DB=$DIR/recall-watch.db" >> "$ENV"

# The watch list: save a new version of every watched address once a day
cat > /etc/systemd/system/recall-snapshot.service <<EOF
[Unit]
Description=Recall watch list: save today's versions
After=network-online.target

[Service]
Type=oneshot
User=recall
EnvironmentFile=$ENV
WorkingDirectory=$DIR
ExecStart=$DIR/venv/bin/python $DIR/server.py snapshot-all
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=$DIR
EOF
cat > /etc/systemd/system/recall-snapshot.timer <<EOF
[Unit]
Description=Run the Recall watch list every day

[Timer]
OnCalendar=*-*-* 06:00:00
RandomizedDelaySec=30min
Persistent=true

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable --now recall-snapshot.timer >/dev/null
systemctl enable --now recall-crawler >/dev/null
systemctl restart recall-crawler
sleep 3
curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null && echo "   The service responds." || { echo "   The service did not start. See: journalctl -u recall-crawler -n 50"; exit 1; }

echo "== 5/5 Secure internet address (Tailscale Funnel)"
command -v tailscale >/dev/null || curl -fsSL https://tailscale.com/install.sh | sh
if ! tailscale status >/dev/null 2>&1; then
  echo "   Open the link shown below on your phone and sign in to Tailscale (free)."
  tailscale up
fi
echo "   If a link appears now: open it and turn on Funnel, then run install.sh again."
tailscale funnel --bg "$PORT"

HOSTNAME_TS="$(tailscale status --json | jq -r '.Self.DNSName' | sed 's/\.$//')"
TOKEN="$(grep '^RECALL_TOKEN=' "$ENV" | cut -d= -f2)"
URL="https://$HOSTNAME_TS/mcp/$TOKEN"
echo "$URL" > /etc/recall-crawler.url
chmod 600 /etc/recall-crawler.url

cat <<EOF

Done! Your connector address (secret, don't share it):

  $URL

Add it in Claude: Settings → Connectors → Add custom connector.
  Name:     Recall Crawler
  Address:  the address above
Show the address again:  sudo cat /etc/recall-crawler.url
EOF
