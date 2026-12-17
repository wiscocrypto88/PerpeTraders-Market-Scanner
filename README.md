# Market Scanner

Scans crypto spot and perpetuals for anything that can move price, and groups the
results by **type of impact**. It runs on your PC and uses only free public data
with no keys or accounts.

**Start it:** double-click `Start Scanner.bat`. It opens http://127.0.0.1:8797.
Keep the black window open while you use it.

## Data sources (all free)

| Source | What it gives |
|---|---|
| Hyperliquid | ~235 perps: price, funding, open interest, order-book depth, 15m candles, OI-cap list |
| Hyperliquid `predictedFundings` | Binance and Bybit perp funding too (Binance.com data, readable from the US) |
| Coinbase | US spot: 24h stats and 30-day volume |
| Binance.US | US spot: 24h stats |
| ForexFactory | This week's macro calendar (CPI, FOMC, NFP...) |

## Impact groups

| Family | Group | Flags when |
|---|---|---|
| Event | Macro events | USD high/medium-impact release in the next 36h |
| Event | Listing changes | New or delisted Hyperliquid perp (kept 3 days) |
| Event | Open-interest cap hit | Hyperliquid blocks new positions |
| Price | Big movers (24h) | 24h move of 8% / 15% / 25% |
| Price | Moving now (1h) | 1h move of 3% / 6% / 10% |
| Price | At 24h high / low | Within 0.4% of the edge of a 4%+ range |
| Price | Decoupled from BTC | 24h move differs from BTC by 10% / 20% / 35% |
| Activity | Volume surge | 24h volume 2.5x+ its 30-day average, or the last hour 3x+ normal |
| Activity | Volatility expansion | Last hour's range 2.5x+ the normal hourly range |
| Leverage | Crowded positioning | Funding beyond ±50% / 100% / 200% a year, or a funding flip |
| Leverage | Funding gap | Hyperliquid, Binance and Bybit funding 40%+ a year apart |
| Leverage | Leverage building | OI up 8%+ in an hour (labels longs vs shorts by price) |
| Leverage | Deleveraging | OI down 8%+ in an hour (liquidations / short covering) |
| Dislocation | Perp premium / discount | Perp 0.25%+ away from the spot index |
| Dislocation | US spot premium | Coinbase 0.4%+ away from the global index |
| Liquidity | Thin order book | Impact bid/ask 0.3%+ apart |

Severity is 1-3 (the three numbers). Thresholds live at the top of `scanner.py`
in `T = {...}`. Restart the scanner after editing them.

**Warm-up:** OI changes and funding flips need about 50 minutes of history. History
is saved to `scanner_state.json`, so restarts keep it (up to 4 hours).

**These flags mark unusual conditions, not trade signals.** None of the thresholds
have been backtested.

## Not covered yet
- CME futures and NYSE/CBOE: real-time data is licensed (broker feed or a vendor).
- News, token unlocks, a liquidations feed: no reliable free source found yet.

---
Made by **The PerpeTraders**. Join us on Discord: https://discord.gg/cGeXfGw3GN

*For education and convenience only. Not financial advice. Trading involves risk.*
