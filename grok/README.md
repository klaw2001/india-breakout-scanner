# Grokbot paper trading (Setups A and B)

Two intraday paper-trading setups driven by Shravan's Grokbot "India Breakout Scan" emails, separate from
the existing `paper/` trader. Each setup has ₹10 lakh, 10 slots of ₹1 lakh, no leverage, and nothing is
carried overnight.

| | Setup A · Night report | Setup B · Day report |
|---|---|---|
| Report | daily scan of the previous close, arrives ~03:15 | intraday scan, arrives ~10:00–10:30 |
| Claude scheduled task reads it | ~04:25 | ~10:27 (waits for it until 11:15) |
| First buy | close of the 09:15–09:20 candle | close of the 10:40–10:45 candle |
| Last buy / sell everything | 14:45 / 15:15 | 14:45 / 15:15 |

```
~03:15  Grokbot emails the night report       ~10:06  Grokbot emails the day report
 04:25  Claude task: PDF -> grok/watchlists/<date>_night.json -> GitHub
 08:50  VPS: git pull, load Setup A             10:27  Claude task: PDF -> <date>_day.json -> GitHub
 09:15-15:15  VPS every 5 min: pull new watchlists, process closed 5-minute candles, both setups
 15:20  VPS: square off leftovers, ledger, summary, push grok/state to GitHub
```

## Rules (all numbers in `grok/config.py`)
- **Watchlist:** every stock in the report's four groups (above, on, within 1.5% below, 1.5–2% below)
  with a 🟢 **Good** result, whose target is at least 2% above the breakout and that was below its target
  in the report.
- **Buy:** a 5-minute candle closes above the daily breakout, not more than 3% above it, with the target
  still at least 2% above the buy price. A stock already above the breakout is bought on the first candle
  close. Fill = candle close + 0.05% slippage. Qty = ₹1,00,000 ÷ price. If more stocks trigger than there
  are free slots, the ones with the most room to target go first.
- **Stop:** the breakout level if bought ≥ 2% above it, otherwise the invalidation level, but never more
  than 5% below the buy price. **Target:** the report's target.
- **Sell:** stop (if a candle trades at/below it; at the open if it gaps through), target, or the close of
  the 15:15 candle. If stop and target are both touched in one candle, the stop is assumed.
- **Re-entry:** allowed after a candle closes back at/below the breakout and then closes above it again.
- **Charges:** Zerodha equity intraday (0.03%/₹20 brokerage, 0.025% STT on sell, 0.00307% NSE,
  ₹10/crore SEBI, 0.003% stamp on buy, 18% GST).
- **Late watchlist:** the day is still traded from the setup's normal start, on the real 5-minute candles, as if
  the list had been on time (never from before Grokbot's email was received). The dashboard marks it "Backfilled".
  Sessions missed in the last 5 trading days are filled in as soon as their watchlist is in the repo. The version
  that started late, if there was one, is kept in `grok/state/<book>/late_start/`. Off switch: `BACKFILL` in config.
- **Pause** (button in the web app): no new buys for that setup; open positions are still managed.

## Files
- `grok/reports/<date>_<book>.pdf`: the Grokbot PDF each setup used
- `grok/watchlists/<date>_<book>.json`: what the parser read from it (pushed by the Claude tasks)
- `grok/state/<book>/days/<date>.json`: the day's full state: watchlist, positions, trades, skipped signals
- `grok/state/<book>/ledger.csv`: every closed trade; `summary.json`: running totals and day-by-day equity

## Server setup (once, on the VPS, ~5 minutes)
Uses its own copy of the repo (`~/grok-paper`), so it never touches the existing trader in
`~/india-breakout-scanner`. It reuses that trader's GitHub deploy key (`github-breakout`).

```bash
git clone github-breakout:klaw2001/india-breakout-scanner.git ~/grok-paper
bash ~/grok-paper/grok/setup_server.sh
```
This creates `~/grok-venv`, adds the cron line `*/5 * * * * ~/grok-paper/grok/run.sh auto`, starts the
web app as the `grok-web` service on port 8090, and runs a smoke test. It prints the dashboard link
(`http://<server-ip>:8090`). If the link doesn't open, allow TCP 8090 in your VPS provider's firewall.

### Your own domain with HTTPS (optional)
With an A record for the subdomain pointing at the server and ports 80/443 open:
```bash
bash ~/grok-paper/grok/setup_domain.sh ai-trader.shringar.co.in you@example.com
```
It adds an nginx site (installing nginx if nothing is on port 80; other nginx sites are left alone), gets a free
Let's Encrypt certificate that renews itself, and makes the app listen on 127.0.0.1 only, so from then on the
dashboard is at `https://ai-trader.shringar.co.in` and the bare `:8090` address stops working.

### Backup when a Claude task doesn't run (optional, once)
`bash ~/grok-paper/grok/setup_mail.sh` asks for a Google app password (stored only on the server, in
`~/.grok-mail.env`). From then on, if a watchlist is missing at 08:50 (A) or 10:40 (B), the server reads
Grokbot's email itself. With `~/.paper.env` set, it also sends one Telegram alert if a list is still missing at
09:20 (A) or 11:20 (B).

## Useful commands (on the server)
```bash
tail -f ~/grok-logs/$(TZ=IST-5:30 date +%F).log                 # today's activity
cd ~/grok-paper && ~/grok-venv/bin/python -m grok.engine check   # data feed OK?
~/grok-venv/bin/python -m grok.engine replay --book night --date 2026-12-08   # replay a past day (Yahoo keeps ~60 days)
~/grok-venv/bin/python -m grok.engine backfill --date 2026-12-29                # fill in one missed session
systemctl restart grok-web                                        # restart the web app
cd ~/grok-paper && git pull                                       # pick up rule changes (cron also pulls)
```
To parse a report by hand: `python3 -m grok.parse_report --book day --pdf <file.pdf> --print`.
Tests: `python3 -m grok.tests.test_engine`.
