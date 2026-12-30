"""Independent rule check of a live trading day (does not reuse the engine's trading code).

    python -m grok.audit --book night [--date 2026-12-09] [--state-url https://ai-trader.shringar.co.in/api/state]

Reads the live state from the dashboard API, the day's watchlist from grok/watchlists/, and Yahoo 5-minute
candles, then checks: who is allowed (Good results, room to target), every buy (candle closed above breakout,
<= 3% above, target >= 2% away, price = close + slippage, qty, slot limit, time window), every stop loss
(breakout vs invalidation, 5% cap), every exit (stop/target hit when it should be, nothing missed), and
signals that should have been bought but weren't.
"""
import argparse
import json
import math
import urllib.request
from datetime import date
from pathlib import Path

from . import config as C

ROOT = Path(__file__).resolve().parent.parent


def hm(s):
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def fmt(m):
    return f"{m // 60:02d}:{m % 60:02d}"


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", required=True, choices=list(C.BOOKS))
    ap.add_argument("--date", default=None)
    ap.add_argument("--state-url", default="https://ai-trader.shringar.co.in/api/state")
    a = ap.parse_args(argv)

    state = json.loads(urllib.request.urlopen(a.state_url, timeout=30).read())
    b = next(x for x in state["books"] if x["book"] == a.book)
    t = b["today"]
    day = a.date or t["date"]
    assert t and t["date"] == day, f"live state is for {t and t['date']}, not {day}"
    wl = json.loads((ROOT / "grok" / "watchlists" / f"{day}_{a.book}.json").read_text())
    rows = {r["symbol"]: r for r in wl["rows"]}
    trades = [dict(x, status="closed") for x in t["closed"]] + [dict(x, status="open") for x in t["open"]]
    upto = hm(t["processed_until"]) if t["processed_until"] else 0
    first = hm(C.BOOKS[a.book]["first_entry"])
    start_after = first - 5
    if t.get("start_after"):
        start_after = hm(t["start_after"])
    elif t.get("loaded_at"):
        start_after = max(start_after, hm(t["loaded_at"]) // 5 * 5)
    print(f"=== AUDIT {C.BOOKS[a.book]['label']} {day}: loaded {t.get('loaded_at')}, first candle after {fmt(start_after)}, "
          f"processed to {t['processed_until']}; {len(trades)} trades ({len(t['open'])} open, {len(t['closed'])} closed)")
    problems, notes = [], []

    # 1) eligibility, recomputed from the raw report rows
    def allowed(r):
        if r["group"] not in C.GROUPS:
            return False, "group"
        if r["result"] not in C.RESULTS_ALLOWED:
            return False, f"result {r['result']}"
        if not r["breakout"] or not r["target"]:
            return False, "levels missing"
        if r["target"] < r["breakout"] * (1 + C.MIN_TARGET_UPSIDE):
            return False, "target < breakout + 2%"
        if r["ref_price"] and r["ref_price"] >= r["target"]:
            return False, "already at target"
        return True, ""
    live_status = {w["symbol"]: w["status"] for w in t["watch"]}
    elig = {s for s, r in rows.items() if allowed(r)[0]}
    for s, r in rows.items():
        ok, why = allowed(r)
        if ok == (live_status.get(s) == "excluded"):
            problems.append(f"eligibility {s}: audit says {'allowed' if ok else 'excluded (' + why + ')'}, live says {live_status.get(s)}")
    print(f"[1] eligibility: {len(rows)} in report, {len(elig)} allowed "
          f"({sum(1 for r in rows.values() if r['result'] != 'Good')} not Good results, "
          f"{sum(1 for s, r in rows.items() if r['result'] == 'Good' and s not in elig)} Good but no room to target)")

    # candles
    from scanner import prices
    import pandas as pd
    syms = sorted(elig | {x["symbol"] for x in trades})
    frames = prices.download([rows[s]["ticker"] for s in syms], period="5d", interval="5m", batch=50, min_rows=1)
    candles = {}
    for s in syms:
        df = frames.get(rows[s]["ticker"])
        if df is None:
            notes.append(f"no candles for {s}")
            continue
        df = df[df.index.normalize() == pd.Timestamp(day)]
        candles[s] = {int(i.hour * 60 + i.minute) + 5: (float(r.Open), float(r.High), float(r.Low), float(r.Close))
                      for i, r in df.iterrows()}

    # 2) every buy and its stop/qty
    for x in trades:
        s, e, r = x["symbol"], hm(x["entry_time"]), rows[x["symbol"]]
        bo, inv, tgt = r["breakout"], r["invalidation"], r["target"]
        bar = candles.get(s, {}).get(e)
        chk = []
        if s not in elig:
            chk.append("stock not allowed")
        if not (start_after < e <= hm(C.LAST_ENTRY)):
            chk.append(f"bought at {x['entry_time']} outside the buy window")
        if bar is None:
            chk.append("no candle at entry time")
        else:
            c = bar[3]
            if abs(x["entry"] / (c * (1 + C.SLIPPAGE)) - 1) > 0.0015:
                chk.append(f"entry {x['entry']} vs candle close {c:.2f}+slippage ({(x['entry'] / (c * (1 + C.SLIPPAGE)) - 1) * 100:+.2f}%)")
            if not c > bo:
                chk.append(f"candle closed {c:.2f}, not above breakout {bo}")
            if c > bo * (1 + C.MAX_CHASE):
                chk.append(f"candle closed {(c / bo - 1) * 100:.2f}% above breakout (> 3%)")
            exp_stop = bo if c >= bo * (1 + C.STOP_AT_BREAKOUT_IF_ABOVE) else (inv or 0)
            exp_stop = max(exp_stop, x["entry"] * (1 - C.MAX_STOP))
            if abs(exp_stop - x["stop"]) > 0.02 * max(1, exp_stop / 100):
                chk.append(f"stop {x['stop']} but rule gives {exp_stop:.2f}")
        if tgt < x["entry"] * (1 + C.MIN_TARGET_UPSIDE) - 0.01:
            chk.append(f"target only {(tgt / x['entry'] - 1) * 100:.1f}% above entry")
        if x["target"] != tgt:
            chk.append(f"target {x['target']} differs from report {tgt}")
        if x["qty"] != math.floor(C.POSITION_SIZE / x["entry"]):
            chk.append(f"qty {x['qty']} vs {math.floor(C.POSITION_SIZE / x['entry'])}")
        above = (bar[3] / bo - 1) * 100 if bar else float("nan")
        line = (f"    {s:11} {x['entry_time']} buy {x['entry']:>10,.2f} (close {above:+.2f}% vs bo {bo:,.2f}) qty {x['qty']:>4} "
                f"stop {x['stop']:>10,.2f} [{x['stop_rule']}] target {tgt:>10,.2f} ({(tgt / x['entry'] - 1) * 100:+.1f}%)")
        print(line + ("" if not chk else "   <-- " + "; ".join(chk)))
        problems += [f"buy {s} {x['entry_time']}: {m}" for m in chk]

    # 3) exits: first candle after entry that touches stop or target
    for x in trades:
        s, e = x["symbol"], hm(x["entry_time"])
        end = hm(x["exit_time"]) if x["status"] == "closed" else upto
        exp = None
        for m in range(e + 5, end + 1, 5):
            bar = candles.get(s, {}).get(m)
            if not bar:
                continue
            if bar[2] <= x["stop"]:
                exp = ("stop", m)
                break
            if bar[1] >= x["target"]:
                exp = ("target", m)
                break
        if x["status"] == "open" and exp:
            problems.append(f"exit {s}: {exp[0]} touched at {fmt(exp[1])} but position still open")
        if x["status"] == "closed":
            got = (x["reason"].split()[0], hm(x["exit_time"]))
            if exp and (exp[0], exp[1]) != got:
                problems.append(f"exit {s}: audit expects {exp[0]} at {fmt(exp[1])}, live {x['reason']} at {x['exit_time']}")
    print(f"[3] exits checked for {len(trades)} trades")

    # 4) signals: at every candle, who should have been bought vs who was bought
    last_exit = {}
    missed, extra = [], []
    for m in range(start_after + 5, min(upto, hm(C.LAST_ENTRY)) + 1, 5):
        held = [x for x in trades if hm(x["entry_time"]) < m and (x["status"] == "open" or hm(x["exit_time"]) > m)]
        held_syms = {x["symbol"] for x in held}
        bought_now = {x["symbol"] for x in trades if hm(x["entry_time"]) == m}
        sig = []
        for s in elig:
            bar = candles.get(s, {}).get(m)
            if s in held_syms or not bar:
                continue
            # re-entry needs a close at/below breakout after the last exit
            prev = [x for x in trades if x["symbol"] == s and x["status"] == "closed" and hm(x["exit_time"]) <= m]
            if prev:
                ex = max(hm(x["exit_time"]) for x in prev)
                if not any(candles[s].get(k, (0, 0, 0, 1e18))[3] <= rows[s]["breakout"] for k in range(ex, m, 5)):
                    continue
            c, bo, tgt = bar[3], rows[s]["breakout"], rows[s]["target"]
            if c > bo and c <= bo * (1 + C.MAX_CHASE) and tgt >= c * (1 + C.SLIPPAGE) * (1 + C.MIN_TARGET_UPSIDE):
                sig.append((tgt / (c * (1 + C.SLIPPAGE)) - 1, s))
        free = C.SLOTS - len(held)
        should = {s for _, s in sorted(sig, reverse=True)[:max(free, 0)]}
        if b.get("paused"):
            should = set()
        for s in should - bought_now:
            missed.append(f"{fmt(m)} {s}")
        for s in bought_now - should:
            extra.append(f"{fmt(m)} {s}")
        if len(held) + len(bought_now) > C.SLOTS:
            problems.append(f"slots: {len(held) + len(bought_now)} positions at {fmt(m)}")
    if missed:
        problems.append("signals not bought: " + ", ".join(missed))
    if extra:
        problems.append("bought without a signal (by audit candles): " + ", ".join(extra))
    print(f"[4] signal walk {fmt(start_after + 5)}-{fmt(min(upto, hm(C.LAST_ENTRY)))}: missed {len(missed)}, unexpected {len(extra)}")

    for n in notes:
        print("note:", n)
    print("RESULT:", "ALL RULES OK" if not problems else f"{len(problems)} issue(s)")
    for p in problems:
        print("  -", p)


if __name__ == "__main__":
    main()
