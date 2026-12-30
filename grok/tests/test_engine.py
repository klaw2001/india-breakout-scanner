"""Synthetic-day tests for the engine rules.   python3 -m grok.tests.test_engine"""
import pandas as pd

from grok import config as C
from grok import engine as E

DAY = "2026-12-09"


def row(sym, bo=100.0, inv=90.0, tgt=120.0, px=99.0, result="Good", group="near1"):
    return dict(symbol=sym, name=sym.title(), ticker=f"{sym}.NS", group=group, ref_price=px, breakout=bo,
                invalidation=inv, target=tgt, result=result, result_note="")


def wl(rows):
    return dict(meta=dict(report_kind="daily", report_as_of="x", results={}), rows=rows)


def candles(path: dict, default=99.0):
    """path: {'HH:MM' (candle END): (open, high, low, close)} or a close price; other candles flat at `default`."""
    idx, data, last = [], [], default
    for m in range(E.hm("09:20"), E.hm("15:30") + 1, 5):
        end = E.fmt(m)
        v = path.get(end, last)
        o, h, l, c = v if isinstance(v, tuple) else (last, max(last, v), min(last, v), v)
        last = c
        idx.append(pd.Timestamp(f"{DAY} {E.fmt(m - 5)}"))
        data.append(dict(Open=o, High=h, Low=l, Close=c, Volume=1000))
    return pd.DataFrame(data, index=idx)


def run(book, rows, paths, paused=False, loaded_at=None):
    st = E.new_state(book, DAY, wl(rows), loaded_at=loaded_at)
    E.process(st, {f"{s}.NS": candles(p) for s, p in paths.items()}, paused=paused)
    return st


def test_rules():
    rows = [row("ALPHA"), row("BETA"), row("GAMMA"), row("INLINE", result="In-line"), row("CLOSE", tgt=101.5),
            row("ABOVE", px=125, tgt=120)]
    paths = {
        # first close above breakout (0.5%) -> buy 09:25; stop = invalidation capped at 5%; stopped 09:40;
        # closes back below 100 at 09:45 (re-armed); closes 101 at 10:00 -> re-entry; target 120 at 11:00
        "ALPHA": {"09:25": 100.5, "09:40": (100, 100, 94, 95), "09:45": 99.5, "10:00": 101.0,
                  "11:00": (110, 121, 110, 119)},
        # opens 2.5% above breakout -> bought on the first candle (09:20), stop = breakout 100; held to 15:15
        "BETA": {"09:20": (102, 102.6, 101.8, 102.5), "15:15": 104.0},
        # 4% above -> chase skip; pulls back to 101 at 10:30 -> buy
        "GAMMA": {"09:20": (103, 104.2, 103, 104.0), "10:30": (101.5, 101.5, 100.8, 101.0)},
        "INLINE": {"09:30": 101.0},
        "CLOSE": {"09:30": 100.5},
        "ABOVE": {"09:30": 101.0},
    }
    st = run("night", rows, paths)
    ex = {w["symbol"]: w["excluded"] for w in st["watch"]}
    assert ex["INLINE"].startswith("results") and ex["CLOSE"].startswith("target") and ex["ABOVE"].startswith("target"), ex
    tr = [(t["symbol"], t["entry_time"], t["exit_time"], t["reason"], t["stop_rule"]) for t in st["closed"]]
    assert tr[0] == ("BETA", "09:20", "15:15", "square-off", "breakout") or ("BETA", "09:20", "15:15", "square-off", "breakout") in tr, tr
    alpha = [t for t in st["closed"] if t["symbol"] == "ALPHA"]
    assert [(t["entry_time"], t["exit_time"], t["reason"]) for t in alpha] == [("09:25", "09:40", "stop"), ("10:00", "11:00", "target")], alpha
    a0 = alpha[0]
    assert a0["stop_rule"] == "cap 5%" and abs(a0["stop"] - round(100.5 * 1.0005 * 0.95, 2)) < 0.01, a0
    assert a0["qty"] == int(100_000 // (100.5 * 1.0005)), a0
    assert abs(alpha[1]["exit"] - 120 * (1 - C.SLIPPAGE)) < 0.01
    gamma = [t for t in st["closed"] if t["symbol"] == "GAMMA"]
    assert gamma and gamma[0]["entry_time"] == "10:30", gamma
    assert any(s["symbol"] == "GAMMA" and s["reason"].startswith("chase") for s in st["skipped"])
    assert st["status"] == "closed" and not st["open"]
    for t in st["closed"]:
        assert abs(t["net"] - (t["gross"] - E.charges(t["entry"] * t["qty"], t["exit"] * t["qty"]))) < 0.02
    print("rules ok:", tr)


def test_slots_and_ranking():
    rows = [row(f"S{i:02d}", tgt=110 + i) for i in range(12)]
    paths = {f"S{i:02d}": {"09:30": 100.5} for i in range(12)}
    st = run("night", rows, paths)
    bought = {t["symbol"] for t in st["closed"]}
    assert len(bought) == C.SLOTS, bought
    assert bought == {f"S{i:02d}" for i in range(2, 12)}, bought        # most room to target first
    assert sum(1 for s in st["skipped"] if s["reason"].startswith("slots")) == 2
    print("slots ok:", len(bought), "bought; lowest-upside two skipped")


def test_day_book_and_late_load():
    rows = [row("EARLY"), row("LATE")]
    paths = {"EARLY": {"10:20": 101.0}, "LATE": {"11:00": 99.0, "11:15": 101.0}}
    st = run("day", rows, paths)
    assert [(t["symbol"], t["entry_time"]) for t in st["closed"]] == [("EARLY", "10:45"), ("LATE", "11:15")], st["closed"]
    st2 = run("day", rows, paths, loaded_at=pd.Timestamp(f"{DAY} 11:07").to_pydatetime())
    assert st2["closed"] == st["closed"], "a late watchlist must give the same trades as an on-time one"
    assert st2["backfilled_until"] == "11:05" and st["backfilled_until"] is None
    # the report itself only came at 11:03: nothing may be bought before that, however late it is loaded
    w = wl(rows)
    w["meta"]["email_received"] = f"{DAY}T05:33:00Z"
    st3 = E.new_state("day", DAY, w, loaded_at=pd.Timestamp(f"{DAY} 13:00").to_pydatetime())
    E.process(st3, {f"{s}.NS": candles(p) for s, p in paths.items()})
    assert st3["start_after"] == "11:00" and [t["entry_time"] for t in st3["closed"]] == ["11:05", "11:15"], st3["closed"]
    print("day book ok: first entry 10:45; late load fills in the same trades; never before the report arrived")


def test_backfill_files():
    """Late start is redone from the morning, a missed session is filled in, and nothing is counted twice."""
    import json
    import tempfile
    from datetime import date, datetime
    from pathlib import Path
    keep = E.STATE, E.WATCHLISTS, E.LOCAL, E.fetch_candles, E.now_ist, C.BACKFILL
    quiet, E.alert_missing = E.alert_missing, lambda *a: None
    tmp = Path(tempfile.mkdtemp())
    E.STATE, E.WATCHLISTS, E.LOCAL = tmp / "state", tmp / "wl", tmp / "local"
    rows = [row("AAA"), row("BBB")]
    data = {"AAA.NS": candles({"09:20": 101.0, "15:15": 103.0}), "BBB.NS": candles({"12:00": 101.0, "15:15": 100.5})}
    E.fetch_candles = lambda t, day, now=None, **k: {
        s: d[d.index + pd.Timedelta(minutes=5) <= pd.Timestamp(now)] if now else d for s, d in data.items()}
    try:
        day = date.fromisoformat(DAY)
        E.save(wl(rows), E.WATCHLISTS / f"{DAY}_night.json")
        C.BACKFILL = False                                   # the old rule: loaded 11:40, so it buys at 11:45
        E.now_ist = lambda: datetime(2026, 12, 9, 11, 46)
        E.save(E.new_state("night", DAY, wl(rows), loaded_at=datetime(2026, 12, 9, 11, 40)), E.day_file("night", day))
        E.cmd_run(day)
        assert E.load_json(E.day_file("night", day))["open"]["AAA"]["entry_time"] == "11:45"
        C.BACKFILL = True                                    # the server gets the new code at 12:06
        E.now_ist = lambda: datetime(2026, 12, 9, 12, 6)
        E.cmd_run(day)
        st = E.load_json(E.day_file("night", day))
        assert {k: p["entry_time"] for k, p in st["open"].items()} == {"AAA": "09:20", "BBB": "12:00"}, st["open"]
        assert st["backfilled_until"] == "12:05" and st["loaded_at"] == "11:40"
        assert (E.book_dir("night") / "late_start" / f"{DAY}.json").exists()
        E.now_ist = lambda: datetime(2026, 12, 9, 15, 21)
        E.cmd_close(day)
        E.cmd_close(day)
        s = E.load_json(E.book_dir("night") / "summary.json")
        assert s["trades"] == 2 and s["days"] == 1 and s["daily"][0]["backfilled"] == "12:05", s
        assert E.load_json(E.day_file("day", day))["status"] == "no-report"
        E.save(wl(rows), E.WATCHLISTS / f"{DAY}_day.json")   # setup B's list turns up a day later
        E.now_ist = lambda: datetime(2026, 12, 10, 8, 50)
        for _ in range(2):
            E.catch_up(date(2026, 12, 10))
        s = E.load_json(E.book_dir("day") / "summary.json")
        assert s["trades"] == 2 and E.load_json(E.day_file("day", day))["closed"][0]["entry_time"] == "10:45", s
        assert json.loads((E.book_dir("night") / "summary.json").read_text())["trades"] == 2
        E.save(dict(meta={}, rows=[]), E.LOCAL / f"{DAY}_day.json")
        assert E.watchlist_file("day", DAY).parent == E.WATCHLISTS, "the list in git wins over the server's own"
    finally:
        E.STATE, E.WATCHLISTS, E.LOCAL, E.fetch_candles, E.now_ist, C.BACKFILL = keep
        E.alert_missing = quiet
    print("backfill ok: late start redone from 09:20, missed session filled in, no double counting")


def test_pause_and_last_entry():
    st = run("night", [row("LATEBUY")], {"LATEBUY": {"14:50": 101.0}})
    assert not st["closed"], "no buys after 14:45"
    st = run("night", [row("P")], {"P": {"09:30": 101.0}}, paused=True)
    assert not st["closed"], "paused book must not buy"
    print("pause + last entry ok")


def test_charges():
    c = E.charges(100_000, 100_000)
    expect = 20 + 20 + 25 + 6.14 + 0.2 + 3 + 0.18 * (40 + 6.14 + 0.2)
    assert abs(c - expect) < 0.02, (c, expect)
    print(f"charges ok: ₹1L round trip = ₹{c}")


if __name__ == "__main__":
    test_rules()
    test_slots_and_ranking()
    test_day_book_and_late_load()
    test_backfill_files()
    test_pause_and_last_entry()
    test_charges()
    print("ALL OK")
