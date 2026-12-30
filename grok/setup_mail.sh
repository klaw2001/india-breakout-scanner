#!/usr/bin/env bash
# Turns on the Gmail backup, so the two setups no longer depend on the Claude scheduled tasks.
# Needs a Google "app password" (myaccount.google.com/apppasswords; 2-Step Verification must be on).
# Run on the server:   bash ~/grok-paper/grok/setup_mail.sh
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
SUDO=""; [ "$(id -u)" -eq 0 ] || SUDO="sudo"
command -v pdftotext >/dev/null || { $SUDO apt-get update -qq && $SUDO apt-get install -y -qq poppler-utils >/dev/null; }
read -rp "Gmail address that receives Grokbot's reports: " U
read -rsp "App password (16 letters, not shown while typing): " P; echo
umask 077
printf 'GMAIL_USER=%s\nGMAIL_APP_PASSWORD=%s\n' "$U" "$P" > "$HOME/.grok-mail.env"
cd "$REPO"
if "$HOME/grok-venv/bin/python" -m grok.fetch_mail --check; then echo "Backup is on."
else rm -f "$HOME/.grok-mail.env"; echo "Login failed, so the backup stays off."; exit 1; fi
