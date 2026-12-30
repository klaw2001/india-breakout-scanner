#!/usr/bin/env bash
# Cron wrapper for the two Grokbot paper-trading setups.
#   crontab:  */5 * * * * ~/grok-paper/grok/run.sh auto
#   by hand:  grok/run.sh prepare | run | close
# It works out India time itself, so the server's own timezone never matters and is never changed.
# Logs: ~/grok-logs/YYYY-MM-DD.log (India date)
set -uo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO" || exit 1
PY="${GROK_PY:-$HOME/grok-venv/bin/python}"
[ -x "$PY" ] || PY="$HOME/paper-venv/bin/python"
TZ_IST="IST-5:30"                              # POSIX form: works even without tzdata installed
TODAY=$(TZ=$TZ_IST date +%F)
HM=$((10#${GROK_NOW_HM:-$(TZ=$TZ_IST date +%H%M)}))
mkdir -p "$HOME/grok-logs"
LOG="$HOME/grok-logs/$TODAY.log"

MODE="${1:-}"
if [ "$MODE" = "auto" ]; then
  [ "$(TZ=$TZ_IST date +%u)" -gt 5 ] && exit 0
  if   [ "$HM" -ge 850 ]  && [ "$HM" -lt 915 ];  then MODE=prepare
  elif [ "$HM" -ge 915 ]  && [ "$HM" -lt 1520 ]; then MODE=run
  elif [ "$HM" -ge 1520 ] && [ "$HM" -lt 1700 ]; then
    [ -f "$HOME/grok-logs/.closed-$TODAY" ] && exit 0
    MODE=close
  else
    exit 0
  fi
fi

exec 9>/tmp/grok-paper.lock
flock -w 240 9 || { echo "$(date '+%T') lock busy, skipping $MODE" >>"$LOG"; exit 0; }

pull() { git pull --rebase --autostash -q || echo "git pull failed (using the copy on disk)"; }

need_pull() {   # true while a setup's watchlist for today hasn't arrived (a late one is filled in from the morning)
  [ -f "grok/state/night/days/$TODAY.json" ] || return 0
  [ "$HM" -ge 1020 ] && [ ! -f "grok/state/day/days/$TODAY.json" ] && return 0
  return 1
}

from_mail() {   # backup when no Claude task delivered the watchlist: read the report from Gmail (off until setup_mail.sh)
  [ -f "$HOME/.grok-mail.env" ] && need_pull || return 0
  "$PY" -m grok.fetch_mail
}

push() {
  git add grok/state 2>/dev/null
  git diff --cached --quiet && return 0
  git commit -q -m "grok paper: $1 $TODAY"
  for i in 1 2 3 4; do git pull --rebase --autostash -q && git push -q && return 0; sleep 8; done
  echo "push failed"
}

{
  echo "=== $(TZ=$TZ_IST date '+%F %T') IST  $MODE"
  case "$MODE" in
    prepare) pull
             from_mail
             "$PY" -m grok.engine run ;;
    run)     need_pull && pull
             from_mail
             sleep "${GROK_RUN_DELAY:-50}"      # let Yahoo finish the candle that just closed
             "$PY" -m grok.engine run ;;
    close)   pull
             from_mail
             "$PY" -m grok.engine close && touch "$HOME/grok-logs/.closed-$TODAY"
             push close ;;
    *)       echo "usage: run.sh auto|prepare|run|close" ;;
  esac
} >>"$LOG" 2>&1
