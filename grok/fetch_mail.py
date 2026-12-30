"""Backup for the Claude scheduled tasks: the server reads Grokbot's report from Gmail itself. Standard library only.

    python3 -m grok.fetch_mail            # fetch whichever of today's watchlists is still missing
    python3 -m grok.fetch_mail --check    # test the login and list the latest reports

Off until ~/.grok-mail.env exists (bash grok/setup_mail.sh creates it). run.sh calls this only while a watchlist is
missing. The result goes to grok/local/ (not in git), so it can never clash with a list pushed by a Claude task.
"""
import argparse
import email
import email.policy
import email.utils
import imaplib
import re
import sys
from datetime import datetime
from pathlib import Path

from . import config as C
from . import engine as E
from . import parse_report

ENV = Path.home() / ".grok-mail.env"
SENDER = "shravan@rosewood.ae"
QUERY = f"from:{SENDER} subject:(Breakout Scan) newer_than:4d"
IS_DAY = re.compile(r"intraday|live|\d{2}:\d{2} IST", re.I)
NOT_BEFORE = {"night": "04:45", "day": "10:40"}      # give the Claude task its chance first


def settings() -> dict:
    out = {}
    for line in ENV.read_text().splitlines():
        k, _, v = line.partition("=")
        out[k.strip()] = v.strip()
    return out


def connect():
    s = settings()
    box = imaplib.IMAP4_SSL("imap.gmail.com", timeout=30)
    box.login(s["GMAIL_USER"], s["GMAIL_APP_PASSWORD"].replace(" ", ""))
    box.select("INBOX", readonly=True)               # never marks anything as read, never changes the mailbox
    return box


def reports(box):
    """Newest first: (uid, received, subject, book)."""
    _, data = box.uid("SEARCH", "X-GM-RAW", f'"{QUERY}"')
    out = []
    for uid in reversed((data[0] or b"").split()[-12:]):
        _, d = box.uid("FETCH", uid, "(INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)])")
        part = next((p for p in d if isinstance(p, tuple)), None)
        if part is None:
            continue
        msg = email.message_from_bytes(part[1], policy=email.policy.default)
        when = re.search(rb'INTERNALDATE "([^"]+)"', b" ".join(p[0] if isinstance(p, tuple) else p for p in d))
        if email.utils.parseaddr(str(msg["From"]))[1].lower() != SENDER or not when:
            continue
        got = datetime.strptime(when.group(1).decode().strip(), "%d-%b-%Y %H:%M:%S %z").astimezone(C.IST)
        subject = str(msg["Subject"])
        out.append((uid, got, subject, "day" if IS_DAY.search(subject) else "night"))
    return out


def pdf_of(box, uid):
    _, d = box.uid("FETCH", uid, "(BODY.PEEK[])")
    msg = email.message_from_bytes(next(p[1] for p in d if isinstance(p, tuple)), policy=email.policy.default)
    for a in msg.walk():
        if (a.get_filename() or "").lower().endswith(".pdf") or a.get_content_type() == "application/pdf":
            return a.get_payload(decode=True)
    return None


def fetch(box, book, day) -> bool:
    err = "no report in the inbox yet"
    for uid, got, subject, kind in reports(box):
        if kind != book or (book == "day" and got.date() != day):
            continue
        pdf = pdf_of(box, uid)
        if not pdf:
            continue
        path = E.LOCAL / f"{day}_{book}.pdf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(pdf)
        try:
            doc = parse_report.build(path, book, day, got.isoformat())
        except SystemExit as e:                      # wrong date or an unreadable report
            err = str(e)
            continue
        E.save(doc, E.LOCAL / f"{day}_{book}.json")
        print(f"[mail] {C.BOOKS[book]['short']}: read '{subject}' from Gmail, {len(doc['rows'])} stocks")
        return True
    print(f"[mail] {C.BOOKS[book]['short']}: {err}")
    return False


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args(argv)
    if not ENV.exists():
        print("[mail] off (run: bash grok/setup_mail.sh)")
        return
    now = E.now_ist()
    todo = [b for b in C.BOOKS if C.is_trading_day(now.date()) and now.hour * 60 + now.minute >= E.hm(NOT_BEFORE[b])
            and not E.watchlist_file(b, now.date()).exists()]
    if not todo and not a.check:
        return
    try:
        box = connect()
        if a.check:
            for _, got, subject, kind in reports(box)[:4]:
                print(f"  {got:%d %b %H:%M}  {kind:5}  {subject}")
            print("Gmail login: OK")
        for b in (todo if not a.check else []):
            fetch(box, b, now.date())
        box.logout()
    except (imaplib.IMAP4.error, OSError, KeyError) as e:
        print(f"[mail] could not read Gmail: {e}")
        if a.check:
            sys.exit(1)


if __name__ == "__main__":
    main()
