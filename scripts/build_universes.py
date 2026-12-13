#!/usr/bin/env python3
"""Build and cache constituent universes for Weinstein Live Signals.

Fetches constituent tables for:
  - United States: S&P 500 (Wikipedia)
  - Japan: Nikkei 225 (Wikipedia)
  - Hong Kong: Hang Seng Index (Wikipedia)
  - South Korea: KOSPI 200 (Wikipedia)
  - Taiwan: Taiwan 50 (Wikipedia) + top TWSE large mid-caps by market cap (TWSE OpenAPI)

Enriches non-US sector/industry metadata via Yahoo Finance once and writes
`data/universes.json` so daily scans only need bulk OHLCV downloads.
"""

from __future__ import annotations

import concurrent.futures
import io
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests
import yfinance as yf
from bs4 import BeautifulSoup

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; WeinsteinLiveBuilder/1.0)"}
ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = ROOT / "data" / "universes.json"


def fetch_text(url: str, timeout: int = 20) -> str:
    r = requests.get(url, headers=HEADERS, timeout=timeout)
    r.raise_for_status()
    return r.text


def fetch_sp500() -> list[dict]:
    html = fetch_text("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies")
    df = pd.read_html(io.StringIO(html))[0]
    rows = []
    seen = set()
    for _, r in df.iterrows():
        raw = str(r["Symbol"]).strip()
        sym = raw.replace(".", "-")
        if not sym or sym in seen:
            continue
        seen.add(sym)
        rows.append({
            "symbol": sym,
            "name": str(r["Security"]).strip(),
            "sector": str(r["GICS Sector"]).strip(),
            "industry": str(r["GICS Sub-Industry"]).strip(),
        })
    return rows


def fetch_nikkei225() -> list[dict]:
    html = fetch_text("https://en.wikipedia.org/wiki/Nikkei_225")
    soup = BeautifulSoup(html, "html.parser")
    rows = []
    seen = set()
    for li in soup.select("#mw-content-text li"):
        txt = li.get_text(" ", strip=True)
        m = re.search(r"\(\s*TYO\s*:\s*([0-9A-Z]{4})\s*\)", txt)
        if not m:
            continue
        code = m.group(1)
        sym = f"{code}.T"
        if sym in seen:
            continue
        seen.add(sym)
        name = re.sub(r"\s*\(\s*TYO\s*:.*$", "", txt).strip()
        rows.append({
            "symbol": sym,
            "name": name,
            "sector": "",
            "industry": "",
        })
    return rows


def fetch_hsi() -> list[dict]:
    html = fetch_text("https://en.wikipedia.org/wiki/Hang_Seng_Index")
    tables = pd.read_html(io.StringIO(html))
    target = None
    for t in tables:
        cols = [str(c).lower() for c in t.columns]
        if any("ticker" in c for c in cols) and len(t) >= 50:
            target = t
            break
    if target is None:
        raise RuntimeError("Could not find Hang Seng Index constituents table")
    rows = []
    seen = set()
    for _, r in target.iterrows():
        raw = str(r.iloc[0]).strip()
        m = re.search(r"(\d+)", raw)
        if not m:
            continue
        code = m.group(1).zfill(4)
        sym = f"{code}.HK"
        if sym in seen:
            continue
        seen.add(sym)
        name = str(r.iloc[1]).strip()
        sub_index = str(r.iloc[2]).strip() if len(r) > 2 else ""
        rows.append({
            "symbol": sym,
            "name": name,
            "sector": sub_index,
            "industry": "",
        })
    return rows


def fetch_kospi200() -> list[dict]:
    html = fetch_text("https://en.wikipedia.org/wiki/KOSPI_200")
    tables = pd.read_html(io.StringIO(html))
    target = None
    for t in tables:
        cols = [str(c).lower() for c in t.columns]
        if any("symbol" in c for c in cols) and len(t) >= 150:
            target = t
            break
    if target is None:
        raise RuntimeError("Could not find KOSPI 200 constituents table")
    rows = []
    seen = set()
    for _, r in target.iterrows():
        raw = str(r["Symbol"]).strip()
        m = re.search(r"([0-9A-Za-z]{6})", raw)
        if not m:
            m = re.search(r"(\d+)", raw)
        if not m:
            continue
        code = m.group(1).upper().zfill(6)
        sym = f"{code}.KS"
        if sym in seen:
            continue
        seen.add(sym)
        rows.append({
            "symbol": sym,
            "name": str(r["Company"]).strip(),
            "sector": str(r["GICS Sector"]).strip(),
            "industry": "",
        })
    return rows


def fetch_taiwan_large_mid(target_count: int = 115) -> list[dict]:
    # 1. Start with Taiwan 50 constituents from Wikipedia
    tw50_codes: list[str] = []
    try:
        html = fetch_text("https://zh.wikipedia.org/wiki/%E8%87%BA%E7%81%A350%E6%8C%87%E6%95%B8")
        tables = pd.read_html(io.StringIO(html))
        t0 = tables[0]
        for col in t0.columns:
            if "代號" in str(col):
                for val in t0[col].dropna():
                    m = re.search(r"(\d{4})", str(val))
                    if m and m.group(1) not in tw50_codes:
                        tw50_codes.append(m.group(1))
    except Exception as e:
        print(f"Warning: TW50 Wikipedia parse failed ({e}); relying on TWSE OpenAPI market cap")

    # 2. Fetch all TWSE companies + latest prices to rank by market cap
    comp_resp = requests.get(
        "https://openapi.twse.com.tw/v1/opendata/t187ap03_L",
        headers=HEADERS,
        timeout=25,
    )
    comp_resp.raise_for_status()
    companies = comp_resp.json()

    px_resp = requests.get(
        "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_AVG_ALL",
        headers=HEADERS,
        timeout=25,
    )
    px_resp.raise_for_status()
    price_map: dict[str, float] = {}
    for item in px_resp.json():
        code = str(item.get("Code", "")).strip()
        px_str = str(item.get("ClosingPrice", "")).replace(",", "").strip()
        try:
            px = float(px_str)
            if px > 0:
                price_map[code] = px
        except ValueError:
            pass

    meta_map: dict[str, dict] = {}
    ranked: list[tuple[float, str]] = []
    for c in companies:
        code = str(c.get("公司代號", "")).strip()
        if not re.fullmatch(r"\d{4}", code):
            continue
        shares_str = str(c.get("已發行普通股數或TDR原股發行股數", "0")).replace(",", "").strip()
        try:
            shares = float(shares_str)
        except ValueError:
            shares = 0.0
        px = price_map.get(code, 0.0)
        mcap = shares * px
        en_name = str(c.get("英文簡稱", "")).strip()
        zh_name = str(c.get("公司簡稱", "")).strip()
        meta_map[code] = {"name": en_name or zh_name or code, "mcap": mcap}
        if mcap > 0:
            ranked.append((mcap, code))

    ranked.sort(reverse=True)
    selected: list[str] = []
    seen: set[str] = set()
    for code in tw50_codes:
        if code in meta_map and code not in seen:
            selected.append(code)
            seen.add(code)
    for _, code in ranked:
        if len(selected) >= target_count:
            break
        if code not in seen:
            selected.append(code)
            seen.add(code)

    rows = []
    for code in selected:
        rows.append({
            "symbol": f"{code}.TW",
            "name": meta_map[code]["name"],
            "sector": "",
            "industry": "",
        })
    return rows


def enrich_yahoo_metadata(
    rows: list[dict],
    keep_sector: bool = False,
    prefer_yahoo_name: bool = False,
    max_workers: int = 10,
) -> None:
    """Populate Yahoo Finance sector, industry (and optionally English name)."""

    def _fetch_one(item: dict) -> None:
        sym = item["symbol"]
        for attempt in range(2):
            try:
                info = yf.Ticker(sym).info or {}
                sec = info.get("sector") or ""
                ind = info.get("industry") or ""
                nm = info.get("shortName") or info.get("longName") or ""
                if sec and not keep_sector:
                    item["sector"] = str(sec).strip()
                if ind:
                    item["industry"] = str(ind).strip()
                if prefer_yahoo_name and nm:
                    item["name"] = str(nm).strip()
                return
            except Exception:
                time.sleep(0.4 * (attempt + 1))

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        list(pool.map(_fetch_one, rows))


def main() -> None:
    print("Fetching S&P 500...")
    us = fetch_sp500()
    print(f"  US: {len(us)} members")

    print("Fetching Nikkei 225...")
    jp = fetch_nikkei225()
    print(f"  JP: {len(jp)} members — enriching Yahoo sector/industry...")
    enrich_yahoo_metadata(jp, keep_sector=False, prefer_yahoo_name=False)

    print("Fetching Hang Seng Index...")
    hk = fetch_hsi()
    print(f"  HK: {len(hk)} members — enriching Yahoo sector/industry...")
    enrich_yahoo_metadata(hk, keep_sector=False, prefer_yahoo_name=False)

    print("Fetching KOSPI 200...")
    kr = fetch_kospi200()
    print(f"  KR: {len(kr)} members — enriching Yahoo industry (keeping KOSPI sectors)...")
    enrich_yahoo_metadata(kr, keep_sector=True, prefer_yahoo_name=False)

    print("Fetching Taiwan 50 + large mid-caps...")
    tw = fetch_taiwan_large_mid(target_count=115)
    print(f"  TW: {len(tw)} members — enriching Yahoo sector/industry/names...")
    enrich_yahoo_metadata(tw, keep_sector=False, prefer_yahoo_name=True)

    payload = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "markets": {
            "US": {"label": "S&P 500 members", "members": us},
            "JP": {"label": "Nikkei 225 members", "members": jp},
            "HK": {"label": "Hang Seng Index members", "members": hk},
            "KR": {"label": "KOSPI 200 members", "members": kr},
            "TW": {"label": "Taiwan 50 plus large mid-caps", "members": tw},
        },
    }

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(f"\nSaved {OUT_PATH}:")
    for code, m in payload["markets"].items():
        with_sec = sum(1 for x in m["members"] if x["sector"])
        with_ind = sum(1 for x in m["members"] if x["industry"])
        print(f"  {code}: {len(m['members'])} total, {with_sec} with sector, {with_ind} with industry")


if __name__ == "__main__":
    main()
