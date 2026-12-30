# Runbook for the scheduled tasks: Grokbot report → watchlist

Two Claude scheduled tasks use this. `BOOK=night` runs at ~04:25 IST (Setup A, trades from 09:20).
`BOOK=day` runs at ~10:27 IST (Setup B, trades from 10:45). Each one only turns Grokbot's emailed PDF
into `grok/watchlists/<today>_<BOOK>.json` and pushes it. The VPS picks the file up on its next 5-minute
run and does the trading. Keep it lean: don't explore or change code. **On success, send nothing.**

Work in the repo root (`/home/claude/india-breakout-scanner`). TODAY = today's date in India (YYYY-MM-DD).

## 0. Trading day?
`python3 -m grok.config`. If it prints `NO TRADING`, stop and send nothing.

## 1. Find the email (Gmail search_threads, default view)
- night: `from:shravan@rosewood.ae subject:"Breakout Scan" -subject:Intraday -subject:Live newer_than:4d`
- day:   `from:shravan@rosewood.ae subject:"Breakout Scan" {subject:Intraday subject:Live} newer_than:1d`

Grokbot changes its wording now and then (the day report was "(Intraday)" until 8 Dec, "(Live prices)" from
9 Dec). If nothing matches, search `from:shravan@rosewood.ae subject:"Breakout Scan" newer_than:2d` and tell
them apart by the subject: the **day** report has a clock time ("11:03 IST") and says Intraday/Live; the
**night** report has only a date.

Take the **newest** thread. From it note the message id, the `date` field, and the date in the subject.
For day: the subject date must be TODAY. For night: it must be the last trading day before TODAY
(the parser checks this too).

**Not there yet?**
- night: search again every 10 minutes (`sleep 600`), at most 3 more times.
- day: search again every 5 minutes (`sleep 300`) until 11:15 IST.

Still nothing: send ONE message with SendUserMessage, e.g. "Setup A: Grokbot's night report hadn't
arrived by 05:05 IST, so Setup A isn't trading yet; it will be filled in from 09:20 once the report is in." (Setup B: "...by 11:15 IST...
from 10:45..."). Then stop.

## 2. Download the PDF
Call Gmail `download_gmail_attachment` with **only the message id** (the PDF is the email's only attachment;
its file name changes, e.g. `India_Breakout_Scan_2026-12-08.pdf`, `India_Breakout_Scan_2026-12-09_live_1103.pdf`).
If the tool lists several attachments instead, call it again with the `attachmentIndex` of the PDF. The result says where the file was saved (`.../mcp-Gmail-blob-....pdf`). Copy it:

```bash
mkdir -p grok/reports && cp "<saved path>" grok/reports/<TODAY>_<BOOK>.pdf
```

## 3. Parse
```bash
python3 -m grok.parse_report --book <BOOK> --pdf grok/reports/<TODAY>_<BOOK>.pdf --received "<email date field>"
```
It prints one `OK ...` line. The parser reads both of Grokbot's layouts so far (table rows, and bullet rows
from 9 Dec 2026). If it exits with an error, send ONE short message with its first error
line (e.g. "Setup B: today's Grokbot report couldn't be read: group above: heading says 26 rows, parsed 25"),
then stop. Do not edit the PDF, the parser or the JSON by hand.

## 4. Commit and push
```bash
git add grok/reports/<TODAY>_<BOOK>.pdf grok/watchlists/<TODAY>_<BOOK>.json
git commit -q -m "grok: <BOOK> watchlist <TODAY>"
for i in 1 2 3; do git pull --rebase -q && git -c push.negotiate=true push -q && break; sleep 5; done
```
If the push still fails, send ONE short message saying so. Otherwise you are done (send nothing).
