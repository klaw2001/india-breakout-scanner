"""Price data: Yahoo Finance (history, 15-min bars, global markets) and the NSE
bhavcopy (official closes and delivery %)."""
import io
import time
from datetime import date

import numpy as np
import pandas as pd
import requests
import yfinance as yf

from .universe import UA

COLS = ["Open", "High", "Low", "Close", "Volume"]


def _split(df: pd.DataFrame, chunk: list) -> dict:
    out = {}
    if df is None or df.empty:
        return out
    if isinstance(df.columns, pd.MultiIndex):
        lvl0 = set(df.columns.get_level_values(0))
        for t in chunk:
            if t not in lvl0:
                continue
            sub = df[t]
            if not set(COLS).issubset(sub.columns):
                continue
            out[t] = sub[COLS]
    elif len(chunk) == 1 and set(COLS).issubset(df.columns):
        out[chunk[0]] = df[COLS]
    return out


def _fix_index(sub: pd.DataFrame, daily: bool) -> pd.DataFrame:
    """Yahoo stamps daily bars at 00:00 or at the open, in UTC or exchange time. Map every bar to its
    IST calendar date (daily) or IST wall time (intraday) and keep one row per date."""
    idx = pd.to_datetime(sub.index)
    if idx.tz is not None:
        idx = idx.tz_convert("Asia/Kolkata").tz_localize(None)
    sub = sub.copy()
    sub.index = idx.normalize() if daily else idx
    if daily:
        sub = sub[~sub.index.duplicated(keep="last")]
    return sub.sort_index()


def download(tickers, period="5y", interval="1d", batch=80, log=None, min_rows=30):
    """Download OHLCV for many tickers. Returns {ticker: DataFrame}."""
    frames = {}
    tickers = list(dict.fromkeys(tickers))
    for i in range(0, len(tickers), batch):
        chunk = tickers[i:i + batch]
        df = None
        for attempt in range(4):
            try:
                df = yf.download(chunk, period=period, interval=interval, group_by="ticker",
                                 auto_adjust=False, actions=False, threads=True, progress=False,
                                 timeout=30)
                break
            except Exception as e:  # noqa: BLE001
                if log is not None:
                    log.append(f"yahoo batch {i // batch} attempt {attempt + 1}: {e}")
                time.sleep(10 * (attempt + 1))
        for t, sub in _split(df, chunk).items():
            sub = sub.dropna(subset=["Close", "High", "Low"])
            sub = sub[sub["Close"] > 0]
            if len(sub) >= min_rows:
                frames[t] = _fix_index(sub, interval == "1d").astype("float64")
        # missing tickers get one retry on their own (Yahoo drops a few per batch)
        missing = [t for t in chunk if t not in frames]
        if missing and len(missing) < len(chunk):
            time.sleep(2)
            try:
                df2 = yf.download(missing, period=period, interval=interval, group_by="ticker",
                                  auto_adjust=False, actions=False, threads=True, progress=False, timeout=30)
                for t, sub in _split(df2, missing).items():
                    sub = sub.dropna(subset=["Close", "High", "Low"])
                    sub = sub[sub["Close"] > 0]
                    if len(sub) >= min_rows:
                        frames[t] = _fix_index(sub, interval == "1d").astype("float64")
            except Exception:  # noqa: BLE001
                pass
        time.sleep(1.0)
    return frames


def bhavcopy(d: date, log: list, wait: bool = False):
    """NSE full bhavcopy with delivery data for date d -> DataFrame indexed by SYMBOL, or None.
    wait=True (evening run on the same day): retry for up to 15 min while NSE publishes it."""
    for round_ in range(4 if wait else 1):
        df = _bhavcopy_once(d, log)
        if df is not None or not wait:
            return df
        if round_ < 3:
            log.append("bhavcopy not published yet; waiting 5 min")
            time.sleep(300)
    return None


def _bhavcopy_once(d: date, log: list):
    ds = d.strftime("%d%m%Y")
    urls = [
        f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{ds}.csv",
        f"https://archives.nseindia.com/products/content/sec_bhavdata_full_{ds}.csv",
    ]
    s = requests.Session()
    s.headers.update(UA)
    for u in urls:
        for attempt in range(2):
            try:
                r = s.get(u, timeout=30)
                if r.status_code == 200 and b"SYMBOL" in r.content[:200]:
                    df = pd.read_csv(io.StringIO(r.text), dtype=str)
                    df.columns = [c.strip() for c in df.columns]
                    df = df.apply(lambda c: c.str.strip())
                    df = df[df["SERIES"].isin(["EQ", "BE", "BZ"])].copy()
                    for c in ["CLOSE_PRICE", "TTL_TRD_QNTY", "TURNOVER_LACS", "DELIV_QTY", "DELIV_PER",
                              "HIGH_PRICE", "LOW_PRICE", "OPEN_PRICE", "PREV_CLOSE"]:
                        if c in df:
                            df[c] = pd.to_numeric(df[c], errors="coerce")
                    df = df.drop_duplicates("SYMBOL").set_index("SYMBOL")
                    log.append(f"bhavcopy {d}: {len(df)} rows from {u.split('/')[2]}")
                    return df
                log.append(f"bhavcopy {d}: {u.split('/')[2]} HTTP {r.status_code}")
            except Exception as e:  # noqa: BLE001
                log.append(f"bhavcopy {d}: {u.split('/')[2]} {e.__class__.__name__}")
            time.sleep(3)
    return None


# NSE's own names (in its daily index file) for the codes in config.SECTOR_INDICES
NSE_INDEX_NAMES = {
    "NIFTY": "Nifty 50", "BANKNIFTY": "Nifty Bank", "FINNIFTY": "Nifty Financial Services",
    "CNXIT": "Nifty IT", "CNXFMCG": "Nifty FMCG", "CNXAUTO": "Nifty Auto", "CNXPHARMA": "Nifty Pharma",
    "CNXMETAL": "Nifty Metal", "CNXREALTY": "Nifty Realty", "CNXENERGY": "Nifty Energy",
    "CNXPSUBANK": "Nifty PSU Bank", "CNXINFRA": "Nifty Infrastructure",
}


def index_closes(d: date, log: list) -> dict:
    """NSE daily index file for date d -> {lower-case index name: [open, high, low, close]}; {} on failure."""
    ds = d.strftime("%d%m%Y")
    cols = ["Open Index Value", "High Index Value", "Low Index Value", "Closing Index Value"]
    s = requests.Session()
    s.headers.update(UA)
    for host in ("nsearchives.nseindia.com", "archives.nseindia.com"):
        try:
            r = s.get(f"https://{host}/content/indices/ind_close_all_{ds}.csv", timeout=30)
            if r.status_code != 200 or b"Index Name" not in r.content[:300]:
                log.append(f"index file {d}: {host} HTTP {r.status_code}")
                continue
            df = pd.read_csv(io.StringIO(r.text), dtype=str)
            df.columns = [c.strip() for c in df.columns]
            out = {}
            for _, row in df.iterrows():
                vals = [pd.to_numeric(str(row.get(c, "")).replace(",", "").strip(), errors="coerce") for c in cols]
                if all(v == v and v > 0 for v in vals):
                    out[str(row["Index Name"]).strip().lower()] = [float(v) for v in vals]
            log.append(f"index file {d}: {len(out)} indices from {host}")
            return out
        except Exception as e:  # noqa: BLE001
            log.append(f"index file {d}: {host} {e.__class__.__name__}")
    return {}


def avg_15m_volume(tickers, log, asof=None):
    """Average volume per 15-minute candle over the last ~10 sessions (excluding the 09:15 open candle)."""
    frames = download(tickers, period="1mo" if asof else "10d", interval="15m", batch=50, log=log, min_rows=20)
    out = {}
    for t, df in frames.items():
        if asof:
            df = df[df.index < pd.Timestamp(asof) + pd.Timedelta(days=1)]
            df = df[df.index.normalize().isin(sorted(set(df.index.normalize()))[-10:])]
        v = df["Volume"]
        idx = df.index
        mask = ~((idx.hour == 9) & (idx.minute == 15)) if hasattr(idx, "hour") else np.ones(len(v), bool)
        v = v[mask]
        v = v[v > 0]
        if len(v) >= 20:
            out[t] = float(v.mean())
    return out


def global_markets(tickers, log, asof=None):
    frames = download([t for t, _ in tickers], period="1mo", interval="1d", batch=20, log=log, min_rows=3)
    if asof:
        frames = {t: f[f.index <= pd.Timestamp(asof)] for t, f in frames.items()}
    rows = []
    for t, label in tickers:
        df = frames.get(t)
        if df is None or len(df) < 2:
            rows.append(dict(ticker=t, label=label, close=None, chg=None, date=None))
            continue
        c = df["Close"].iloc[-1]
        p = df["Close"].iloc[-2]
        rows.append(dict(ticker=t, label=label, close=round(float(c), 2),
                         chg=round(float((c / p - 1) * 100), 2), date=str(df.index[-1].date())))
    return rows
