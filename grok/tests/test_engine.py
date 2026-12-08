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
    assert st2["start_after"] == "11:05", st2["start_after"]
    assert [(t["symbol"], t["entry_time"]) for t in st2["closed"]] == [("EARLY", "11:10"), ("LATE", "11:15")], st2["closed"]
    print("day book ok: first entry 10:45; late load starts", st2["start_after"])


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
    test_pause_and_last_entry()
    test_charges()
    print("ALL OK")
