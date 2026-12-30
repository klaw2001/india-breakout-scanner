"""Paper-trading engine for the two Grokbot setups (5-minute candles, intraday only).

    python -m grok.engine run        # every 5 min in market hours: load watchlists, process closed candles
    python -m grok.engine close      # after 15:15: square off leftovers, ledger, summary
    python -m grok.engine backfill   # fill sessions a setup missed or started late (also happens by itself in run/close)
    python -m grok.engine check      # smoke test on the server (Yahoo 5-minute data)
    python -m grok.engine replay --book night --date 2026-12-08 [--watchlist grok/watchlists/2026-12-08_night.json]

Setup A ("night") trades the overnight report from 09:20; setup B ("day") trades the ~10:30 report from 10:45.
Each setup has its own ₹10 lakh, 10 slots of ₹1 lakh, and its own files under grok/state/<book>/.

Rules (numbers in grok/config.py):
  watchlist  every stock in the report's four groups with a 🟢 Good result whose target is at least 2% above
             the breakout and that was below its target in the report
  entry      a completed 5-minute candle closes above the daily breakout, not more than 3% above it, and the
             target is at least 2% above the buy price. Buy at that close + slippage. If more stocks trigger
             than there are free slots, the ones with the most room to target go first.
  stop       breakout level if bought >= 2% above the breakout, otherwise the invalidation level; never more
             than 5% below the buy price
  exit       stop if a candle trades at/below it (gap: at the open), target if it trades at/above it (stop wins
             if both happen in one candle), otherwise sold at the close of the 15:15 candle
  re-entry   allowed after a candle closes back at/below the breakout
"""
import argparse
import csv
import json
import math
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from . import config as C

ROOT = Path(__file__).resolve().parent.parent
GROK = ROOT / "grok"
WATCHLISTS = GROK / "watchlists"
LOCAL = GROK / "local"                 # not in git: watchlists the server read from Gmail itself (grok/fetch_mail.py)
STATE = GROK / "state"
CONTROL = GROK / "control.json"
LEDGER_COLS = ["date", "book", "symbol", "name", "group", "entry_time", "entry", "qty", "stop", "stop_rule",
               "target", "exit_time", "exit", "reason", "gross", "charges", "net", "pct"]


# ---------------------------------------------------------------- small helpers
def hm(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def fmt(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def now_ist() -> datetime:
    return datetime.now(C.IST).replace(tzinfo=None)


def inr(x) -> str:
    return f"₹{x:,.2f}"


def charges(buy_val: float, sell_val: float) -> float:
    brk = min(C.BROKERAGE_FLAT, C.BROKERAGE_PCT * buy_val) + min(C.BROKERAGE_FLAT, C.BROKERAGE_PCT * sell_val)
    txn = C.EXCHANGE_TXN * (buy_val + sell_val)
    sebi = C.SEBI_PER_CRORE / 1e7 * (buy_val + sell_val)
    total = brk + C.STT_SELL * sell_val + txn + sebi + C.STAMP_BUY * buy_val + C.GST * (brk + txn + sebi)
    return round(total, 2)


def book_dir(book: str) -> Path:
    return STATE / book


def day_file(book: str, day, replay=False) -> Path:
    return book_dir(book) / ("replays" if replay else "days") / f"{day}.json"


def watchlist_file(book: str, day) -> Path:
    p = WATCHLISTS / f"{day}_{book}.json"
    q = LOCAL / p.name
    return q if q.exists() and not p.exists() else p


def save(obj, path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1, default=str, ensure_ascii=False))
    os.replace(tmp, path)                      # atomic: the web app never reads half a file


def load_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def control() -> dict:
    return load_json(CONTROL, {}) or {}


def is_paused(book: str) -> bool:
    return bool(control().get(book, {}).get("paused"))


# ---------------------------------------------------------------- watchlist -> state
def eligibility(r: dict):
    """Why a report row can never be traded today, or None if it can."""
    if r.get("group") not in C.GROUPS:
        return f"group {r.get('group')} not traded"
    if r.get("result") not in C.RESULTS_ALLOWED:
        return f"results: {r.get('result')}"
    bo, tgt, px = r.get("breakout"), r.get("target"), r.get("ref_price")
    if not bo or not tgt:
        return "levels: breakout or target missing"
    if tgt < bo * (1 + C.MIN_TARGET_UPSIDE):
        return f"target: {tgt:,.2f} is only {(tgt / bo - 1) * 100:+.1f}% vs breakout"
    if px and px >= tgt:
        return "target: already at/above target in the report"
    return None


def _floor(t) -> int:
    return (t.hour * 60 + t.minute) // C.CANDLE_MINUTES * C.CANDLE_MINUTES


def proper_start(book: str, day, wl: dict) -> int:
    """Minutes after which this setup may trade: its normal start, but never before the report was received."""
    start = hm(C.BOOKS[book]["first_entry"]) - C.CANDLE_MINUTES   # first candle processed is the one ending first_entry
    try:
        got = datetime.fromisoformat(str(wl["meta"]["email_received"]).replace("Z", "+00:00"))
        got = got.astimezone(C.IST) if got.tzinfo else got
    except (KeyError, ValueError):
        return start
    return max(start, _floor(got)) if str(got.date()) == str(day) else start


def new_state(book: str, day, wl: dict, loaded_at=None) -> dict:
    start_after, backfilled = proper_start(book, day, wl), None
    if loaded_at is not None:
        load = _floor(loaded_at) if str(loaded_at.date()) == str(day) else hm(C.SQUARE_OFF)   # filled in on a later day
        if load > start_after:                              # loaded late
            if C.BACKFILL:
                backfilled = fmt(min(load, hm(C.SQUARE_OFF)))   # candles up to here are filled in from price history
            else:
                start_after = load
    watch = []
    for r in wl["rows"]:
        why = eligibility(r)
        watch.append(dict(symbol=r["symbol"], name=r["name"], ticker=r["ticker"], group=r["group"],
                          ref_price=r.get("ref_price"), breakout=r.get("breakout"), invalidation=r.get("invalidation"),
                          target=r.get("target"), result=r.get("result"), result_note=r.get("result_note", ""),
                          eligible=why is None, excluded=why, armed=True, entries=0, last=None, last_time=None))
    m = wl["meta"]
    return dict(date=str(day), book=book, label=C.BOOKS[book]["label"], status="open",
                report=dict(kind=m.get("report_kind"), as_of=m.get("report_as_of"), received=m.get("email_received"),
                            stocks=len(wl["rows"]), results=m.get("results")),
                capital=C.CAPITAL, slots=C.SLOTS, position_size=C.POSITION_SIZE,
                loaded_at=(loaded_at.strftime("%H:%M") if loaded_at else None), start_after=fmt(start_after),
                backfilled_until=backfilled, processed_until=None, watch=watch, open={}, closed=[], skipped=[], events=[])


# ---------------------------------------------------------------- candles
def fetch_candles(tickers, day, now=None, period="5d", log=None):
    """{ticker: DataFrame[Open, High, Low, Close, Volume]} of today's completed 5-minute candles (index = start, IST)."""
    import pandas as pd
    from scanner import prices          # imported here so tests and the web app don't need yfinance
    frames = prices.download(list(tickers), period=period, interval=f"{C.CANDLE_MINUTES}m", batch=50, min_rows=1, log=log)
    out = {}
    step = pd.Timedelta(minutes=C.CANDLE_MINUTES)
    for t, df in frames.items():
        d = df[df.index.normalize() == pd.Timestamp(day)]
        mm = d.index.hour * 60 + d.index.minute
        d = d[(mm >= hm("09:15")) & (mm < hm("15:30"))]
        if now is not None:
            d = d[d.index + step <= pd.Timestamp(now)]
        if len(d):
            out[t] = d
    return out


def _bar(df, end_min: int, day: str):
    import pandas as pd
    if df is None:
        return None
    start = pd.Timestamp(f"{day} {fmt(end_min - C.CANDLE_MINUTES)}")
    return df.loc[start] if start in df.index else None


# ---------------------------------------------------------------- trading
def _event(st, ev, stamp, text):
    st["events"].append(dict(time=stamp, text=text))
    ev.append(f"[{C.BOOKS[st['book']]['short']}] {text}")


def _skip(st, w, stamp, reason):
    key = (w["symbol"], reason.split(":")[0])
    if any((s["symbol"], s["reason"].split(":")[0]) == key for s in st["skipped"]):
        return
    st["skipped"].append(dict(symbol=w["symbol"], time=stamp, reason=reason))


def stop_for(w, close, entry):
    if close >= w["breakout"] * (1 + C.STOP_AT_BREAKOUT_IF_ABOVE):
        stop, rule = w["breakout"], "breakout"
    else:
        stop, rule = (w["invalidation"] or 0), "invalidation"
    floor = entry * (1 - C.MAX_STOP)
    if stop < floor:
        stop, rule = floor, f"cap {C.MAX_STOP * 100:.0f}%"
    return round(stop, 2), rule


def _open(st, w, close, stamp, ev):
    entry = close * (1 + C.SLIPPAGE)
    qty = math.floor(C.POSITION_SIZE / entry)
    if qty < 1:
        _skip(st, w, stamp, f"size: one share costs more than {inr(C.POSITION_SIZE)}")
        return False
    stop, rule = stop_for(w, close, entry)
    if stop >= entry:
        _skip(st, w, stamp, "stop: stop is not below the buy price")
        return False
    st["open"][w["symbol"]] = dict(symbol=w["symbol"], name=w["name"], ticker=w["ticker"], group=w["group"],
                                   entry_time=stamp, entry=round(entry, 2), qty=qty, stop=stop, stop_rule=rule,
                                   target=w["target"], breakout=w["breakout"], ltp=round(close, 2), ltp_time=stamp)
    w["entries"] += 1
    w["armed"] = False
    _event(st, ev, stamp, f"BUY {w['symbol']} {qty} @ {inr(entry)} | stop {inr(stop)} ({rule}) · target {inr(w['target'])}")
    return True


def _close(st, sym, px, stamp, reason, ev):
    p = st["open"].pop(sym)
    px = round(float(px), 2)
    buy, sell = p["entry"] * p["qty"], px * p["qty"]
    gross = round(sell - buy, 2)
    ch = charges(buy, sell)
    t = dict(p, exit_time=stamp, exit=px, reason=reason, gross=gross, charges=ch, net=round(gross - ch, 2),
             pct=round((px / p["entry"] - 1) * 100, 2))
    t.pop("ltp", None), t.pop("ltp_time", None)
    st["closed"].append(t)
    _event(st, ev, stamp, f"SELL {sym} @ {inr(px)} ({reason}) | net {inr(t['net'])} ({t['pct']:+.2f}%)")


def process(st: dict, candles: dict, paused=False) -> list:
    """Walk every completed candle after processed_until. Safe to call again with more candles."""
    ev = []
    if st["status"] != "open" or not candles:
        return ev
    day = st["date"]
    step = C.CANDLE_MINUTES
    by_ticker = {w["ticker"]: w for w in st["watch"]}
    # walk only up to the candle most tickers already have (Yahoo posts bars a little unevenly)
    last_ends = sorted(int(df.index[-1].hour * 60 + df.index[-1].minute) + step for df in candles.values())
    cutoff = last_ends[int(len(last_ends) * 0.2)] if len(last_ends) > 4 else last_ends[0]
    done = hm(st["processed_until"]) if st["processed_until"] else hm(st["start_after"])
    first, last_entry, sq = hm(C.BOOKS[st["book"]]["first_entry"]), hm(C.LAST_ENTRY), hm(C.SQUARE_OFF)

    for e in range(done + step, min(cutoff, sq) + 1, step):
        stamp = fmt(e)
        bars = {t: _bar(candles.get(t), e, day) for t in by_ticker}

        # 1) exits for positions bought on earlier candles
        for sym, p in list(st["open"].items()):
            b = bars.get(p["ticker"])
            if b is None:
                continue
            p["ltp"], p["ltp_time"] = round(float(b.Close), 2), stamp
            if p["entry_time"] == stamp:
                continue
            if b.Low <= p["stop"]:
                _close(st, sym, min(b.Open, p["stop"]) * (1 - C.SLIPPAGE), stamp, "stop", ev)
            elif b.High >= p["target"]:
                _close(st, sym, max(b.Open, p["target"]) * (1 - C.SLIPPAGE), stamp, "target", ev)
            elif e == sq:
                _close(st, sym, b.Close * (1 - C.SLIPPAGE), stamp, "square-off", ev)

        if e == sq:
            for sym, p in list(st["open"].items()):      # no 15:15 bar for this stock: last known price
                _close(st, sym, p["ltp"] * (1 - C.SLIPPAGE), stamp, "square-off", ev)
            st["processed_until"], st["status"] = stamp, "closed"
            break

        # 2) bookkeeping: last price, re-arm after a close back at/below the breakout
        for t, w in by_ticker.items():
            b = bars.get(t)
            if b is None:
                continue
            w["last"], w["last_time"] = round(float(b.Close), 2), stamp
            if not w["armed"] and w["symbol"] not in st["open"] and C.REENTRY and b.Close <= w["breakout"]:
                w["armed"] = True

        # 3) entries
        if first <= e <= last_entry and not paused:
            cands = []
            for t, w in by_ticker.items():
                b = bars.get(t)
                if not w["eligible"] or not w["armed"] or w["symbol"] in st["open"] or b is None:
                    continue
                c = float(b.Close)
                if c <= w["breakout"]:
                    continue
                entry = c * (1 + C.SLIPPAGE)
                if c > w["breakout"] * (1 + C.MAX_CHASE):
                    _skip(st, w, stamp, f"chase: closed {(c / w['breakout'] - 1) * 100:.1f}% above breakout (max {C.MAX_CHASE * 100:.0f}%)")
                    continue
                room = w["target"] / entry - 1
                if room < C.MIN_TARGET_UPSIDE:
                    _skip(st, w, stamp, f"target: only {room * 100:.1f}% left to target")
                    continue
                cands.append((room, w, c))
            for room, w, c in sorted(cands, key=lambda x: -x[0]):
                if len(st["open"]) >= C.SLOTS:
                    _skip(st, w, stamp, f"slots: all {C.SLOTS} slots in use")
                    continue
                _open(st, w, c, stamp, ev)
        st["processed_until"] = stamp
    return ev


def force_square_off(st, ev):
    """End-of-day fallback when the 15:15 candle never arrived."""
    stamp = st["processed_until"] or C.SQUARE_OFF
    for sym, p in list(st["open"].items()):
        _close(st, sym, p["ltp"] * (1 - C.SLIPPAGE), stamp, "square-off (late data)", ev)
    st["status"] = "closed"


# ---------------------------------------------------------------- ledger & summary
def append_ledger(st):
    path = book_dir(st["book"]) / "ledger.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    have = set()
    if path.exists():
        with path.open() as f:
            have = {(r["date"], r["symbol"], r["entry_time"]) for r in csv.DictReader(f)}
    new = not path.exists()
    with path.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=LEDGER_COLS, extrasaction="ignore")
        if new:
            w.writeheader()
        for t in st["closed"]:
            if (st["date"], t["symbol"], t["entry_time"]) in have:
                continue
            w.writerow(dict(t, date=st["date"], book=st["book"]))


def drop_from_ledger(book: str, day):
    """Remove a session's trades before it is filled in again, so nothing is counted twice."""
    path = book_dir(book) / "ledger.csv"
    if not path.exists():
        return
    with path.open() as f:
        rows = [r for r in csv.DictReader(f) if r["date"] != str(day)]
    _write_ledger(path, rows)


def sort_ledger(book: str):
    path = book_dir(book) / "ledger.csv"
    if path.exists():
        with path.open() as f:
            rows = sorted(csv.DictReader(f), key=lambda r: r["date"])      # stable: keeps the order within a day
        _write_ledger(path, rows)


def _write_ledger(path: Path, rows: list):
    tmp = path.with_suffix(".csv.tmp")
    with tmp.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=LEDGER_COLS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, path)


def rebuild_summary(book: str) -> dict:
    path = book_dir(book) / "ledger.csv"
    days = {}
    trades = []
    if path.exists():
        with path.open() as f:
            for r in csv.DictReader(f):
                r["net"], r["gross"], r["charges"] = float(r["net"]), float(r["gross"]), float(r["charges"])
                trades.append(r)
    for p in sorted((book_dir(book) / "days").glob("*.json")):
        st = load_json(p, {})
        if st.get("status") in ("closed",):
            d = days.setdefault(st["date"], dict(date=st["date"], trades=0, wins=0, net=0.0))
            if st.get("backfilled_until"):
                d["backfilled"] = st["backfilled_until"]
    for t in trades:
        d = days.setdefault(t["date"], dict(date=t["date"], trades=0, wins=0, net=0.0))
        d["trades"] += 1
        d["wins"] += t["net"] > 0
        d["net"] = round(d["net"] + t["net"], 2)
    daily, eq, peak, dd = [], C.CAPITAL, C.CAPITAL, 0.0
    for d in sorted(days.values(), key=lambda x: x["date"]):
        eq = round(eq + d["net"], 2)
        peak = max(peak, eq)
        dd = min(dd, (eq - peak) / peak * 100)
        daily.append(dict(d, equity=eq))
    wins = [t for t in trades if t["net"] > 0]
    losses = [t for t in trades if t["net"] <= 0]
    reasons = {}
    for t in trades:
        reasons[t["reason"]] = reasons.get(t["reason"], 0) + 1
    s = dict(book=book, label=C.BOOKS[book]["label"], updated=now_ist().strftime("%Y-%m-%d %H:%M IST"),
             capital=C.CAPITAL, equity=eq, net=round(sum(t["net"] for t in trades), 2),
             gross=round(sum(t["gross"] for t in trades), 2), charges=round(sum(t["charges"] for t in trades), 2),
             days=len(daily), trades=len(trades), wins=len(wins), losses=len(losses),
             win_rate=round(len(wins) / len(trades) * 100, 1) if trades else None,
             avg_win=round(sum(t["net"] for t in wins) / len(wins), 2) if wins else None,
             avg_loss=round(sum(t["net"] for t in losses) / len(losses), 2) if losses else None,
             profit_factor=(round(sum(t["net"] for t in wins) / -sum(t["net"] for t in losses), 2)
                            if losses and sum(t["net"] for t in losses) < 0 else None),
             max_drawdown_pct=round(dd, 2), by_reason=reasons, daily=daily)
    save(s, book_dir(book) / "summary.json")
    return s


# ---------------------------------------------------------------- commands
def ensure_state(book, day, now=None):
    """Today's state for a book: existing file, or a new one if the watchlist has arrived. None if no watchlist yet."""
    path = day_file(book, day)
    st = load_json(path)
    wl = load_json(watchlist_file(book, day))
    if st and not (wl and needs_backfill(st, book, day, wl)):
        return st
    if not wl:
        return None
    redone = None
    if st and st.get("loaded_at"):                          # started late under the old rule: keep that version, redo the day
        save(st, book_dir(book) / "late_start" / f"{day}.json")
        redone = fmt(min(_floor(now or now_ist()), hm(C.SQUARE_OFF)))
        now = datetime.combine(date.fromisoformat(str(day)), datetime.strptime(st["loaded_at"], "%H:%M").time())
    st = new_state(book, day, wl, loaded_at=now)
    st["backfilled_until"] = redone or st["backfilled_until"]
    save(st, path)
    n = sum(1 for w in st["watch"] if w["eligible"])
    print(f"[{C.BOOKS[book]['short']}] {day}: watchlist loaded at {st['loaded_at']}: {len(st['watch'])} stocks in the report, "
          f"{n} tradeable; first candle after {st['start_after']}"
          + (f"; filling in {st['start_after']}-{st['backfilled_until']} from price history" if st["backfilled_until"] else ""))
    return st


def needs_backfill(st, book, day, wl) -> bool:
    """A session that was never traded although its watchlist exists now, or that started later than it should have."""
    if not C.BACKFILL:
        return False
    if not st or st.get("status") == "no-report":
        return True
    return st.get("status") in ("open", "closed") and hm(st.get("start_after") or "00:00") > proper_start(book, day, wl)


def catch_up(today, days=None):
    """Fill earlier sessions a setup missed (no watchlist at the time) or started late, once their watchlist is here."""
    d, left = today, days or C.BACKFILL_DAYS
    while left > 0:
        d -= timedelta(days=1)
        if not C.is_trading_day(d):
            continue
        left -= 1
        for b in C.BOOKS:
            wl = load_json(watchlist_file(b, d))
            if wl and needs_backfill(load_json(day_file(b, d)), b, d, wl):
                try:
                    backfill_day(b, d, wl)
                except Exception as e:  # noqa: BLE001  (an old session must never stop today's trading)
                    print(f"[{C.BOOKS[b]['short']}] {d}: could not fill in this session: {e}")


def backfill_day(book, day, wl):
    """Trade a finished session from its normal start on the real 5-minute candles and put it in the ledger."""
    old = load_json(day_file(book, day))
    st = new_state(book, day, wl, loaded_at=now_ist())
    tickers = [w["ticker"] for w in st["watch"] if w["eligible"]]
    age = (now_ist().date() - day).days
    candles = fetch_candles(tickers, day, period="5d" if age < 4 else ("1mo" if age < 25 else "60d")) if tickers else {}
    if len(candles) < 0.8 * len(tickers):
        raise RuntimeError(f"candles for only {len(candles)} of {len(tickers)} stocks")
    ev = process(st, candles)
    if st["status"] == "open":
        force_square_off(st, ev)
    st["updated"] = now_ist().strftime("%Y-%m-%d %H:%M")
    if old and old.get("loaded_at"):
        save(old, book_dir(book) / "late_start" / f"{day}.json")
    save(st, day_file(book, day))
    drop_from_ledger(book, day)
    append_ledger(st)
    sort_ledger(book)
    rebuild_summary(book)
    print(f"[{C.BOOKS[book]['short']}] {day}: session filled in from price history\n{day_report(st)}")


def alert_missing(book, day, now):
    """One Telegram message per setup and day when its watchlist hasn't come (needs ~/.paper.env, like the other trader)."""
    limit = "09:20" if book == "night" else "11:20"
    mark = LOCAL / f"alert-{day}-{book}"
    if now.hour * 60 + now.minute < hm(limit) or mark.exists():
        return
    try:
        from paper.notify import send
        ok = send(f"⚠️ {C.BOOKS[book]['label']}: no watchlist by {limit} today, so nothing is trading. "
                  f"Check the Claude scheduled task. Once the list arrives, the day is filled in from the normal start.")
    except Exception:  # noqa: BLE001
        ok = False
    if ok:
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.write_text(now.strftime("%H:%M"))


def cmd_run(day):
    now = now_ist()
    books = {b: ensure_state(b, day, now) for b in C.BOOKS}
    live = {b: st for b, st in books.items() if st and st["status"] == "open"}
    for b, st in books.items():
        if st is None:
            print(f"[{C.BOOKS[b]['short']}] {day}: no watchlist yet")
            alert_missing(b, day, now)
    catch_up(day)
    if not live:
        return
    tickers = {w["ticker"] for st in live.values() for w in st["watch"] if w["eligible"] or w["symbol"] in st["open"]}
    log = []
    candles = fetch_candles(sorted(tickers), day, now=now, log=log) if tickers else {}
    for b, st in live.items():
        if not candles:
            if now.hour * 60 + now.minute >= hm("11:30"):
                st["status"] = "no-session"
                print(f"[{C.BOOKS[b]['short']}] {day}: no NSE candles by 11:30, treating it as a holiday")
            else:
                print(f"[{C.BOOKS[b]['short']}] {day}: no candles yet ({'; '.join(log[-2:])})")
            save(st, day_file(b, day))
            continue
        ev = process(st, candles, paused=is_paused(b))
        st["updated"] = now.strftime("%H:%M:%S")
        save(st, day_file(b, day))
        for e in ev:
            print(e)
        print(f"[{C.BOOKS[b]['short']}] {day}: processed to {st['processed_until']} | open {len(st['open'])} | "
              f"closed {len(st['closed'])}{' | PAUSED' if is_paused(b) else ''}")


def day_report(st) -> str:
    net = sum(t["net"] for t in st["closed"])
    wins = sum(1 for t in st["closed"] if t["net"] > 0)
    lines = [f"{st['label']} {st['date']}: {len(st['closed'])} trades, {wins} winners, net {inr(net)}"]
    for t in st["closed"]:
        lines.append(f"  {t['symbol']}: {t['entry_time']} {inr(t['entry'])} -> {t['exit_time']} {inr(t['exit'])} "
                     f"{t['reason']} {inr(t['net'])}")
    return "\n".join(lines)


def cmd_close(day):
    for b in C.BOOKS:
        st = ensure_state(b, day, now_ist())
        if st is None or st["status"] == "no-report":
            save(dict(date=str(day), book=b, label=C.BOOKS[b]["label"], status="no-report", watch=[], open={},
                      closed=[], skipped=[], events=[]), day_file(b, day))
            print(f"[{C.BOOKS[b]['short']}] {day}: no report today, nothing traded")
            continue
        if st["status"] == "open":
            ev = []
            tickers = {w["ticker"] for w in st["watch"] if w["eligible"] or w["symbol"] in st["open"]}
            try:
                candles = fetch_candles(sorted(tickers), day, now=now_ist())
                ev += process(st, candles, paused=is_paused(b))
            except Exception as e:  # noqa: BLE001  (never leave positions open because of a data error)
                print(f"[{C.BOOKS[b]['short']}] candle fetch failed at close: {e}")
            if st["status"] == "open":
                force_square_off(st, ev)
            for e in ev:
                print(e)
        save(st, day_file(b, day))
        if st["status"] == "closed":
            append_ledger(st)
        s = rebuild_summary(b)
        print(day_report(st))
        if s.get("trades"):
            print(f"  since start: {s['trades']} trades over {s['days']} days, win rate {s['win_rate']}%, "
                  f"net {inr(s['net'])}, equity {inr(s['equity'])}")
    catch_up(day)


def cmd_replay(book, day, watchlist=None):
    wl_path = Path(watchlist) if watchlist else watchlist_file(book, day)
    wl = load_json(wl_path)
    if not wl:
        raise SystemExit(f"no watchlist at {wl_path}")
    st = new_state(book, day, wl)
    tickers = [w["ticker"] for w in st["watch"] if w["eligible"]]
    age = (date.today() - day).days
    candles = fetch_candles(tickers, day, period="5d" if age < 4 else ("1mo" if age < 25 else "60d"))
    if not candles:
        raise SystemExit(f"no 5-minute candles for {day}")
    ev = process(st, candles)
    if st["status"] == "open":
        force_square_off(st, ev)
    st["replay"] = dict(watchlist=str(wl_path), candles_for=len(candles))
    save(st, day_file(book, day, replay=True))
    print("\n".join(ev))
    print(day_report(st))
    print(f"tradeable {len(tickers)}, candles for {len(candles)}; skipped: "
          + "; ".join(f"{s['symbol']} {s['reason']}" for s in st["skipped"][:15]))
    return st


def cmd_check():
    import pandas as pd  # noqa: F401
    from scanner import prices
    frames = prices.download(["RELIANCE.NS", "HDFCBANK.NS", "INFY.NS"], period="5d",
                             interval=f"{C.CANDLE_MINUTES}m", min_rows=1)
    ok = bool(frames)
    if frames:
        print(f"yahoo {C.CANDLE_MINUTES}m: {len(frames)}/3 tickers, latest candle {max(df.index[-1] for df in frames.values())}  OK")
    else:
        print(f"yahoo {C.CANDLE_MINUTES}m: FAILED (no data)")
    print(f"clock: {now_ist():%Y-%m-%d %H:%M} IST; today is {'a trading day' if C.is_trading_day(now_ist().date()) else 'not a trading day'}")
    sys.exit(0 if ok else 1)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "close", "check", "replay", "backfill"])
    ap.add_argument("--date", help="YYYY-MM-DD (default: today IST)")
    ap.add_argument("--book", choices=list(C.BOOKS))
    ap.add_argument("--watchlist")
    a = ap.parse_args(argv)
    day = date.fromisoformat(a.date) if a.date else now_ist().date()
    if a.cmd in ("run", "close") and not C.is_trading_day(day):
        print(f"{day}: not a trading day")
        return
    if a.cmd == "replay" and not a.book:
        ap.error("replay needs --book")
    {"run": lambda: cmd_run(day), "close": lambda: cmd_close(day), "check": cmd_check,
     "backfill": lambda: catch_up(day + timedelta(days=1) if day < now_ist().date() else day, 1 if a.date else None),
     "replay": lambda: cmd_replay(a.book, day, a.watchlist)}[a.cmd]()


if __name__ == "__main__":
    main()
