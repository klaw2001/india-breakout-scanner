"""Turn a Grokbot "India Breakout Scan" PDF into a watchlist JSON for the paper trader.

    python3 -m grok.parse_report --book night --pdf grok/reports/2026-12-09_night.pdf \
        --received 2026-12-09T03:14:00+05:30 [--trade-date 2026-12-09] [--out grok/watchlists/...]

Standard library only (uses the `pdftotext` command; falls back to pypdf if it is missing).
Every row is checked: the "vs breakout" % must match price/breakout, every row needs an NSE/BSE symbol,
and the number of rows in each group must equal the count in the group's heading. Any mismatch stops
the run with a non-zero exit code, so a half-read report is never traded.
"""
import argparse
import json
import re
import shutil
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

IST = timezone(timedelta(hours=5, minutes=30))
ROOT = Path(__file__).resolve().parent.parent
WATCHLISTS = ROOT / "grok" / "watchlists"
MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}

NUM = r"[\d,]+\.\d+"
ROW = re.compile(
    rf"^\s*(?P<name>\S.*?)\s{{2,}}₹?(?P<price>{NUM})\s+₹?(?P<bo>{NUM})\s+(?P<vs>[+\-−]?\d+\.\d+)%\s+"
    rf"₹?(?P<inv>{NUM}|[—–-]|n/a)\s+₹?(?P<tgt>{NUM}|[—–-]|n/a)\s+(?:W\s+)?(?P<w>above|below|on|not marked)"
    # 29 Dec 2026 report: prices carry a ₹ sign, and a level can sit on the same line: "on (₹399.40)   below"
    rf"(?:\s*\(₹?{NUM}\))?"
    # 10 Dec 2026 report: separate "Weekly breakout" and "Monthly breakout" columns without the W / M prefix
    rf"(?:\s+(?:M\s+)?(?P<m>above|below|on|not marked)\b)?\s*(?P<rest>.*)$")
SYMBOL = re.compile(r"\b(NSE|BSE):([A-Z0-9][A-Z0-9&\-_.]*)")
HEADING = re.compile(r"^\s*(\d+[a-z]?)\.\s+(.+?)(?:\s*\((\d+)\))?(?:,\s*A to Z)?\s*$")
# Groups are recognised by their heading text, not their number (Grokbot renumbered them on 9 Dec 2026).
# Any other numbered section ("1. Summary", "6. Best trading opportunities", "6a. ...") ends the stock tables.
GROUP_TEXT = [("above", re.compile(r"above the daily breakout", re.I)),
              ("on", re.compile(r"\b(on|at) the daily breakout", re.I)),
              ("near1", re.compile(r"within 1\.5% below|0\.5\s*[–-]\s*1\.5% below", re.I)),
              ("near2", re.compile(r"1\.5\s*[–-]\s*2% below", re.I))]


def group_of(heading: str):
    for g, rx in GROUP_TEXT:
        if rx.search(heading):
            return g
    return None
VERDICT = re.compile(r"(Good|In-line|Bad|n/a)\b(.*)$")
PAREN = re.compile(rf"\(₹?({NUM})\)")
M_LEVEL = re.compile(r"\bM\s+(above|below|on|not marked)")


RS = r"₹?\s*([\d,]+(?:\.\d+)?)"
BULLET = re.compile(
    rf"^(?P<name>.+?)\s*\((?P<ex>NSE|BSE):(?P<sym>[A-Z0-9][A-Z0-9&\-_.]*)\):\s*(?:live price|close|price)\s*{RS},\s*"
    rf"daily breakout\s*{RS},\s*(?P<vs>[+\-−]?\d+(?:\.\d+)?)%;\s*invalidation\s*(?:{RS}|n/a|—|–|-),\s*"
    rf"target\s*(?:{RS}|n/a|—|–|-);\s*(?P<rest>.*)$", re.S)


def parse_bullet(text: str, group: str):
    b = BULLET.match(text)
    if not b:
        return None
    g = b.groups()
    price, bo, inv, tgt = g[3], g[4], g[6], g[7]
    rest = b.group("rest")
    w = re.search(r"\b(above|below|on)\s+weekly", rest)
    m = re.search(r"\b(above|below|on)\s+monthly", rest)
    v = re.search(r"Result[^:]*:\s*(?:\S+\s+)?(Good|In-line|Bad|n/a)\b\s*[—–-]?\s*(.*)$", rest, re.S)
    if not v and re.search(r"Result[^:]*:\s*n/a", rest):
        v = None
    return dict(name=b.group("name").strip(), group=group, ref_price=num(price), breakout=num(bo),
                vs_pct=num(b.group("vs")), invalidation=num(inv), target=num(tgt),
                weekly=(w.group(1) if w else "not marked"), monthly=(m.group(1) if m else "not marked"),
                result=(v.group(1) if v else "n/a"), result_note=(v.group(2).strip() if v else ""),
                symbol=b.group("sym"), exchange=b.group("ex"))


def pdf_text(pdf: Path) -> str:
    if shutil.which("pdftotext"):
        return subprocess.run(["pdftotext", "-layout", str(pdf), "-"], check=True,
                              capture_output=True, text=True).stdout
    from pypdf import PdfReader  # fallback
    return "\n".join(p.extract_text(extraction_mode="layout") for p in PdfReader(str(pdf)).pages)


def num(s):
    if s is None or s.strip() in ("—", "–", "-", "n/a", ""):
        return None
    return float(s.replace(",", "").replace("−", "-"))


def parse_header(text: str) -> dict:
    head = "\n".join(text.splitlines()[:8])
    kind = "intraday" if re.search(r"\bINTRADAY\b|\bLIVE\b", head, re.I) else "daily"
    stamp = r"(\d{1,2}) (\w{3}) (\d{4}) \(\w{3}\)(?: (\d{2}:\d{2}) IST)?"
    # daily scan: use the date on the line that names the close ("18 Dec 2026 (Fri) NSE cash closes"). The title
    # can carry the day the scan is FOR instead ("... Scan for Monday 21 Dec 2026 (Mon)", 20 Dec 2026 report).
    m = (kind == "daily" and re.search(stamp + r"[^\n]*\bcloses?\b", head)) or re.search(stamp, head)
    if not m:
        raise SystemExit("could not find the report date in the first lines of the PDF")
    d = date(int(m.group(3)), MONTHS[m.group(2)], int(m.group(1)))
    return dict(kind=kind, report_date=str(d), as_of=f"{d} {m.group(4) or 'close'}")


def parse_rows(text: str):
    lines = text.splitlines()
    group, counts, rows, cur = None, {}, [], None
    bullet = None            # text of the bullet-style row being collected
    bad_bullets = []

    def finish():
        if cur is not None:
            rows.append(cur)

    def finish_bullet():
        nonlocal bullet
        if bullet is not None and group and re.search(r"\((NSE|BSE):", bullet):
            r = parse_bullet(bullet, group)
            if r:
                rows.append(r)
            else:
                bad_bullets.append(bullet[:90])
        bullet = None

    for ln in lines:
        ln = ln.replace("\f", "")
        st = ln.strip()
        if st.startswith("Generated by"):
            finish()
            cur = None
            continue                      # page footer: a bullet may continue on the next page
        if st.startswith("•"):
            finish_bullet()
            bullet = st.lstrip("• ").strip()
            continue
        if bullet is not None and (ROW.match(ln) or st.startswith("Name ")):
            finish_bullet()               # a table starts: the bullet before it was a note, not a stock
        if bullet is not None and st and not HEADING.match(ln):
            bullet += " " + st
            continue
        if bullet is not None and HEADING.match(ln):
            finish_bullet()
        h = HEADING.match(ln)
        if h and not ROW.match(ln):
            finish()
            cur = None
            group = group_of(h.group(2)) if h.group(3) is not None else None
            if group:
                counts[group] = int(h.group(3))
            continue
        if group is None:
            continue
        if ln.strip().startswith(("No price alerts", "Generated by", "Name ", "Listed alphabetically")) \
                or re.match(r"^\s*(price|monthly|breakout)\b", ln.strip()):
            if ln.strip().startswith(("No price alerts", "Generated by")):
                finish()
                cur = None
            continue
        r = ROW.match(ln)
        if r:
            finish()
            rest = r.group("rest")
            v = VERDICT.search(rest)
            cur = dict(name=r.group("name").strip(), group=group,
                       ref_price=num(r.group("price")), breakout=num(r.group("bo")), vs_pct=num(r.group("vs")),
                       invalidation=num(r.group("inv")), target=num(r.group("tgt")),
                       weekly=r.group("w"), monthly=r.group("m"),
                       result=(v.group(1) if v else "n/a"), result_note=(v.group(2).strip() if v else ""),
                       symbol=None, exchange=None, _w_level=None, _left=[])
            continue
        if cur is None:
            continue
        s = SYMBOL.search(ln)
        if s and cur["symbol"] is None:
            cur["exchange"], cur["symbol"] = s.group(1), s.group(2)
        left, right = ln[:40], ln[40:]
        if not s and left.strip() and not PAREN.search(left):
            cur["_left"].append(left.strip())          # wrapped company name
        p = PAREN.search(ln)
        if p and cur["_w_level"] is None:
            cur["_w_level"] = num(p.group(1))
        mm = M_LEVEL.search(ln)
        if mm:
            cur["monthly"] = mm.group(1)
        note = re.split(r"\s{2,}", right.strip())[-1] if right.strip() else ""
        if note and not PAREN.fullmatch(note) and not M_LEVEL.fullmatch(note) and not note.startswith("M "):
            cur["result_note"] = (cur["result_note"] + " " + note).strip()
    finish()
    finish_bullet()
    if bad_bullets:
        raise SystemExit("REPORT NOT USABLE:\n  could not read stock line(s): " + " | ".join(bad_bullets[:3]))
    for r in rows:
        if "_left" not in r:
            continue
        if r["_left"]:
            r["name"] = (r["name"] + " " + " ".join(r["_left"])).strip()
        r.pop("_left")
        r.pop("_w_level", None)
    return rows, counts


def validate(rows, counts) -> list:
    errs = []
    for g, n in counts.items():
        got = sum(1 for r in rows if r["group"] == g)
        if got != n:
            errs.append(f"group {g}: heading says {n} rows, parsed {got}")
    for r in rows:
        if not r["symbol"]:
            errs.append(f"{r['name']}: no NSE/BSE symbol found")
        if r["ref_price"] and r["breakout"]:
            calc = (r["ref_price"] / r["breakout"] - 1) * 100
            if abs(calc - r["vs_pct"]) > 0.06:
                errs.append(f"{r['symbol'] or r['name']}: vs breakout {r['vs_pct']}% but price/breakout gives {calc:.2f}%")
    syms = [r["symbol"] for r in rows]
    dup = {s for s in syms if syms.count(s) > 1}
    if dup:
        errs.append(f"duplicate symbols: {sorted(dup)}")
    return errs


def ticker(exchange, symbol):
    return f"{symbol}.{'BO' if exchange == 'BSE' else 'NS'}"


def previous_trading_day(d: date) -> date:
    from .config import is_trading_day
    d -= timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


def build(pdf: Path, book: str, trade_date: date, received: str | None, any_age=False) -> dict:
    text = pdf_text(pdf)
    meta = parse_header(text)
    rows, counts = parse_rows(text)
    errs = validate(rows, counts)
    if not rows:
        errs.append("no stock rows found")
    if errs:
        raise SystemExit("REPORT NOT USABLE:\n  " + "\n  ".join(errs))
    rd = date.fromisoformat(meta["report_date"])
    if book == "night":
        if meta["kind"] != "daily":
            raise SystemExit(f"night book needs the daily (closing) scan, got the {meta['kind']} one")
        want = previous_trading_day(trade_date)
        if rd != want and not (any_age and 0 < (trade_date - rd).days <= 6):
            raise SystemExit(f"night report is for the {rd} close; trading on {trade_date} needs the {want} close "
                             f"(stale or early report; use --any-age only if {want} was an unlisted holiday)")
    else:
        if meta["kind"] != "intraday":
            raise SystemExit(f"day book needs the INTRADAY scan, got the {meta['kind']} one")
        if rd != trade_date:
            raise SystemExit(f"day report is dated {rd}, expected {trade_date}")
    for r in rows:
        r["ticker"] = ticker(r["exchange"], r["symbol"])
    return dict(
        meta=dict(book=book, trade_date=str(trade_date), report_kind=meta["kind"], report_date=meta["report_date"],
                  report_as_of=meta["as_of"], email_received=received, source_pdf=str(pdf),
                  parsed_at=datetime.now(IST).strftime("%Y-%m-%d %H:%M IST"), group_counts=counts,
                  results=dict((k, sum(1 for r in rows if r["result"] == k)) for k in ("Good", "In-line", "Bad", "n/a"))),
        rows=rows)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", choices=["night", "day"], required=True)
    ap.add_argument("--pdf", required=True)
    ap.add_argument("--trade-date", help="YYYY-MM-DD (default: today in India)")
    ap.add_argument("--received", help="when the email arrived (ISO time), stored for the record")
    ap.add_argument("--out", help="default grok/watchlists/<trade-date>_<book>.json")
    ap.add_argument("--print", action="store_true", help="print a one-line summary per row")
    ap.add_argument("--any-age", action="store_true", help="night: accept a report up to 6 days old")
    a = ap.parse_args(argv)
    td = date.fromisoformat(a.trade_date) if a.trade_date else datetime.now(IST).date()
    doc = build(Path(a.pdf), a.book, td, a.received, a.any_age)
    out = Path(a.out) if a.out else WATCHLISTS / f"{td}_{a.book}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, indent=1, ensure_ascii=False))
    m = doc["meta"]
    good = [r for r in doc["rows"] if r["result"] == "Good"]
    print(f"OK {a.book}: {m['report_kind']} report {m['report_as_of']} -> trade date {td}; "
          f"{len(doc['rows'])} stocks {m['group_counts']}; results {m['results']}; "
          f"{len(good)} with Good results; written {out.relative_to(ROOT) if out.is_relative_to(ROOT) else out}")
    if a.print:
        for r in doc["rows"]:
            print(f"  {r['group']:6} {r['symbol']:12} px {r['ref_price']:>10} bo {r['breakout']:>10} "
                  f"inv {r['invalidation']} tgt {r['target']} {r['result']:7} {r['name']}")


if __name__ == "__main__":
    sys.exit(main())
