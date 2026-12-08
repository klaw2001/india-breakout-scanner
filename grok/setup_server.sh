#!/usr/bin/env bash
# One-time setup of the Grokbot paper trader on an always-on Linux server.
# Run from inside its own clone of the repo:   bash grok/setup_server.sh
# It does NOT touch the existing paper trader (~/india-breakout-scanner, paper/run.sh), the server's clock
# or timezone. It adds one cron line and one systemd service (the web app).
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
PORT="${GROK_PORT:-8090}"
need() { command -v "$1" >/dev/null 2>&1; }
if [ "$(id -u)" -eq 0 ]; then SUDO=""; else SUDO="sudo"; fi
echo "Repo: $REPO"

echo "1/6 Python 3.10+, venv, git, cron"
if ! need git || ! python3 -c "import ensurepip" 2>/dev/null; then
  if need apt-get; then $SUDO apt-get update -qq && $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-venv python3-pip git >/dev/null
  else echo "Install python3 (3.10+), its venv module and git, then run this again."; exit 1; fi
fi
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || { echo "Python 3.10+ needed"; exit 1; }
need crontab || { echo "cron is not installed (apt-get install -y cron)"; exit 1; }
need pdftotext || echo "    (pdftotext not needed on the server: reports are parsed by the Claude scheduled tasks)"

echo "2/6 Python environment (~/grok-venv)"
[ -x "$HOME/grok-venv/bin/python" ] || python3 -m venv "$HOME/grok-venv"
"$HOME/grok-venv/bin/pip" install -q --upgrade pip
"$HOME/grok-venv/bin/pip" install -q -r "$REPO/requirements-scan.txt"

echo "3/6 Repo settings"
chmod +x "$REPO/grok/run.sh"
git -C "$REPO" config user.name "grok-paper-trader"
git -C "$REPO" config user.email "grok-paper-trader@users.noreply.github.com"
git -C "$REPO" config pull.rebase true
mkdir -p "$HOME/grok-logs"

echo "4/6 Cron (every 5 min; the script decides what to do in India time)"
( crontab -l 2>/dev/null | grep -v 'grok/run.sh' || true
  echo "*/5 * * * * $REPO/grok/run.sh auto   # Grokbot paper trading (setups A and B)"
) | crontab -
crontab -l | grep 'grok/run.sh'

echo "5/6 Web app on port $PORT"
if need systemctl && [ -d /etc/systemd/system ]; then
  $SUDO tee /etc/systemd/system/grok-web.service >/dev/null <<UNIT
[Unit]
Description=Grokbot paper trading dashboard
After=network-online.target

[Service]
WorkingDirectory=$REPO
ExecStart=$(command -v python3) -m grok.web --port $PORT
Restart=always
RestartSec=5
User=$(id -un)

[Install]
WantedBy=multi-user.target
UNIT
  $SUDO systemctl daemon-reload
  $SUDO systemctl enable --now grok-web.service
  $SUDO systemctl restart grok-web.service
else
  ( crontab -l 2>/dev/null | grep -v 'grok.web' || true
    echo "@reboot cd $REPO && nohup python3 -m grok.web --port $PORT >>$HOME/grok-logs/web.log 2>&1 &"
  ) | crontab -
  (cd "$REPO" && nohup python3 -m grok.web --port "$PORT" >>"$HOME/grok-logs/web.log" 2>&1 &)
fi
if need ufw && $SUDO ufw status 2>/dev/null | grep -q "Status: active"; then $SUDO ufw allow "$PORT"/tcp >/dev/null && echo "    ufw: opened $PORT/tcp"; fi
sleep 2
curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null && echo "    web app: OK" || echo "    web app: NOT RESPONDING (journalctl -u grok-web -n 30)"

echo "6/6 Smoke test"
cd "$REPO" && "$HOME/grok-venv/bin/python" -m grok.engine check || true
git -C "$REPO" push --dry-run -q 2>/dev/null && echo "git push: OK" || echo "git push: FAILED - the deploy key needs write access"
IP=$(curl -fsS -m 5 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')
echo "India time: $(TZ=IST-5:30 date '+%F %T')"
echo
echo "Done. Dashboard: http://$IP:$PORT   (if it doesn't open, allow TCP $PORT in your VPS provider's firewall)"
echo "Logs: ~/grok-logs/<date>.log"
