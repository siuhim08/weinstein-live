# Weinstein Live Signals (PWA)

Daily Stan Weinstein stage-analysis scan across five equity markets — United States (S&P 500), Japan (Nikkei 225), Hong Kong (Hang Seng Index), South Korea (KOSPI 200), and Taiwan (Taiwan 50 plus large mid-caps) — published as an installable GitHub Pages Progressive Web App.

**Live URL:** https://siuhim08.github.io/weinstein-live/

> Research output only — not investment advice. Signals are mechanical outputs of stage-analysis rules and are not checked against news, earnings dates, or liquidity.

## Repository Structure

- `index.html` — Generated daily PWA page (market stages, country/sector/industry ETFs, and Stage 2A breakout / Stage 2 repeat buy signal cards with Classic 1988 and Modern 2026 trade plans)
- `manifest.webmanifest`, `sw.js`, `icons/` — Installable Progressive Web App shell with Network-First caching
- `data/universes.json` — Cached constituent lists and sector/industry metadata for all five markets
- `scripts/generate_weinstein.py` — Daily scanner and HTML generator (Yahoo Finance completed daily bars with hourly-bar fallback for delayed Asian index closes)
- `scripts/build_universes.py` — Constituent universe refresher (Wikipedia index tables + Taiwan Stock Exchange OpenAPI + Yahoo Finance sector/industry metadata)
- `requirements.txt` — Python dependencies

## Running Locally

```bash
python3 -m pip install -r requirements.txt
python3 scripts/generate_weinstein.py --out index.html
```

To validate against a historical cutoff date:

```bash
python3 scripts/generate_weinstein.py --asof 2026-12-08 --out /tmp/weinstein-check.html
```

To refresh index constituents and sector/industry metadata (for example quarterly):

```bash
python3 scripts/build_universes.py
```

## Automated Daily Schedule

Updated automatically via an Antigravity weekday schedule after the United States market close (`21:50 UTC` / `05:50` UTC+8), committing and pushing the refreshed `index.html` to `main` so GitHub Pages deploys automatically.
