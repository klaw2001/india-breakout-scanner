"""Rules for the two Grokbot paper-trading setups. Every number is a knob: change it, commit, and the
server picks it up at its 08:50 pull the next trading morning (or run `git pull` in ~/grok-paper).

    python3 -m grok.config            # prints whether today (India time) is a trading day
"""
from datetime import datetime, timedelta, timezone

BOOKS = {
    "night": dict(label="Setup A · Night report", short="A", report="daily scan from the previous close (~03:15)",
                  first_entry="09:20"),   # first 5-min candle 09:15-09:20; its close is the first chance to buy
    "day": dict(label="Setup B · Day report", short="B", report="intraday scan (~10:00-10:30)",
                first_entry="10:45"),     # candle 10:40-10:45
}

# Money (no leverage: 10 slots x ₹1 lakh = the full ₹10 lakh)
CAPITAL = 1_000_000          # paper capital per setup, ₹
SLOTS = 10                   # positions open at the same time
POSITION_SIZE = 100_000      # ₹ per position; qty = floor(POSITION_SIZE / entry price)

# Timing (IST, 5-minute candle END times)
CANDLE_MINUTES = 5
LAST_ENTRY = "14:45"         # no new buys on candles ending after this
SQUARE_OFF = "15:15"         # everything still open is sold at the close of the 15:10-15:15 candle

# Late watchlist (Claude task failed, email read late ...): trade the day from the setup's normal start on the real
# 5-minute candles, instead of from the moment the list arrived. Never from before Grokbot's email was received.
BACKFILL = True
BACKFILL_DAYS = 5            # each run also fills any of the last 5 trading days that a setup missed

# Which stocks
GROUPS = ("above", "on", "near1", "near2")   # all four groups the report lists
RESULTS_ALLOWED = ("Good",)                  # only stocks whose latest quarterly result is 🟢 Good

# Entry: a 5-minute candle closes above the daily breakout ...
MAX_CHASE = 0.03             # ... but not more than 3% above it (skip, wait for a pull-back into range)
MIN_TARGET_UPSIDE = 0.02     # ... and the target is at least 2% above the buy price
REENTRY = True               # after an exit, the stock can be bought again once a candle has closed back
                             # at/below the breakout and then closes above it again

# Stop loss
STOP_AT_BREAKOUT_IF_ABOVE = 0.02   # bought >= 2% above breakout -> stop = breakout; otherwise invalidation
MAX_STOP = 0.05                    # never more than 5% below the buy price

# Fills and charges (Zerodha equity intraday)
SLIPPAGE = 0.0005            # 0.05% worse than the candle price on every fill
BROKERAGE_FLAT = 20.0        # ₹ per executed order, or BROKERAGE_PCT if lower
BROKERAGE_PCT = 0.0003
STT_SELL = 0.00025
EXCHANGE_TXN = 0.0000307     # NSE transaction charge 0.00307%
SEBI_PER_CRORE = 10.0
STAMP_BUY = 0.00003
GST = 0.18                   # on brokerage + transaction + SEBI charges

# NSE trading holidays on weekdays (add 2027 when NSE publishes its circular)
HOLIDAYS = {"2026-12-25", "2027-01-26"}

IST = timezone(timedelta(hours=5, minutes=30))


def is_trading_day(d) -> bool:
    return d.weekday() < 5 and str(d) not in HOLIDAYS


if __name__ == "__main__":
    today = datetime.now(IST).date()
    print(f"{today}: {'trading day' if is_trading_day(today) else 'NO TRADING (weekend or NSE holiday)'}")
