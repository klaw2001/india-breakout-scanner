"""Small web app for the two Grokbot paper-trading setups. Standard library only.

    python3 -m grok.web [--port 8090] [--host 0.0.0.0]

GET  /            the dashboard (grok/dashboard.html)
GET  /api/state   everything the dashboard shows, as JSON
POST /api/pause   {"book": "night"|"day", "paused": true|false}  stop/allow NEW buys (open positions are still managed)
No login: anyone with the link can see it (paper trading only).
"""
import argparse
import csv
import json
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import config as C
from . import engine as E

PAGE = Path(__file__).resolve().parent / "dashboard.html"


def latest_day(book: str):
    today = E.now_ist().date()
    st = E.load_json(E.day_file(book, today))
    if st:
        return st, True
    days = sorted((E.book_dir(book) / "days").glob("*.json"))
    return (E.load_json(days[-1]) if days else None), False


def recent_trades(book: str, n=60):
    path = E.book_dir(book) / "ledger.csv"
    if not path.exists():
        return []
    with path.open() as f:
        rows = list(csv.DictReader(f))
    return rows[-n:][::-1]


def watch_status(w, st):
    if not w.get("eligible"):
        return "excluded", w.get("excluded") or ""
    if w["symbol"] in st.get("open", {}):
        return "holding", ""
    if w.get("entries") and not w.get("armed"):
        return "sold", "can re-enter after a close back below breakout"
    last = w.get("last")
    if last is not None and w.get("breakout"):
        return "waiting", f"{(last / w['breakout'] - 1) * 100:+.2f}% vs breakout"
    return "waiting", ""


def book_payload(book: str) -> dict:
    st, is_today = latest_day(book)
    ctl = E.control().get(book, {})
    out = dict(book=book, label=C.BOOKS[book]["label"], short=C.BOOKS[book]["short"],
               report=C.BOOKS[book]["report"], first_entry=C.BOOKS[book]["first_entry"],
               paused=bool(ctl.get("paused")), paused_at=ctl.get("at"),
               summary=E.load_json(E.book_dir(book) / "summary.json", {}) or {},
               recent=recent_trades(book), today=None, is_today=is_today)
    if st:
        opens = []
        for p in st.get("open", {}).values():
            ltp = p.get("ltp") or p["entry"]
            buy, sell = p["entry"] * p["qty"], ltp * (1 - C.SLIPPAGE) * p["qty"]     # as if sold now, after all costs
            net = round(sell - buy - E.charges(buy, sell), 2)
            opens.append(dict(p, unrealized=net, pct=round(net / buy * 100, 2)))
        realized = round(sum(t["net"] for t in st.get("closed", [])), 2)
        unreal = round(sum(o["unrealized"] for o in opens), 2)
        watch = []
        for w in st.get("watch", []):
            s, note = watch_status(w, st)
            watch.append(dict(symbol=w["symbol"], name=w["name"], group=w["group"], result=w.get("result"),
                              last=w.get("last"), last_time=w.get("last_time"), breakout=w.get("breakout"),
                              invalidation=w.get("invalidation"), target=w.get("target"), ref_price=w.get("ref_price"),
                              entries=w.get("entries", 0), status=s, note=note))
        order = {"holding": 0, "waiting": 1, "sold": 2, "excluded": 3}
        watch.sort(key=lambda x: (order[x["status"]], x["symbol"]))
        out["today"] = dict(date=st["date"], status=st["status"], report=st.get("report"),
                            loaded_at=st.get("loaded_at"), start_after=st.get("start_after"),
                            backfilled_until=st.get("backfilled_until"), processed_until=st.get("processed_until"),
                            updated=st.get("updated"), open=opens, closed=st.get("closed", []),
                            realized=realized, unrealized=unreal, watch=watch,
                            skipped=st.get("skipped", [])[-60:], events=st.get("events", [])[-60:][::-1])
    return out


def payload() -> dict:
    return dict(now=E.now_ist().strftime("%Y-%m-%d %H:%M:%S"), trading_day=C.is_trading_day(E.now_ist().date()),
                rules=dict(capital=C.CAPITAL, slots=C.SLOTS, position_size=C.POSITION_SIZE, last_entry=C.LAST_ENTRY,
                           square_off=C.SQUARE_OFF, max_chase=C.MAX_CHASE, min_target_upside=C.MIN_TARGET_UPSIDE,
                           stop_at_breakout_if_above=C.STOP_AT_BREAKOUT_IF_ABOVE, max_stop=C.MAX_STOP,
                           results=list(C.RESULTS_ALLOWED), slippage=C.SLIPPAGE),
                books=[book_payload(b) for b in C.BOOKS])


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body: bytes, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, default=str, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        elif path == "/api/state":
            self._json(payload())
        elif path == "/health":
            self._send(200, b"ok", "text/plain")
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self):  # noqa: N802
        if self.path.split("?")[0] != "/api/pause":
            return self._send(404, b"not found", "text/plain")
        try:
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n) or b"{}")
            book, paused = req["book"], bool(req["paused"])
            if book not in C.BOOKS:
                raise ValueError("unknown book")
        except Exception as e:  # noqa: BLE001
            return self._json(dict(error=str(e)), 400)
        ctl = E.control()
        ctl[book] = dict(paused=paused, at=datetime.now(C.IST).strftime("%Y-%m-%d %H:%M IST"))
        E.save(ctl, E.CONTROL)
        self._json(dict(ok=True, book=book, paused=paused))

    def log_message(self, fmt, *args):  # quiet: only errors
        if args and str(args[1] if len(args) > 1 else "").startswith(("4", "5")):
            super().log_message(fmt, *args)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--host", default="0.0.0.0")
    a = ap.parse_args(argv)
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f"Grokbot paper trading dashboard on http://{a.host}:{a.port}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
