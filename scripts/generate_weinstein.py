#!/usr/bin/env python3
"""Weinstein Live Signals — daily Stan Weinstein stage-analysis scanner & PWA builder.

Scans five markets using completed daily bars from Yahoo Finance:
  - United States (S&P 500)
  - Japan (Nikkei 225)
  - Hong Kong (Hang Seng Index)
  - South Korea (KOSPI 200)
  - Taiwan (Taiwan 50 plus large mid-caps)

Generates the self-contained PWA `index.html` matching the exact layout, stage rules,
Classic 1988 and Modern 2026 plans used by https://siuhim08.github.io/weinstein-live/.

Research output only — not investment advice.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import html
import json
import math
import pickle
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests
from requests.adapters import HTTPAdapter

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_UNIVERSES = ROOT / "data" / "universes.json"
DEFAULT_OUT = ROOT / "index.html"

# Market configurations (exact order & labels matching index.html)
MARKETS = [
    {
        "code": "US",
        "name": "United States",
        "benchmark": "^GSPC",
        "close_utc_hour": 21.25,
        "country_etf": "SPY",
        "price_decimals": 2,
        "indices": [
            ("^GSPC", "S&P 500"),
            ("^NDX", "Nasdaq 100"),
            ("^IXIC", "Nasdaq Composite"),
            ("^DJI", "Dow Jones Industrials"),
            ("^DJT", "Dow Jones Transports"),
            ("^RUT", "Russell 2000"),
            ("^MID", "S&P MidCap 400"),
            ("^SOX", "PHLX Semiconductor (SOX)"),
        ],
    },
    {
        "code": "JP",
        "name": "Japan",
        "benchmark": "^N225",
        "close_utc_hour": 6.75,
        "country_etf": "EWJ",
        "price_decimals": 0,
        "indices": [
            ("^N225", "Nikkei 225"),
            ("1306.T", "TOPIX (ETF 1306)"),
        ],
    },
    {
        "code": "HK",
        "name": "Hong Kong",
        "benchmark": "^HSI",
        "close_utc_hour": 8.30,
        "country_etf": "EWH",
        "price_decimals": 2,
        "indices": [
            ("^HSI", "Hang Seng"),
            ("^HSCE", "Hang Seng China Enterprises"),
            ("3033.HK", "Hang Seng Tech (ETF 3033)"),
        ],
    },
    {
        "code": "KR",
        "name": "South Korea",
        "benchmark": "^KS11",
        "close_utc_hour": 6.75,
        "country_etf": "EWY",
        "price_decimals": 0,
        "indices": [
            ("^KS11", "KOSPI"),
            ("^KQ11", "KOSDAQ"),
        ],
    },
    {
        "code": "TW",
        "name": "Taiwan",
        "benchmark": "^TWII",
        "close_utc_hour": 5.75,
        "country_etf": "EWT",
        "price_decimals": 2,
        "indices": [
            ("^TWII", "TAIEX"),
        ],
    },
]

COUNTRY_ETFS = [
    ("EWH", "Hong Kong"),
    ("SPY", "S&P 500"),
    ("EWJ", "Japan"),
    ("IWM", "Russell 2000"),
    ("QQQ", "Nasdaq 100"),
    ("FXI", "China large cap"),
    ("EWT", "Taiwan"),
    ("EWY", "South Korea"),
    ("KWEB", "China internet"),
]

US_SECTOR_ETFS = [
    ("XLV", "Health care"),
    ("XLP", "Consumer staples"),
    ("XLE", "Energy"),
    ("XLF", "Financials"),
    ("XLY", "Consumer discretionary"),
    ("XLB", "Materials"),
    ("XLRE", "Real estate"),
    ("XLC", "Communication"),
    ("XLU", "Utilities"),
    ("XLI", "Industrials"),
    ("XLK", "Technology"),
]

US_INDUSTRY_ETFS = [
    ("IBB", "Biotech"),
    ("IGV", "Software"),
    ("XRT", "Retail"),
    ("IYT", "Transports"),
    ("XHB", "Homebuilders"),
    ("XOP", "Oil & gas E&P"),
    ("ITA", "Aerospace & defense"),
    ("KRE", "Regional banks"),
    ("GDX", "Gold miners"),
    ("OIH", "Oil services"),
    ("SOXX", "Semiconductors"),
    ("SMH", "Semiconductors (VanEck)"),
]

GICS_SECTOR_TO_ETF = {
    "Health Care": "XLV",
    "Consumer Staples": "XLP",
    "Energy": "XLE",
    "Financials": "XLF",
    "Consumer Discretionary": "XLY",
    "Materials": "XLB",
    "Real Estate": "XLRE",
    "Communication Services": "XLC",
    "Utilities": "XLU",
    "Industrials": "XLI",
    "Information Technology": "XLK",
}

STAGE_META = {
    0: ("s0", "n/a"),
    1: ("s1", "1 Basing"),
    2: ("s2", "2 Advancing"),
    3: ("s3", "3 Topping"),
    4: ("s4", "4 Declining"),
}

MARKET_BANNER = {
    1: "Market is Stage 1: Classic waits for Stage 2; Modern allows selective early buys.",
    2: "Market is Stage 2: both rule sets allow new buys.",
    3: "Market is Stage 3: Classic still allows buys; Modern caps total exposure at 60%.",
    4: "Market is Stage 4: Classic allows no new buys; Modern caps total exposure at 30% and wants a strong group.",
}


def map_us_etf(sector: str, industry: str) -> str:
    """Map a US GICS sub-industry to a specialized industry ETF when appropriate."""
    ind = (industry or "").lower()
    if "biotechnology" in ind:
        return "IBB"
    if "software" in ind:
        return "IGV"
    if "retail" in ind or "broadline" in ind or "merchandise" in ind or "department store" in ind:
        return "XRT"
    if any(k in ind for k in ("airline", "rail", "cargo", "trucking", "freight", "marine", "air freight")):
        return "IYT"
    if "homebuilding" in ind or "building products" in ind:
        return "XHB"
    if "exploration & production" in ind:
        return "XOP"
    if "aerospace & defense" in ind:
        return "ITA"
    if "regional banks" in ind:
        return "KRE"
    if "gold" in ind:
        return "GDX"
    if "oil & gas equipment" in ind or "drilling" in ind:
        return "OIH"
    if "semiconductor" in ind:
        return "SOXX"
    return GICS_SECTOR_TO_ETF.get(sector, "SPY")


def fmt_price(val: float, force_int: bool = False) -> str:
    if force_int or abs(val) >= 1000:
        return f"{val:,.0f}"
    return f"{val:,.2f}"


def fmt_index_close(val: float) -> str:
    if abs(val) >= 1000:
        return f"{val:,.0f}"
    return f"{val:,.2f}"


def fmt_pct_signed(val: float, decimals: int = 1) -> str:
    if abs(val) < (0.05 if decimals == 1 else 0.5):
        val = 0.0
    sign = "+" if val >= 0 else ""
    return f"{sign}{val:.{decimals}f}%"


def stage_span(stage: int, sub: str = "") -> str:
    cls, label = STAGE_META.get(stage, ("s0", "n/a"))
    out = f"<span class='st {cls}'>{html.escape(label)}</span>"
    if sub:
        out += f" <span class='muted'>{html.escape(sub)}</span>"
    return out


def classify_series_at(close: pd.Series, idx: int) -> tuple[int, str, dict[str, float]] | None:
    """Classify Stan Weinstein stage at positional index `idx` of a daily close Series."""
    if idx < 220 or idx >= len(close):
        return None
    window = close.iloc[: idx + 1]
    c = float(window.iloc[-1])
    sma50 = float(window.iloc[-50:].mean())
    sma50_prev = float(window.iloc[-60:-10].mean())
    sma150 = float(window.iloc[-150:].mean())
    sma200 = float(window.iloc[-200:].mean())
    sma200_prev = float(window.iloc[-220:-20].mean())
    c_1m = float(window.iloc[-21])

    if not all(np.isfinite([c, sma50, sma50_prev, sma150, sma200, sma200_prev, c_1m])) or sma200 <= 0:
        return None

    vs50 = (c / sma50 - 1.0) * 100.0
    vs200 = (c / sma200 - 1.0) * 100.0
    slope200 = (sma200 / sma200_prev - 1.0) * 100.0
    slope50 = (sma50 / sma50_prev - 1.0) * 100.0
    chg1m = (c / c_1m - 1.0) * 100.0

    metrics = {
        "close": c,
        "sma50": sma50,
        "sma150": sma150,
        "sma200": sma200,
        "vs50": vs50,
        "vs200": vs200,
        "slope200": slope200,
        "slope50": slope50,
        "chg1m": chg1m,
    }

    if c > sma200 and slope200 > 0.0 and sma50 >= sma200:
        sub = "below falling 50-day" if (c < sma50 and slope50 < 0.0) else ""
        return 2, sub, metrics

    if c <= sma200 and vs200 <= -3.0:
        sub = "4A: broke 200-day" if slope200 >= 0.0 else ""
        return 4, sub, metrics

    if c <= sma200 and slope200 < -1.0:
        return 4, "", metrics

    if c <= sma200:
        if slope200 <= 0.12 and sma50 < sma200 and c > sma50:
            return 1, "", metrics
        return 3, "below 200-day", metrics

    # Remaining: c > sma200
    if slope200 <= 0.0:
        return 1, "above 200-day", metrics

    # c > sma200, slope200 > 0, sma50 < sma200
    return 3, "", metrics


def compute_stage_array(close: pd.Series) -> pd.Series:
    """Vectorized stage number (1..4, 0 if insufficient history) for every bar."""
    c = close.astype(float)
    s50 = c.rolling(50).mean()
    s200 = c.rolling(200).mean()
    vs200 = (c / s200 - 1.0) * 100.0
    sl200 = (s200 / s200.shift(20) - 1.0) * 100.0

    stage = np.zeros(len(c), dtype=np.int8)
    valid = s200.notna() & sl200.notna() & s50.notna()
    c_v = c.to_numpy()
    s50_v = s50.to_numpy()
    s200_v = s200.to_numpy()
    vs200_v = vs200.to_numpy()
    sl200_v = sl200.to_numpy()
    val_v = valid.to_numpy()

    for i in range(len(c)):
        if not val_v[i]:
            continue
        ci, a50, a200, v200, sl = c_v[i], s50_v[i], s200_v[i], vs200_v[i], sl200_v[i]
        if ci > a200 and sl > 0.0 and a50 >= a200:
            stage[i] = 2
        elif ci <= a200 and v200 <= -3.0:
            stage[i] = 4
        elif ci <= a200 and sl < -1.0:
            stage[i] = 4
        elif ci <= a200:
            stage[i] = 1 if (sl <= 0.12 and a50 < a200 and ci > a50) else 3
        elif sl <= 0.0:
            stage[i] = 1
        else:
            stage[i] = 3
    return pd.Series(stage, index=close.index)


def compute_rs_series(close: pd.Series, spx_close: pd.Series) -> pd.Series:
    """Relative strength vs S&P 500: (price/SPX) vs its 200-day simple moving average (%)."""
    aligned_spx = spx_close.reindex(close.index).ffill()
    ratio = close / aligned_spx
    ma200 = ratio.rolling(200).mean()
    return (ratio / ma200 - 1.0) * 100.0


def _make_session(pool_size: int = 12) -> requests.Session:
    sess = requests.Session()
    adapter = HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
    sess.mount("https://", adapter)
    sess.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json",
    })
    return sess


def _parse_v8_chart(payload: dict[str, Any], is_hourly: bool = False) -> pd.DataFrame:
    results = (payload.get("chart") or {}).get("result") or []
    if not results:
        return pd.DataFrame()
    res = results[0]
    timestamps = res.get("timestamp") or []
    if not timestamps:
        return pd.DataFrame()
    meta = res.get("meta") or {}
    gmtoffset = int(meta.get("gmtoffset") or 0)
    indicators = res.get("indicators") or {}
    quotes = (indicators.get("quote") or [{}])[0]
    adj_list = ((indicators.get("adjclose") or [{}])[0]).get("adjclose")

    opens = quotes.get("open") or []
    highs = quotes.get("high") or []
    lows = quotes.get("low") or []
    closes = quotes.get("close") or []
    vols = quotes.get("volume") or []

    rmp = meta.get("regularMarketPrice")
    rmt = meta.get("regularMarketTime")
    rmt_date = (
        datetime.fromtimestamp(int(rmt) + gmtoffset, tz=timezone.utc).date()
        if rmt is not None
        else None
    )
    reg_end = ((meta.get("currentTradingPeriod") or {}).get("regular") or {}).get("end")
    session_closed = reg_end is not None and int(time.time()) >= int(reg_end)

    n = min(len(timestamps), len(closes))
    rows = []
    for i in range(n):
        dt_local = datetime.fromtimestamp(int(timestamps[i]) + gmtoffset, tz=timezone.utc)
        c = closes[i]
        o = opens[i] if i < len(opens) else None
        h = highs[i] if i < len(highs) else None
        l = lows[i] if i < len(lows) else None
        v = vols[i] if i < len(vols) else None

        # Yahoo sometimes leaves quote.close null for hours after regular close while meta holds the completed close.
        if (
            (c is None or not np.isfinite(c) or c <= 0)
            and not is_hourly
            and i == n - 1
            and session_closed
            and rmt_date == dt_local.date()
            and rmp is not None
            and np.isfinite(rmp)
            and float(rmp) > 0
        ):
            c = float(rmp)
            if h is None and meta.get("regularMarketDayHigh") is not None:
                h = meta["regularMarketDayHigh"]
            if l is None and meta.get("regularMarketDayLow") is not None:
                l = meta["regularMarketDayLow"]
            if v is None and meta.get("regularMarketVolume") is not None:
                v = meta["regularMarketVolume"]

        if c is None or not np.isfinite(c) or c <= 0:
            continue
        o = o if o is not None and np.isfinite(o) else c
        h = h if h is not None and np.isfinite(h) else c
        l = l if l is not None and np.isfinite(l) else c
        v = v if v is not None and np.isfinite(v) else 0.0
        if not is_hourly and adj_list and i < len(adj_list) and adj_list[i] is not None and np.isfinite(adj_list[i]):
            adj = float(adj_list[i])
            factor = adj / float(c)
            o, h, l, c = float(o) * factor, float(h) * factor, float(l) * factor, adj
        else:
            o, h, l, c = float(o), float(h), float(l), float(c)
        ts_idx = pd.Timestamp(dt_local.replace(tzinfo=None)) if is_hourly else pd.Timestamp(dt_local.date())
        rows.append((ts_idx, o, h, l, c, float(v)))

    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows, columns=["Date", "Open", "High", "Low", "Close", "Volume"]).set_index("Date")
    df = df[~df.index.duplicated(keep="last")].sort_index()
    return df


def _fetch_chart_v8(
    sess: requests.Session,
    sym: str,
    range_str: str = "2y",
    interval: str = "1d",
    retries: int = 3,
) -> pd.DataFrame:
    encoded = urllib.parse.quote(sym, safe="")
    hosts = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")
    for attempt in range(retries):
        host = hosts[attempt % len(hosts)]
        url = f"https://{host}/v8/finance/chart/{encoded}"
        try:
            r = sess.get(url, params={"range": range_str, "interval": interval}, timeout=10)
            if r.status_code == 200:
                df = _parse_v8_chart(r.json(), is_hourly=(interval != "1d"))
                if not df.empty:
                    return df
                return pd.DataFrame()
            if r.status_code == 404:
                return pd.DataFrame()
            if r.status_code == 429:
                time.sleep(1.5 * (attempt + 1))
                continue
        except Exception:
            time.sleep(0.5 * (attempt + 1))
    return pd.DataFrame()


def download_chunked(
    symbols: list[str],
    start: str,
    end: str,
    chunk_size: int = 40,
    threads: int = 8,
    cache_path: str | None = None,
) -> dict[str, pd.DataFrame]:
    """Download daily OHLCV bars using pooled HTTP keep-alive requests to Yahoo v8 chart API."""
    if cache_path and Path(cache_path).is_file():
        print(f"Loading cached bars from {cache_path}...")
        with open(cache_path, "rb") as fh:
            return pickle.load(fh)

    unique_syms = list(dict.fromkeys(symbols))
    sess = _make_session(pool_size=max(threads + 4, 12))
    result: dict[str, pd.DataFrame] = {}

    def _worker(sym: str) -> tuple[str, pd.DataFrame]:
        return sym, _fetch_chart_v8(sess, sym, range_str="2y", interval="1d", retries=3)

    with concurrent.futures.ThreadPoolExecutor(max_workers=threads) as pool:
        for sym, df in pool.map(_worker, unique_syms):
            if not df.empty:
                result[sym] = df

    # Gentle retry pass for any transient failures
    missing = [s for s in unique_syms if s not in result]
    if missing:
        print(f"Retrying {len(missing)} missing symbols...")
        time.sleep(1.5)
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            for sym, df in pool.map(_worker, missing):
                if not df.empty:
                    result[sym] = df

    if cache_path:
        Path(cache_path).parent.mkdir(parents=True, exist_ok=True)
        with open(cache_path, "wb") as fh:
            pickle.dump(result, fh)
        print(f"Saved bar cache to {cache_path}.")
    return result


def trim_incomplete_today(
    df: pd.DataFrame,
    now_utc: datetime,
    close_utc_hour: float,
    asof: str | None,
) -> pd.DataFrame:
    """Keep completed daily bars only (drop today's bar if market has not closed yet)."""
    if df.empty:
        return df
    if asof:
        cutoff = pd.Timestamp(asof)
        return df[df.index <= cutoff]
    today_date = now_utc.date()
    utc_hour = now_utc.hour + now_utc.minute / 60.0
    if utc_hour < close_utc_hour:
        return df[df.index.date < today_date]
    return df[df.index.date <= today_date]


def fill_index_from_hourly(
    sym: str,
    df: pd.DataFrame,
    target_date: pd.Timestamp,
) -> tuple[pd.DataFrame, bool]:
    """If Yahoo lacks a daily bar for `target_date`, fill from that day's hourly bars."""
    if not df.empty and df.index[-1] >= target_date:
        return df, False
    try:
        sess = _make_session(pool_size=2)
        hr = _fetch_chart_v8(sess, sym, range_str="5d", interval="1h", retries=2)
        if hr.empty:
            return df, False
        day_bars = hr[hr.index.normalize() == target_date]
        if day_bars.empty:
            return df, False
        row = pd.DataFrame(
            {
                "Open": [float(day_bars["Open"].iloc[0])],
                "High": [float(day_bars["High"].max())],
                "Low": [float(day_bars["Low"].min())],
                "Close": [float(day_bars["Close"].iloc[-1])],
                "Volume": [float(day_bars["Volume"].sum())],
            },
            index=[target_date],
        )
        combined = pd.concat([df, row])
        combined = combined[~combined.index.duplicated(keep="last")].sort_index()
        return combined, True
    except Exception:
        return df, False


def build_equal_weight_index(series_list: list[pd.Series]) -> pd.Series | None:
    """Equal-weight price index across >= 3 member close series."""
    if len(series_list) < 3:
        return None
    df = pd.concat(series_list, axis=1, sort=True)
    # Keep dates where at least half the group has data
    min_req = max(3, int(math.ceil(len(series_list) * 0.5)))
    df = df.dropna(thresh=min_req)
    if len(df) < 225:
        return None
    rets = df.pct_change(fill_method=None)
    mean_ret = rets.mean(axis=1, skipna=True).fillna(0.0)
    idx_series = (1.0 + mean_ret).cumprod() * 100.0
    return idx_series


def evaluate_stock_signal(
    sym: str,
    meta: dict[str, str],
    df: pd.DataFrame,
    spx_close: pd.Series,
    market_stage: int,
    group_info: dict[str, Any],
    industry_info: dict[str, Any],
    etf_code: str,
    etf_stage: int,
    force_int_price: bool,
) -> dict[str, Any] | None:
    """Evaluate a stock for Stage 2A breakout or Stage 2 repeat buy (triggered or pending)."""
    if len(df) < 225:
        return None

    close = df["Close"].astype(float)
    high = df["High"].astype(float)
    low = df["Low"].astype(float)
    vol = df["Volume"].astype(float).fillna(0.0)

    stages = compute_stage_array(close)
    rs_ser = compute_rs_series(close, spx_close)
    sma50 = close.rolling(50).mean()
    sma150 = close.rolling(150).mean()
    sma200 = close.rolling(200).mean()
    vol50 = vol.rolling(50).mean()

    last_i = len(close) - 1
    cur_stage = int(stages.iloc[last_i])
    cur_rs = float(rs_ser.iloc[last_i])
    cur_close = float(close.iloc[last_i])
    cur_s50 = float(sma50.iloc[last_i])
    cur_s150 = float(sma150.iloc[last_i])
    cur_s200 = float(sma200.iloc[last_i])
    cur_v50 = float(vol50.iloc[last_i])

    if not all(np.isfinite([cur_rs, cur_close, cur_s50, cur_s150, cur_s200, cur_v50])) or cur_v50 <= 0:
        return None

    # Helper to detect Stage 2A or Repeat Buy trigger at bar t
    def check_trigger_at(t: int) -> dict[str, Any] | None:
        if t < 225:
            return None
        ct = float(close.iloc[t])
        s50t = float(sma50.iloc[t])
        s150t = float(sma150.iloc[t])
        s200t = float(sma200.iloc[t])
        v50t = float(vol50.iloc[t])
        vt = float(vol.iloc[t])
        rst = float(rs_ser.iloc[t])
        if not all(np.isfinite([ct, s50t, s150t, s200t, v50t, vt, rst])) or v50t <= 0:
            return None
        vol_x = vt / v50t
        if vol_x < 1.5 or rst <= 0.0:
            return None

        # 1) Stage 2A breakout: in Stage 1 or 4 within last 60 sessions, closes > 65-day high, > 150 & 200 DMA
        prior_60 = stages.iloc[max(0, t - 60) : t]
        was_1_or_4 = bool(((prior_60 == 1) | (prior_60 == 4)).any())
        piv65 = float(high.iloc[t - 65 : t].max())
        lo65 = float(low.iloc[t - 65 : t].min())
        prev_c = float(close.iloc[t - 1])
        if (
            was_1_or_4
            and ct > piv65
            and prev_c <= piv65
            and ct > s150t
            and ct > s200t
        ):
            return {
                "kind": "2A",
                "status": "triggered",
                "days_ago": last_i - t,
                "pivot": piv65,
                "base_low": lo65,
                "vol_x": vol_x,
                "low20": float(low.iloc[t - 20 : t + 1].min()),
                "sma50": cur_s50,
                "sma150": cur_s150,
                "vol50": cur_v50,
            }

        # 2) Stage 2 repeat buy: established Stage 2 stock breaks out of 30-session consolidation (<=20% deep)
        prior_stage = int(stages.iloc[t - 1])
        if prior_stage == 2 and not was_1_or_4:
            piv30 = float(high.iloc[t - 30 : t].max())
            lo30 = float(low.iloc[t - 30 : t].min())
            depth = (piv30 - lo30) / piv30 if piv30 > 0 else 1.0
            if depth <= 0.20 and ct > piv30 and prev_c <= piv30 and ct > s50t:
                return {
                    "kind": "repeat",
                    "status": "triggered",
                    "days_ago": last_i - t,
                    "pivot": piv30,
                    "base_low": lo30,
                    "vol_x": vol_x,
                    "low20": float(low.iloc[t - 20 : t + 1].min()),
                    "sma50": cur_s50,
                    "sma150": cur_s150,
                    "vol50": cur_v50,
                }
        return None

    cur_vs50 = (cur_close / cur_s50 - 1.0) * 100.0 if cur_s50 > 0 else 999.0

    sig: dict[str, Any] | None = None
    # Check triggered in last 5 sessions (most recent first)
    for t in range(last_i, max(last_i - 5, 224), -1):
        cand = check_trigger_at(t)
        if cand is not None:
            # Must still hold at/above pivot, within 10% chase limit, and not overextended above 50-day avg
            m_stop = max(cand["pivot"] * 0.93, cur_s50 * 0.99)
            pct_vs_piv = (cur_close / cand["pivot"] - 1.0) * 100.0
            if cur_close > m_stop and 0.0 <= pct_vs_piv <= 10.0 and cur_vs50 <= 12.0:
                sig = cand
                break

    # Otherwise check pending (within 5.0% below pivot, not extended, no unconfirmed breakout in last 10 sessions)
    if sig is None and cur_rs > 0.0 and cur_vs50 <= 12.0:
        prior_60 = stages.iloc[max(0, last_i - 60) : last_i + 1]
        was_1_or_4 = bool(((prior_60 == 1) | (prior_60 == 4)).any())

        h65_prev = high.shift(1).rolling(65).max()
        h30_prev = high.shift(1).rolling(30).max()
        recent_bo65 = bool((close.iloc[last_i - 9 : last_i + 1] > h65_prev.iloc[last_i - 9 : last_i + 1]).any())
        recent_bo30 = bool((close.iloc[last_i - 9 : last_i + 1] > h30_prev.iloc[last_i - 9 : last_i + 1]).any())

        piv65 = float(high.iloc[last_i - 64 : last_i + 1].max())
        lo65 = float(low.iloc[last_i - 64 : last_i + 1].min())
        pct_below_65 = (piv65 - cur_close) / piv65 * 100.0 if piv65 > 0 else 999.0
        piv65_vs50 = (piv65 / cur_s50 - 1.0) * 100.0 if cur_s50 > 0 else 999.0

        if (
            was_1_or_4
            and not recent_bo65
            and 0.0 < pct_below_65 <= 5.0
            and piv65_vs50 <= 16.0
            and piv65 > cur_s150
            and piv65 > cur_s200
            and cur_close > cur_s150 * 0.98
        ):
            sig = {
                "kind": "2A",
                "status": "pending",
                "days_ago": None,
                "pivot": piv65,
                "base_low": lo65,
                "vol_x": None,
                "low20": float(low.iloc[last_i - 19 : last_i + 1].min()),
                "sma50": cur_s50,
                "sma150": cur_s150,
                "vol50": cur_v50,
            }
        elif cur_stage == 2 and not was_1_or_4 and not recent_bo30:
            piv30 = float(high.iloc[last_i - 29 : last_i + 1].max())
            lo30 = float(low.iloc[last_i - 29 : last_i + 1].min())
            depth = (piv30 - lo30) / piv30 if piv30 > 0 else 1.0
            pct_below_30 = (piv30 - cur_close) / piv30 * 100.0 if piv30 > 0 else 999.0
            piv30_vs50 = (piv30 / cur_s50 - 1.0) * 100.0 if cur_s50 > 0 else 999.0
            if depth <= 0.20 and 0.0 < pct_below_30 <= 5.0 and piv30_vs50 <= 16.0 and cur_close > cur_s50:
                sig = {
                    "kind": "repeat",
                    "status": "pending",
                    "days_ago": None,
                    "pivot": piv30,
                    "base_low": lo30,
                    "vol_x": None,
                    "low20": float(low.iloc[last_i - 19 : last_i + 1].min()),
                    "sma50": cur_s50,
                    "sma150": cur_s150,
                    "vol50": cur_v50,
                }

    if sig is None:
        return None

    pivot = sig["pivot"]
    base_height = max(0.0, pivot - sig["base_low"])
    measured_move = pivot + base_height
    ref_entry = pivot * 1.001

    # Modern 2026 plan
    modern_stop = max(pivot * 0.93, sig["sma50"] * 0.99)
    modern_risk = max(ref_entry - modern_stop, 1e-6)
    modern_stop_pct = (1.0 - modern_stop / ref_entry) * 100.0
    t_ext = sig["sma50"] * 1.20
    t1 = min(t_ext, measured_move)
    t2 = max(t_ext, measured_move)
    modern_rr = round((t1 - ref_entry) / modern_risk, 1)
    if modern_rr < 0.5:
        return None

    # Classic 1988 plan
    classic_off: str | None = None
    if market_stage == 4:
        classic_off = "Not a Classic buy: market is Stage 4."
    elif sig["kind"] == "repeat":
        classic_off = "Not a Classic buy: repeat buys are for traders."
    elif sig["status"] == "triggered" and (sig["vol_x"] or 0.0) < 2.0:
        classic_off = "Not a Classic buy: breakout volume under 2x."

    classic_stop = min(sig["low20"], sig["sma150"]) * 0.99
    classic_risk = max(ref_entry - classic_stop, 1e-6)
    classic_stop_pct = (1.0 - classic_stop / ref_entry) * 100.0
    classic_rr = round((measured_move - ref_entry) / classic_risk, 1)

    g_stage = group_info["stage"]
    i_stage = industry_info["stage"]

    is_all_strong = (
        market_stage == 2
        and g_stage == 2
        and i_stage == 2
        and etf_stage == 2
        and cur_rs > 0.0
    )
    is_weak = (market_stage == 4) or (g_stage == 4)

    pct_below = (pivot - cur_close) / pivot * 100.0
    pct_vs_piv = (cur_close / pivot - 1.0) * 100.0

    return {
        "symbol": sym,
        "name": meta["name"],
        "sector": meta["sector"],
        "industry": meta["industry"],
        "kind": sig["kind"],
        "status": sig["status"],
        "days_ago": sig["days_ago"],
        "vol_x": sig["vol_x"],
        "close": cur_close,
        "pivot": pivot,
        "pct_below": pct_below,
        "pct_vs_piv": pct_vs_piv,
        "stock_stage": cur_stage,
        "stock_rs": cur_rs,
        "market_stage": market_stage,
        "group_stage": g_stage,
        "industry_stage": i_stage,
        "etf_code": etf_code,
        "etf_stage": etf_stage,
        "is_all_strong": is_all_strong,
        "is_weak": is_weak,
        "buy_stop": ref_entry,
        "chase_limit": pivot * 1.10,
        "pullback_hi": pivot * 1.03,
        "vol_modern": int(round(sig["vol50"] * 1.5)),
        "vol_classic": int(round(sig["vol50"] * 2.0)),
        "classic_off": classic_off,
        "classic_stop": classic_stop,
        "classic_stop_pct": classic_stop_pct,
        "classic_target": measured_move,
        "classic_rr": classic_rr,
        "sma150": sig["sma150"],
        "modern_stop": modern_stop,
        "modern_stop_pct": modern_stop_pct,
        "modern_t1": t1,
        "modern_t2": t2,
        "modern_rr": modern_rr,
        "sma50": sig["sma50"],
        "force_int": force_int_price,
    }


def render_card(c: dict[str, Any]) -> str:
    fi = c["force_int"]
    if c["is_all_strong"]:
        cls, tag = "card strong", "<span class='tag go'>All strong</span>"
    elif c["is_weak"]:
        cls, tag = "card weak", "<span class='tag no'>Weak backdrop</span>"
    else:
        cls, tag = "card", "<span class='tag'>Mixed</span>"

    kind_txt = "Stage 2A breakout" if c["kind"] == "2A" else "Stage 2 repeat buy"
    if c["status"] == "triggered":
        d = c["days_ago"]
        when = "today" if d == 0 else ("1 session ago" if d == 1 else f"{d} sessions ago")
        sig_html = (
            f"<b>{kind_txt}</b> triggered {when} on {c['vol_x']:.1f}x volume. "
            f"Close {fmt_price(c['close'], fi)}, {fmt_pct_signed(c['pct_vs_piv'], 1)} vs pivot {fmt_price(c['pivot'], fi)}."
        )
        entry_html = (
            f"<b>Entry:</b> half now if below {fmt_price(c['chase_limit'], fi)} (10% chase limit); "
            f"other half on a pullback that holds {fmt_price(c['pivot'], fi)}–{fmt_price(c['pullback_hi'], fi)}."
        )
    else:
        sig_html = (
            f"<b>{kind_txt}</b> pending. "
            f"Close {fmt_price(c['close'], fi)}, {c['pct_below']:.1f}% below pivot {fmt_price(c['pivot'], fi)}."
        )
        entry_html = (
            f"<b>Entry:</b> buy-stop {fmt_price(c['buy_stop'], fi)} for half; "
            f"keep it only if the day closes above the pivot on volume ≥ {c['vol_modern']:,} (Modern) "
            f"or {c['vol_classic']:,} (Classic). Other half on a pullback that holds "
            f"{fmt_price(c['pivot'], fi)}–{fmt_price(c['pullback_hi'], fi)}."
        )

    stock_rs_label = f"RS {fmt_pct_signed(c['stock_rs'], 0)}"
    marks = (
        f"<span class='k'>Stock</span><span class='v'>{stage_span(c['stock_stage'], stock_rs_label)}</span>"
        f"<span class='k'>Market</span><span class='v'>{stage_span(c['market_stage'])}</span>"
        f"<span class='k'>Group</span><span class='v'>{stage_span(c['group_stage'])} {html.escape(c['sector'] or 'n/a')}</span>"
        f"<span class='k'>Industry</span><span class='v'>{stage_span(c['industry_stage'])} {html.escape(c['industry'] or 'n/a')}</span>"
        f"<span class='k'>ETF</span><span class='v'>{stage_span(c['etf_stage'])} {html.escape(c['etf_code'])}</span>"
    )

    if c["classic_off"]:
        classic_html = f"<div class='plan off'><b class='t'>Classic 1988</b>{html.escape(c['classic_off'])}</div>"
    else:
        wide = ", wide" if c["classic_stop_pct"] > 15.0 else ""
        classic_html = (
            "<div class='plan'><b class='t'>Classic 1988</b><dl>"
            f"<dt>Stop</dt><dd>{fmt_price(c['classic_stop'], fi)} (−{c['classic_stop_pct']:.1f}%{wide})</dd>"
            f"<dt>Target</dt><dd>{fmt_price(c['classic_target'], fi)}</dd>"
            f"<dt>Reward/risk</dt><dd>{c['classic_rr']:.2f}</dd>"
            f"<dt>Trail</dt><dd>30-week avg {fmt_price(c['sma150'], fi)}</dd>"
            "</dl></div>"
        )

    m_wide = ", wide" if c["modern_stop_pct"] > 15.0 else ""
    modern_html = (
        "<div class='plan'><b class='t'>Modern 2026</b><dl>"
        f"<dt>Stop</dt><dd>{fmt_price(c['modern_stop'], fi)} (−{c['modern_stop_pct']:.1f}%{m_wide})</dd>"
        f"<dt>Target 1</dt><dd>{fmt_price(c['modern_t1'], fi)} trim ⅓</dd>"
        f"<dt>Target 2</dt><dd>{fmt_price(c['modern_t2'], fi)}</dd>"
        f"<dt>Reward/risk</dt><dd>{c['modern_rr']:.2f}</dd>"
        f"<dt>Trail</dt><dd>50-day avg {fmt_price(c['sma50'], fi)}</dd>"
        "</dl></div>"
    )

    return (
        f"<div class='{cls}'>"
        f"<div class='head'><div><span class='tk'>{html.escape(c['symbol'])}</span> "
        f"<span class='nm'>{html.escape(c['name'])}</span></div>{tag}</div>"
        f"<div class='sig'>{sig_html}</div>"
        f"<div class='marks'>{marks}</div>"
        f"<div class='entry'>{entry_html}</div>"
        f"<div class='plans'>{classic_html}{modern_html}</div>"
        f"</div>"
    )


HTML_HEAD = """<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width, initial-scale=1'><link rel='manifest' href='manifest.webmanifest'><meta name='theme-color' content='#1f6fd0'><link rel='icon' type='image/png' href='icons/favicon-32.png'><link rel='apple-touch-icon' href='icons/apple-touch-icon.png'><meta name='mobile-web-app-capable' content='yes'><meta name='apple-mobile-web-app-capable' content='yes'><meta name='apple-mobile-web-app-title' content='Weinstein'><meta name='apple-mobile-web-app-status-bar-style' content='default'>
<title>Weinstein Live Signals</title><link rel='stylesheet' href='https://fonts.googleapis.com/css2?family=Inter:wght@400;600&family=Space+Grotesk:wght@600;700&display=swap'><style>
/* layout: one column, 1120px; forest tables scroll in their own wrappers; signals are cards in a wrapping grid */
:root{--bg:#f6f7f9;--surface:#ffffff;--fg:#11151b;--muted:#566170;--line:#dde2e8;--accent:#1f6fd0;
  --s1:#e8ecf1;--s2:#d5efd9;--s3:#fbe9bd;--s4:#f6d5d5;--strong:#eaf7ec;--strong-line:#2e9b4a;--weak-line:#c9504f;
  --note:#fff5d9;--note-line:#e0a000;
  --display:'Space Grotesk',Segoe UI,Arial,sans-serif;--body:Inter,Segoe UI,Arial,sans-serif}
@media (prefers-color-scheme: dark){:root:not([data-theme="light"]){--bg:#0e1217;--surface:#161b22;--fg:#eceff3;--muted:#a0abb9;--line:#2a323d;--accent:#62a2ee;
  --s1:#2a323d;--s2:#1c4a2a;--s3:#59460f;--s4:#5c2525;--strong:#14291b;--strong-line:#49b867;--weak-line:#d86a69;
  --note:#372f12;--note-line:#c98500;color-scheme:dark}}
:root[data-theme="dark"]{--bg:#0e1217;--surface:#161b22;--fg:#eceff3;--muted:#a0abb9;--line:#2a323d;--accent:#62a2ee;
  --s1:#2a323d;--s2:#1c4a2a;--s3:#59460f;--s4:#5c2525;--strong:#14291b;--strong-line:#49b867;--weak-line:#d86a69;
  --note:#372f12;--note-line:#c98500;color-scheme:dark}
body{font-family:var(--body);background:var(--bg);color:var(--fg);line-height:1.5;padding-block:24px;
  padding-left:max(16px,env(safe-area-inset-left,0px));padding-right:max(16px,env(safe-area-inset-right,0px))}
main{max-width:1120px;margin:auto;min-width:0}
h1,h2,h3{font-family:var(--display);text-wrap:balance;margin:0}
h1{font-size:28px} h2{font-size:21px;margin-top:40px;padding-bottom:6px;border-bottom:1px solid var(--line)}
h3{font-size:15px;margin-top:22px}
p{font-size:14px;max-width:72ch;margin:8px 0} .muted{color:var(--muted);font-size:13px}
.note{background:var(--note);border-left:3px solid var(--note-line);padding:8px 12px;font-size:13.5px;margin:12px 0}
.wrap{overflow-x:auto;margin:8px 0 4px}
table{border-collapse:collapse;width:100%;font-size:13px;background:var(--surface)}
th,td{padding:6px 9px;border-bottom:1px solid var(--line);text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
th{color:var(--muted);font-weight:600;font-size:12px} td.l,th.l{text-align:left}
.st{display:inline-block;padding:1px 8px;border-radius:9px;font-size:11.5px;white-space:nowrap;color:var(--fg)}
.s0{background:var(--surface);border:1px solid var(--line)}.s1{background:var(--s1)}.s2{background:var(--s2)}.s3{background:var(--s3)}.s4{background:var(--s4)}
.chips{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:6px 16px;font-size:12.5px;margin-top:8px}
.chips div{display:flex;gap:6px;align-items:baseline;flex-wrap:wrap;min-width:0}
.bar{display:flex;flex-wrap:wrap;gap:10px 18px;align-items:center;margin:10px 0;font-size:13.5px}
.bar label{display:flex;gap:6px;align-items:center;cursor:pointer}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:12px;margin-top:10px}
.card{background:var(--surface);border:1px solid var(--line);border-radius:6px;padding:12px 14px;min-width:0;display:flex;flex-direction:column;gap:8px}
.card.strong{background:var(--strong);border-color:var(--strong-line);border-width:2px}
.card.weak{border-left:3px solid var(--weak-line)}
.head{display:flex;justify-content:space-between;gap:8px;align-items:baseline;flex-wrap:wrap}
.tk{font-family:var(--display);font-weight:700;font-size:17px} .nm{font-size:12.5px;color:var(--muted);overflow-wrap:anywhere}
.tag{font-size:11px;font-weight:600;letter-spacing:.04em;text-transform:uppercase;padding:2px 7px;border-radius:3px;border:1px solid var(--line);white-space:nowrap}
.tag.go{background:var(--strong-line);color:#fff;border-color:var(--strong-line)} .tag.no{color:var(--weak-line);border-color:var(--weak-line)}
.sig{font-size:13px} .marks{display:grid;grid-template-columns:auto 1fr;gap:3px 10px;font-size:12.5px;align-items:baseline}
.marks span.k{color:var(--muted)} .marks span.v{min-width:0;overflow-wrap:anywhere}
.plans{display:grid;grid-template-columns:1fr 1fr;gap:10px;border-top:1px solid var(--line);padding-top:8px}
.plan{font-size:12.5px;min-width:0} .plan b.t{display:block;font-family:var(--display);font-size:12.5px;margin-bottom:3px}
.plan dl{margin:0;display:grid;grid-template-columns:auto 1fr;gap:1px 8px} .plan dt{color:var(--muted)} .plan dd{margin:0;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.plan.off{color:var(--muted)}
.entry{font-size:12.5px;border-top:1px solid var(--line);padding-top:8px}
</style><main>"""

HTML_TAIL = """<h2>3. How to read a card</h2><p><b>Stage 2A breakout:</b> the stock was in Stage 1 or 4 within the last 60 sessions and closes above its 65-day high, above the 150 and 200-day averages, with positive relative strength. <b>Stage 2 repeat buy:</b> an established Stage 2 stock breaks out of a consolidation of 30 sessions that is no more than 20% deep.</p><p><b>Classic 1988:</b> 2A breakouts only, volume at least 2x the 50-day average, no buys in a Stage 4 market. Stop just under the lower of the 20-day low and the 30-week (150-day) average, then trail the 30-week average.</p><p><b>Modern 2026:</b> volume at least 1.5x, repeat buys allowed. Exit on a close 7% back below the pivot or below the 50-day average, whichever is higher. Target 1 is the nearer of two levels, where one third is trimmed: 20% above the 50-day average, or the measured move. Target 2 is the farther one. Reward/risk uses Target 1.</p></main><script>
const box=document.getElementById('only-strong');
function apply(){document.querySelectorAll('.card').forEach(c=>{c.hidden=box.checked&&!c.classList.contains('strong')});
  document.querySelectorAll('[data-count]').forEach(e=>{const n=[...e.parentElement.parentElement.querySelectorAll('.card')].filter(c=>!c.hidden).length;e.textContent=n});}
box.addEventListener('change',apply);
</script>
<script>if('serviceWorker' in navigator)navigator.serviceWorker.register('sw.js');</script>"""


def run(args: argparse.Namespace) -> dict[str, Any]:
    now_utc = datetime.now(timezone.utc)
    if args.asof:
        end_dt = (datetime.strptime(args.asof, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
        start_dt = (datetime.strptime(args.asof, "%Y-%m-%d") - timedelta(days=560)).strftime("%Y-%m-%d")
    else:
        end_dt = (now_utc + timedelta(days=1)).strftime("%Y-%m-%d")
        start_dt = (now_utc - timedelta(days=560)).strftime("%Y-%m-%d")

    universes = json.loads(Path(args.universes).read_text(encoding="utf-8"))

    # Collect all symbols
    index_syms = [sym for m in MARKETS for sym, _ in m["indices"]]
    etf_syms = [s for s, _ in COUNTRY_ETFS + US_SECTOR_ETFS + US_INDUSTRY_ETFS]
    member_syms = [
        item["symbol"]
        for m in MARKETS
        for item in universes["markets"][m["code"]]["members"]
    ]
    all_syms = list(dict.fromkeys(index_syms + etf_syms + member_syms))
    print(f"Downloading daily bars for {len(all_syms)} symbols ({start_dt} to {end_dt})...")
    t0 = time.time()
    raw_bars = download_chunked(all_syms, start=start_dt, end=end_dt, threads=8, cache_path=args.cache)
    print(f"Downloaded {len(raw_bars)}/{len(all_syms)} symbols in {time.time() - t0:.1f}s.")

    # Trim US benchmarks & ETFs to completed US daily bars
    spx_df = trim_incomplete_today(raw_bars.get("^GSPC", pd.DataFrame()), now_utc, 21.25, args.asof)
    if spx_df.empty:
        raise RuntimeError("Failed to download S&P 500 (^GSPC) daily bars")
    spx_close = spx_df["Close"].astype(float)

    # Evaluate ETFs (US-listed, completed US session)
    etf_info: dict[str, dict[str, Any]] = {}
    for sym, label in COUNTRY_ETFS + US_SECTOR_ETFS + US_INDUSTRY_ETFS:
        df = trim_incomplete_today(raw_bars.get(sym, pd.DataFrame()), now_utc, 21.25, args.asof)
        if len(df) < 225:
            etf_info[sym] = {"symbol": sym, "label": label, "stage": 0, "sub": "", "rs": 0.0}
            continue
        c = df["Close"].astype(float)
        res = classify_series_at(c, len(c) - 1)
        rs_val = float(compute_rs_series(c, spx_close).iloc[-1])
        if res is None or not np.isfinite(rs_val):
            etf_info[sym] = {"symbol": sym, "label": label, "stage": 0, "sub": "", "rs": 0.0}
        else:
            st, sub, _ = res
            etf_info[sym] = {"symbol": sym, "label": label, "stage": st, "sub": sub, "rs": rs_val}

    hourly_filled_names: list[str] = []
    market_dates: dict[str, str] = {}
    section1_parts: list[str] = []
    section2_parts: list[str] = []
    summary: dict[str, Any] = {
        "generated_utc": now_utc.strftime("%Y-%m-%d %H:%M UTC"),
        "markets": {},
    }

    for mcfg in MARKETS:
        mcode = mcfg["code"]
        mname = mcfg["name"]
        m_close_hr = mcfg["close_utc_hour"]
        u_entry = universes["markets"][mcode]
        members = u_entry["members"]

        # Trim member bars & determine latest completed market session date
        member_dfs: dict[str, pd.DataFrame] = {}
        latest_dates: list[pd.Timestamp] = []
        for item in members:
            sym = item["symbol"]
            df = trim_incomplete_today(raw_bars.get(sym, pd.DataFrame()), now_utc, m_close_hr, args.asof)
            if len(df) >= 225:
                member_dfs[sym] = df
                latest_dates.append(df.index[-1])

        if not latest_dates:
            raise RuntimeError(f"No valid member data for market {mcode}")

        # Modal latest date among active constituents = latest completed session for this market
        mkt_target_date = pd.Series(latest_dates).mode().iloc[0]
        market_dates[mcode] = mkt_target_date.strftime("%Y-%m-%d")

        # Evaluate market indices (with hourly fallback if Yahoo delayed the daily bar)
        idx_rows_html = []
        primary_stage = 0
        for isym, ilabel in mcfg["indices"]:
            idf = trim_incomplete_today(raw_bars.get(isym, pd.DataFrame()), now_utc, m_close_hr, args.asof)
            if not args.asof and (idf.empty or idf.index[-1] < mkt_target_date):
                idf, filled = fill_index_from_hourly(isym, idf, mkt_target_date)
                if filled:
                    hourly_filled_names.append(ilabel)
            res = classify_series_at(idf["Close"].astype(float), len(idf) - 1) if len(idf) >= 221 else None
            if res is None:
                idx_rows_html.append(
                    f"<tr><td class='l'>{html.escape(ilabel)}</td><td class='l'>{stage_span(0)}</td>"
                    "<td>—</td><td>—</td><td>—</td><td>—</td><td>—</td></tr>"
                )
            else:
                st, sub, met = res
                if isym == mcfg["benchmark"]:
                    primary_stage = st
                idx_rows_html.append(
                    f"<tr><td class='l'>{html.escape(ilabel)}</td>"
                    f"<td class='l'>{stage_span(st, sub)}</td>"
                    f"<td>{fmt_index_close(met['close'])}</td>"
                    f"<td>{fmt_pct_signed(met['vs50'], 1)}</td>"
                    f"<td>{fmt_pct_signed(met['vs200'], 1)}</td>"
                    f"<td>{fmt_pct_signed(met['slope200'], 1)}</td>"
                    f"<td>{fmt_pct_signed(met['chg1m'], 1)}</td></tr>"
                )

        # Member stage distribution + group/industry equal-weight indexes
        stage_counts = {1: 0, 2: 0, 3: 0, 4: 0}
        by_sector: dict[str, list[tuple[pd.Series, int]]] = {}
        by_industry: dict[str, list[pd.Series]] = {}

        for item in members:
            sym = item["symbol"]
            df = member_dfs.get(sym)
            if df is None:
                continue
            c = df["Close"].astype(float)
            res = classify_series_at(c, len(c) - 1)
            if res is None:
                continue
            st = res[0]
            stage_counts[st] = stage_counts.get(st, 0) + 1
            sec = item.get("sector") or ""
            ind = item.get("industry") or ""
            if sec:
                by_sector.setdefault(sec, []).append((c, st))
            if ind:
                by_industry.setdefault(ind, []).append(c)

        sector_stats: dict[str, dict[str, Any]] = {}
        for sec, entries in by_sector.items():
            n_tot = len(entries)
            n_s2 = sum(1 for _, st in entries if st == 2)
            ew = build_equal_weight_index([s for s, _ in entries])
            if ew is not None:
                res = classify_series_at(ew, len(ew) - 1)
                rs_val = float(compute_rs_series(ew, spx_close).iloc[-1])
                st = res[0] if res else 0
                rs_val = rs_val if np.isfinite(rs_val) else 0.0
            else:
                st, rs_val = 0, 0.0
            sector_stats[sec] = {
                "name": sec,
                "stage": st,
                "rs": rs_val,
                "count": n_tot,
                "s2_pct": round(100.0 * n_s2 / n_tot) if n_tot else 0,
            }

        industry_stats: dict[str, dict[str, Any]] = {}
        for ind, s_list in by_industry.items():
            ew = build_equal_weight_index(s_list)
            if ew is not None:
                res = classify_series_at(ew, len(ew) - 1)
                st = res[0] if res else 0
            else:
                st = 0
            industry_stats[ind] = {"name": ind, "stage": st}

        # Render Section 1 block for this market
        sec_chips = []
        for sinfo in sorted(
            [v for v in sector_stats.values() if v["count"] >= 3],
            key=lambda x: (x["stage"] != 2, -x["rs"]),
        ):
            sec_chips.append(
                f"<div>{stage_span(sinfo['stage'])} <span>{html.escape(sinfo['name'])}</span> "
                f"<span class='muted'>RS {fmt_pct_signed(sinfo['rs'], 0)} · {sinfo['s2_pct']}% of {sinfo['count']} in Stage 2</span></div>"
            )

        section1_parts.append(
            f"<h3>{html.escape(mname)}</h3><div class='wrap'><table>"
            "<tr><th class='l'>Index</th><th class='l'>Stage</th><th>Close</th>"
            "<th>vs 50-day</th><th>vs 200-day</th><th>200-day slope (1 month)</th><th>1-month change</th></tr>\n"
            + "\n".join(idx_rows_html)
            + "\n</table></div>\n"
            f"<p class='muted'>{html.escape(u_entry['label'])}: "
            f"{stage_counts[1]} in Stage 1, {stage_counts[2]} in Stage 2, "
            f"{stage_counts[3]} in Stage 3, {stage_counts[4]} in Stage 4.</p>\n"
            f"<div class='chips'>{''.join(sec_chips)}</div>"
        )

        # Evaluate stock signals for Section 2
        cards: list[dict[str, Any]] = []
        force_int = mcfg["price_decimals"] == 0
        for item in members:
            sym = item["symbol"]
            df = member_dfs.get(sym)
            if df is None:
                continue
            sec = item.get("sector") or ""
            ind = item.get("industry") or ""
            g_info = sector_stats.get(sec, {"stage": 0})
            i_info = industry_stats.get(ind, {"stage": 0})
            etf_code = map_us_etf(sec, ind) if mcode == "US" else mcfg["country_etf"]
            e_stage = etf_info.get(etf_code, {}).get("stage", 0)

            card = evaluate_stock_signal(
                sym=sym,
                meta=item,
                df=df,
                spx_close=spx_close,
                market_stage=primary_stage,
                group_info=g_info,
                industry_info=i_info,
                etf_code=etf_code,
                etf_stage=e_stage,
                force_int_price=force_int,
            )
            if card is not None:
                cards.append(card)

        # Sort: All strong first, then triggered (most recent first), then pending (closest to pivot)
        cards.sort(
            key=lambda c: (
                not c["is_all_strong"],
                c["status"] != "triggered",
                c["days_ago"] if c["status"] == "triggered" else c["pct_below"],
                c["symbol"],
            )
        )

        n_trig = sum(1 for c in cards if c["status"] == "triggered")
        n_pend = sum(1 for c in cards if c["status"] == "pending")
        n_strong = sum(1 for c in cards if c["is_all_strong"])
        banner = MARKET_BANNER.get(primary_stage, "")

        if cards:
            cards_html = "<div class='cards'>" + "".join(render_card(c) for c in cards) + "</div>"
        else:
            cards_html = "<p>No signals.</p>"

        section2_parts.append(
            f"<section><h3>{html.escape(mname)} {stage_span(primary_stage)} — <span data-count>{len(cards)}</span> signals</h3>"
            f"<p class='muted'>{banner} {n_trig} triggered in the last 5 sessions, {n_pend} pending, {n_strong} all strong.</p>\n"
            f"{cards_html}</section>"
        )

        summary["markets"][mcode] = {
            "date": market_dates[mcode],
            "stage": primary_stage,
            "members_scanned": sum(stage_counts.values()),
            "stage_counts": stage_counts,
            "signals_total": len(cards),
            "triggered": n_trig,
            "pending": n_pend,
            "all_strong": n_strong,
            "triggered_tickers": [c["symbol"] for c in cards if c["status"] == "triggered"],
        }

    # Render ETF chip blocks
    def render_etf_chips(etf_list: list[tuple[str, str]]) -> str:
        items = [etf_info[s] for s, _ in etf_list if s in etf_info]
        items.sort(key=lambda x: (x["stage"] != 2, -x["rs"]))
        return "".join(
            f"<div>{stage_span(it['stage'], it['sub'])} <b>{html.escape(it['symbol'])}</b> "
            f"<span>{html.escape(it['label'])}</span> "
            f"<span class='muted'>RS {fmt_pct_signed(it['rs'], 0)}</span></div>"
            for it in items
        )

    etf_blocks = (
        f"<h3>Country ETFs</h3><div class='chips'>{render_etf_chips(COUNTRY_ETFS)}</div>\n"
        f"<h3>US sector ETFs</h3><div class='chips'>{render_etf_chips(US_SECTOR_ETFS)}</div>\n"
        f"<h3>US industry ETFs</h3><div class='chips'>{render_etf_chips(US_INDUSTRY_ETFS)}</div>\n"
        "<p class='muted'>RS is relative strength against the S&amp;P 500 (price ratio versus its own 200-day average). "
        "Group and industry stages are equal-weight indexes of the scanned members; n/a means fewer than three members.</p>"
    )

    date_line = " · ".join(f"{m['code']} {market_dates[m['code']]}" for m in MARKETS)
    gen_str = now_utc.strftime("%Y-%m-%d %H:%M UTC")
    hourly_note = ""
    if hourly_filled_names:
        hourly_note = (
            f"\n<p class='muted'>Index closes filled from that day's hourly bars because Yahoo had no daily bar: "
            f"{html.escape(', '.join(hourly_filled_names))}.</p>"
        )

    page = (
        HTML_HEAD
        + "\n<h1>Weinstein live signals</h1>\n"
        + f"<p class='muted'>Completed daily bars only. Data to {date_line}. Generated {gen_str}.</p>\n"
        + "<div class='note'>Mechanical output of the stage-analysis rules for study. It is not a recommendation, "
        + "and the levels are not checked against news, earnings dates or liquidity. Weinstein trails stops and does "
        + "not set price targets; the targets here are the measured move (base height added to the breakout level).</div>"
        + hourly_note
        + "\n<h2>1. Where every market is today</h2>\n"
        + "\n".join(section1_parts)
        + "\n"
        + etf_blocks
        + "\n<h2>2. Signals</h2><p>A card is highlighted <b>All strong</b> when the market, group, industry and ETF are all Stage 2 "
        + "and the stock has positive relative strength. <b>Weak backdrop</b> means the market or the group is Stage 4, "
        + "which Weinstein would not buy.</p><div class='bar'><label><input type='checkbox' id='only-strong'> Show only All strong</label></div>\n"
        + "\n".join(section2_parts)
        + "\n"
        + HTML_TAIL
        + "\n"
    )

    out_path = Path(args.out)
    out_path.write_text(page, encoding="utf-8")
    print(f"Wrote {out_path} ({len(page):,} bytes).")

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote summary JSON to {args.json_out}.")

    return summary


def main() -> None:
    ap = argparse.ArgumentParser(description="Generate Weinstein Live Signals PWA page.")
    ap.add_argument("--asof", help="Optional YYYY-MM-DD cutoff date for historical validation")
    ap.add_argument("--universes", default=str(DEFAULT_UNIVERSES), help="Path to universes.json")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="Output HTML path")
    ap.add_argument("--json-out", help="Optional path to save run summary JSON")
    ap.add_argument("--cache", help="Optional pickle file path to cache/reuse downloaded bars")
    args = ap.parse_args()
    summary = run(args)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
