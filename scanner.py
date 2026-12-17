#!/usr/bin/env python3
"""Market Scanner: crypto spot + perpetuals, grouped by the type of price impact.

Free public data only, no API keys:
  Hyperliquid  - perps: price, funding, open interest, order-book depth, candles,
                 plus predicted funding on Binance and Bybit perps
  Coinbase     - US spot: 24h stats and 30-day volume
  Binance.US   - US spot: 24h stats
  ForexFactory - this week's macro calendar (CPI, FOMC, NFP...)

Run:   python scanner.py        then open http://127.0.0.1:8797
Stdlib only (Python 3.9+).
"""
import json
import os
import statistics
import threading
import time
import traceback
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("SCANNER_PORT", "8797"))
HL_URL = "https://api.hyperliquid.xyz/info"
UA = "market-scanner/1.0"
STATE_FILE = os.path.join(HERE, "scanner_state.json")

# ---------------------------------------------------------------------------
# Thresholds. Each tuple is (severity 1, severity 2, severity 3), compared to
# the absolute value. None of these are backtested: they mark "unusual", not
# "tradeable". Edit freely.
# ---------------------------------------------------------------------------
T = {
    "min_perp_vol": 1_000_000,      # $ 24h volume for a perp to be scanned
    "min_spot_vol": 250_000,        # $ 24h volume for a spot pair to be scanned
    "move24": (8, 15, 25),          # % 24h change
    "move1h": (3, 6, 10),           # % change over the last hour
    "vol_surge_30d": (2.5, 4, 8),   # 24h volume / 30-day daily average (Coinbase)
    "vol_surge_1h": (3, 5, 10),     # last hour volume / avg hourly volume prior 24h
    "vol_expansion": (2.5, 4, 7),   # last hour range / median hourly range prior 24h
    "funding_ann": (50, 100, 200),  # % annualized funding
    "funding_gap_ann": (40, 80, 150),  # % annualized gap between exchanges
    "premium": (0.25, 0.5, 1.0),    # % perp mark vs spot index (oracle)
    "us_premium": (0.4, 0.8, 1.5),  # % Coinbase price vs global spot index
    "oi_change_1h": (8, 15, 30),    # % open-interest change over ~1 hour
    "rel_btc": (10, 20, 35),        # % 24h change minus BTC's 24h change
    "slippage": (0.3, 0.8, 2.0),    # % width between impact bid and ask
    "range_edge": 0.4,              # % from the 24h high/low counts as "at" it
    "min_range": 4.0,               # % 24h range required for a breakout flag
    "macro_ahead_h": 36,            # hours ahead to list macro events
    "macro_after_h": 2,             # hours after release to keep them
    "candle_top_n": 60,             # perps (by volume) that get 15m candles
    "listing_days": 3,              # days a listing change stays flagged
}

GROUPS = [
    # id, name, family, what it means
    ("macro", "Macro events", "Event",
     "Scheduled economic releases. High-impact USD events move every risk asset at once."),
    ("listing", "Listing changes", "Event",
     "New or delisted Hyperliquid perps. New listings bring volatility and thin books; delistings force positions closed."),
    ("oicap", "Open-interest cap hit", "Event",
     "Hyperliquid has stopped new positions on this perp. Only closing trades are possible, which can push price one way."),
    ("move24", "Big movers (24h)", "Price",
     "Large 24-hour moves. Attention and momentum, and also where reversals and liquidations cluster."),
    ("move1h", "Moving now (1h)", "Price",
     "Large moves in the last hour. Something is happening right now."),
    ("breakout", "At 24h high / low", "Price",
     "Pressing the edge of a wide 24-hour range. Stops and breakout orders sit just beyond it."),
    ("relbtc", "Decoupled from BTC", "Price",
     "Moving very differently from Bitcoin, so the move is coin-specific (news, flows, a narrative)."),
    ("volume", "Volume surge", "Activity",
     "Trading far above normal. Usually news, a listing, a whale or a fund moving."),
    ("volexp", "Volatility expansion", "Activity",
     "The last hour's range is several times the normal hourly range. Quiet has turned into movement."),
    ("funding", "Crowded positioning (funding)", "Leverage",
     "Extreme funding. Positive means longs are paying and crowded (downside flush risk); negative means shorts are crowded (squeeze risk)."),
    ("fundgap", "Funding gap between exchanges", "Leverage",
     "Funding differs a lot between Hyperliquid, Binance and Bybit. Arbitrage traders lean on the gap, and one venue is positioned differently."),
    ("oibuild", "Leverage building (OI rising)", "Leverage",
     "Open interest jumped in the last hour: new positions are opening. Price direction shows which side is aggressive."),
    ("delever", "Deleveraging (OI falling)", "Leverage",
     "Open interest dropped sharply in the last hour: positions are closing or being liquidated."),
    ("premium", "Perp premium / discount", "Dislocation",
     "The perp trades away from the spot index. Funding and arbitrage pull them back together."),
    ("uspremium", "US spot premium (Coinbase)", "Dislocation",
     "Coinbase price differs from the global spot index. A premium means US buyers are paying up; a discount means US selling."),
    ("thin", "Thin order book", "Liquidity",
     "Wide gap between the price you could actually buy and sell size at. Orders move price more than usual here."),
]
GROUP_IDS = [g[0] for g in GROUPS]


def tier(x, levels):
    """Severity 0-3 for abs(x) against (s1, s2, s3)."""
    a = abs(x)
    if a >= levels[2]:
        return 3
    if a >= levels[1]:
        return 2
    if a >= levels[0]:
        return 1
    return 0


def fnum(v, default=None):
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------
def http_json(url, body=None, timeout=20):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={
        "User-Agent": UA,
        "Content-Type": "application/json",
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def hl(body):
    return http_json(HL_URL, body)


def hl_base(name):
    """Hyperliquid's kPEPE = 1000 PEPE. Returns (base symbol, price divisor)."""
    if len(name) > 1 and name[0] == "k" and name[1:].isupper():
        return name[1:], 1000.0
    return name, 1.0


# ---------------------------------------------------------------------------
# Shared state
# ---------------------------------------------------------------------------
LOCK = threading.Lock()
SRC = {}            # source name -> {"ok": bool, "t": epoch, "err": str}
DATA = {}           # source name -> parsed payload
HIST = {}           # perp name -> list of [t, mark, oi, funding], ~1/min, 4h
CANDLES = {}        # perp name -> list of 15m candles (dicts)
KNOWN = {"perps": {}, "events": []}   # listing tracking, persisted
RESULT = {"status": "starting", "groups": [], "assets": {}}


def mark_source(name, ok, err=""):
    with LOCK:
        SRC[name] = {"ok": ok, "t": time.time(), "err": err[:200]}


def load_state():
    global HIST, KNOWN
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            s = json.load(f)
        cutoff = time.time() - 4 * 3600
        HIST = {k: [p for p in v if p[0] >= cutoff] for k, v in s.get("hist", {}).items()}
        KNOWN = s.get("known", KNOWN)
    except FileNotFoundError:
        pass
    except Exception:
        traceback.print_exc()


def save_state():
    with LOCK:
        payload = {"hist": HIST, "known": KNOWN}
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f)
    os.replace(tmp, STATE_FILE)


# ---------------------------------------------------------------------------
# Fetchers
# ---------------------------------------------------------------------------
def fetch_hyperliquid():
    meta, ctxs = hl({"type": "metaAndAssetCtxs"})
    perps = {}
    for u, c in zip(meta["universe"], ctxs):
        name = u["name"]
        base, div = hl_base(name)
        mark = fnum(c.get("markPx"))
        if mark is None:
            continue
        imp = c.get("impactPxs") or [None, None]
        perps[name] = {
            "name": name, "base": base, "div": div,
            "delisted": bool(u.get("isDelisted")),
            "mark": mark, "oracle": fnum(c.get("oraclePx")),
            "mid": fnum(c.get("midPx")),
            "prev": fnum(c.get("prevDayPx")),
            "funding": fnum(c.get("funding"), 0.0),
            "oi": fnum(c.get("openInterest"), 0.0),
            "vol": fnum(c.get("dayNtlVlm"), 0.0),
            "imp_bid": fnum(imp[0]), "imp_ask": fnum(imp[1]),
            "maxlev": u.get("maxLeverage"),
        }
    return perps


def fetch_predicted_funding():
    out = {}
    for coin, venues in hl({"type": "predictedFundings"}):
        rates = {}
        for venue, info in venues:
            if not info:
                continue
            r = fnum(info.get("fundingRate"))
            hrs = fnum(info.get("fundingIntervalHours"), 8.0) or 8.0
            if r is not None:
                rates[venue] = r / hrs   # per-hour rate
        out[coin] = rates
    return out


def fetch_oi_cap():
    return set(hl({"type": "perpsAtOpenInterestCap"}))


def fetch_coinbase():
    raw = http_json("https://api.exchange.coinbase.com/products/stats")
    out = {}
    for pid, s in raw.items():
        if not pid.endswith("-USD"):
            continue
        d = s.get("stats_24hour") or {}
        last, opn = fnum(d.get("last")), fnum(d.get("open"))
        vol = fnum(d.get("volume"), 0.0)
        vol30 = fnum((s.get("stats_30day") or {}).get("volume"), 0.0)
        if not last or not opn:
            continue
        out[pid[:-4]] = {
            "last": last, "open": opn,
            "high": fnum(d.get("high")), "low": fnum(d.get("low")),
            "vol": vol * last, "vol30_daily": vol30 / 30.0 * last,
            "chg": (last / opn - 1) * 100,
        }
    return out


def fetch_binance_us():
    raw = http_json("https://api.binance.us/api/v3/ticker/24hr")
    now_ms = time.time() * 1000
    out = {}
    for d in raw:
        sym = d["symbol"]
        # Skip dead pairs: Binance.US keeps reporting stale tickers.
        if now_ms - d.get("closeTime", 0) > 15 * 60 * 1000 or not d.get("count"):
            continue
        for quote in ("USD", "USDT"):
            if sym.endswith(quote):
                base = sym[: -len(quote)]
                last = fnum(d.get("lastPrice"))
                if not last or (base in out and quote == "USDT"):
                    continue    # prefer the USD pair when both exist
                out[base] = {
                    "last": last, "high": fnum(d.get("highPrice")),
                    "low": fnum(d.get("lowPrice")),
                    "vol": fnum(d.get("quoteVolume"), 0.0),
                    "chg": fnum(d.get("priceChangePercent"), 0.0),
                }
                break
    return out


def fetch_macro():
    req = urllib.request.Request(
        "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
        headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = json.loads(r.read().decode("utf-8"))
    events = []
    for e in raw:
        try:
            t = datetime.fromisoformat(e["date"]).timestamp()
        except Exception:
            continue
        events.append({
            "title": e.get("title", ""), "country": e.get("country", ""),
            "impact": e.get("impact", ""), "t": t,
            "forecast": e.get("forecast", ""), "previous": e.get("previous", ""),
        })
    return events


def fetch_candles(name):
    start = int((time.time() - 26 * 3600) * 1000)
    rows = hl({"type": "candleSnapshot",
               "req": {"coin": name, "interval": "15m", "startTime": start}})
    return [{"t": r["t"], "o": float(r["o"]), "h": float(r["h"]),
             "l": float(r["l"]), "c": float(r["c"]), "v": float(r["v"])} for r in rows]


def run_source(name, fn):
    try:
        val = fn()
        with LOCK:
            DATA[name] = val
        mark_source(name, True)
    except Exception as e:
        mark_source(name, False, f"{type(e).__name__}: {e}")


# ---------------------------------------------------------------------------
# History + listing tracking
# ---------------------------------------------------------------------------
def update_history(perps):
    now = time.time()
    cutoff = now - 4 * 3600
    with LOCK:
        for name, p in perps.items():
            h = HIST.setdefault(name, [])
            if h and now - h[-1][0] < 55:
                continue
            h.append([now, p["mark"], p["oi"], p["funding"]])
            while h and h[0][0] < cutoff:
                h.pop(0)


def point_ago(h, secs, min_secs):
    """Return the history point closest to `secs` ago, if at least `min_secs` old."""
    now = time.time()
    best = None
    for p in h:
        age = now - p[0]
        if age < min_secs:
            break
        if best is None or abs(age - secs) < abs((now - best[0]) - secs):
            best = p
    return best


def update_listings(perps):
    now = time.time()
    with LOCK:
        known = KNOWN["perps"]
        first_run = not known
        for name, p in perps.items():
            prev = known.get(name)
            if prev is None:
                known[name] = {"delisted": p["delisted"], "seen": now}
                if not first_run and not p["delisted"]:
                    KNOWN["events"].append({"name": name, "kind": "new", "t": now})
            elif p["delisted"] and not prev["delisted"]:
                prev["delisted"] = True
                KNOWN["events"].append({"name": name, "kind": "delisted", "t": now})
        keep = now - T["listing_days"] * 86400
        KNOWN["events"] = [e for e in KNOWN["events"] if e["t"] >= keep]


# ---------------------------------------------------------------------------
# Scan: turn raw data into flags
# ---------------------------------------------------------------------------
def pct(a, b):
    return (a / b - 1) * 100 if a and b else 0.0


def fmt_usd(v):
    if v >= 1e9:
        return f"${v / 1e9:.1f}B"
    if v >= 1e6:
        return f"${v / 1e6:.1f}M"
    if v >= 1e3:
        return f"${v / 1e3:.0f}K"
    return f"${v:.0f}"


def candle_stats(c):
    """From 15m candles (~26h): last-hour move, volume ratio, range ratio, 24h high/low."""
    if len(c) < 30:
        return None
    closed = c[:-1]                      # the last candle is still forming
    last4 = closed[-4:]
    prior = closed[-100:-4]
    if len(prior) < 40:
        return None
    hours = [prior[i:i + 4] for i in range(len(prior) % 4, len(prior), 4)]
    hr_vol = [sum(b["v"] for b in hb) for hb in hours]
    hr_rng = [max(b["h"] for b in hb) - min(b["l"] for b in hb) for hb in hours]
    v_last = sum(b["v"] for b in last4)
    r_last = max(b["h"] for b in last4 + [c[-1]]) - min(b["l"] for b in last4 + [c[-1]])
    avg_v = sum(hr_vol) / len(hr_vol) if hr_vol else 0
    med_r = statistics.median(hr_rng) if hr_rng else 0
    day = c[-96:]
    return {
        "open1h": last4[0]["o"],
        "vol_ratio": v_last / avg_v if avg_v else 0,
        "rng_ratio": r_last / med_r if med_r else 0,
        "hi24": max(b["h"] for b in day), "lo24": min(b["l"] for b in day),
    }


def scan():
    with LOCK:
        perps = dict(DATA.get("hyperliquid") or {})
        pf = dict(DATA.get("funding_venues") or {})
        oicap = set(DATA.get("oi_cap") or set())
        cb = dict(DATA.get("coinbase") or {})
        bn = dict(DATA.get("binance_us") or {})
        macro = list(DATA.get("macro") or [])
        hist = {k: list(v) for k, v in HIST.items()}
        candles = dict(CANDLES)
        events = list(KNOWN["events"])
        sources = {k: dict(v) for k, v in SRC.items()}

    now = time.time()
    flags = []
    assets = {}

    def asset(sym, price=None, chg=None, vol=0.0, kind=None):
        a = assets.setdefault(sym, {"sym": sym, "price": None, "chg24": None,
                                    "vol": 0.0, "perp": False, "spot": False})
        if price is not None and a["price"] is None:
            a["price"] = price
        if chg is not None and a["chg24"] is None:
            a["chg24"] = chg
        a["vol"] = max(a["vol"], vol or 0.0)
        if kind:
            a[kind] = True
        return a

    def flag(group, sym, sev, direction, value, text, venue):
        if sev <= 0:
            return
        flags.append({"group": group, "sym": sym, "sev": sev, "dir": direction,
                      "value": value, "text": text, "venue": venue})

    live = {n: p for n, p in perps.items()
            if not p["delisted"] and p["vol"] >= T["min_perp_vol"]}
    btc = perps.get("BTC")
    btc_chg = pct(btc["mark"], btc["prev"]) if btc else 0.0

    # Register assets: perps first, then spot.
    for n, p in live.items():
        asset(p["base"], p["mark"] / p["div"], pct(p["mark"], p["prev"]), p["vol"], "perp")
    for sym, s in cb.items():
        if s["vol"] >= T["min_spot_vol"]:
            asset(sym, s["last"], s["chg"], s["vol"], "spot")
    for sym, s in bn.items():
        if s["vol"] >= T["min_spot_vol"]:
            asset(sym, s["last"], s["chg"], s["vol"], "spot")

    # ---- Price: 24h movers and relative strength --------------------------
    for sym, a in assets.items():
        if a["chg24"] is None:
            continue
        chg = a["chg24"]
        venue = "Hyperliquid perp" if a["perp"] else ("Coinbase" if sym in cb else "Binance.US")
        flag("move24", sym, tier(chg, T["move24"]), "up" if chg > 0 else "down",
             round(chg, 2), f"{chg:+.1f}% in 24h", venue)
        if sym != "BTC" and btc:
            rel = chg - btc_chg
            flag("relbtc", sym, tier(rel, T["rel_btc"]), "up" if rel > 0 else "down",
                 round(rel, 2), f"{rel:+.1f}% vs BTC ({chg:+.1f}% vs {btc_chg:+.1f}%)", venue)

    # ---- Perp-level signals ----------------------------------------------
    warm_mins = 0.0
    for n, p in live.items():
        sym = p["base"]
        mark = p["mark"]

        # Funding
        ann = p["funding"] * 24 * 365 * 100
        flag("funding", sym, tier(ann, T["funding_ann"]), "down" if ann > 0 else "up",
             round(ann, 1),
             f"{p['funding'] * 100:+.4f}%/hr ({ann:+.0f}%/yr): "
             f"{'longs' if ann > 0 else 'shorts'} crowded",
             "Hyperliquid")

        # Funding gap across venues
        rates = pf.get(n) or pf.get(sym) or {}
        if len(rates) >= 2:
            hi_v = max(rates, key=rates.get)
            lo_v = min(rates, key=rates.get)
            gap = (rates[hi_v] - rates[lo_v]) * 24 * 365 * 100
            names = {"HlPerp": "Hyperliquid", "BinPerp": "Binance", "BybitPerp": "Bybit"}
            flag("fundgap", sym, tier(gap, T["funding_gap_ann"]), "both", round(gap, 1),
                 f"{gap:.0f}%/yr gap: {names.get(hi_v, hi_v)} {rates[hi_v]*876000:+.0f}% "
                 f"vs {names.get(lo_v, lo_v)} {rates[lo_v]*876000:+.0f}%",
                 "Hyperliquid / Binance / Bybit")

        # Premium vs spot index
        if p["oracle"]:
            prem = pct(mark, p["oracle"])
            flag("premium", sym, tier(prem, T["premium"]), "down" if prem > 0 else "up",
                 round(prem, 3),
                 f"perp {prem:+.2f}% {'above' if prem > 0 else 'below'} spot index",
                 "Hyperliquid")

            # Coinbase vs global index
            s = cb.get(sym)
            if s and s["vol"] >= T["min_spot_vol"]:
                usp = pct(s["last"], p["oracle"] / p["div"])
                flag("uspremium", sym, tier(usp, T["us_premium"]), "up" if usp > 0 else "down",
                     round(usp, 3),
                     f"Coinbase {usp:+.2f}% vs global index", "Coinbase")

        # Thin book
        if p["imp_bid"] and p["imp_ask"] and p["mid"]:
            slip = (p["imp_ask"] - p["imp_bid"]) / p["mid"] * 100
            flag("thin", sym, tier(slip, T["slippage"]), "both", round(slip, 3),
                 f"{slip:.2f}% between impact bid and ask (OI {fmt_usd(p['oi'] * mark)})",
                 "Hyperliquid")

        # OI cap
        if n in oicap:
            flag("oicap", sym, 2, "both", None, "at open-interest cap: no new positions",
                 "Hyperliquid")

        # History-based: OI change, funding flip, 1h move fallback
        h = hist.get(n) or []
        if h:
            warm_mins = max(warm_mins, (now - h[0][0]) / 60)
        ago = point_ago(h, 3600, 50 * 60)
        if ago:
            d_oi = pct(p["oi"], ago[2])
            d_px = pct(mark, ago[1])
            mins = round((now - ago[0]) / 60)
            sev = tier(d_oi, T["oi_change_1h"])
            if d_oi > 0:
                side = "longs adding" if d_px >= 0 else "shorts adding"
                flag("oibuild", sym, sev, "up" if d_px >= 0 else "down", round(d_oi, 2),
                     f"OI {d_oi:+.1f}%, price {d_px:+.1f}% in {mins}m: {side}", "Hyperliquid")
            else:
                side = "short covering" if d_px >= 0 else "long liquidations / exits"
                flag("delever", sym, sev, "up" if d_px >= 0 else "down", round(d_oi, 2),
                     f"OI {d_oi:+.1f}%, price {d_px:+.1f}% in {mins}m: {side}", "Hyperliquid")
            f_old = ago[3]
            if f_old and p["funding"] and (f_old > 0) != (p["funding"] > 0):
                a_old, a_new = f_old * 876000, p["funding"] * 876000
                if max(abs(a_old), abs(a_new)) >= T["funding_ann"][0] / 2:
                    # Funding flips are their own small signal; file under funding.
                    flag("funding", sym, 1, "up" if p["funding"] < 0 else "down",
                         round(a_new, 1),
                         f"funding flipped {a_old:+.0f}% to {a_new:+.0f}%/yr in {mins}m",
                         "Hyperliquid")

        # Candle-based (top perps by volume)
        cs = candle_stats(candles.get(n) or [])
        if cs:
            m1 = pct(mark, cs["open1h"])     # live mark vs the open one hour ago
            flag("move1h", sym, tier(m1, T["move1h"]), "up" if m1 > 0 else "down",
                 round(m1, 2), f"{m1:+.1f}% in the last hour", "Hyperliquid perp")
            vr = cs["vol_ratio"]
            flag("volume", sym, tier(vr, T["vol_surge_1h"]), "both", round(vr, 2),
                 f"last hour volume {vr:.1f}x the 24h hourly average", "Hyperliquid perp")
            rr = cs["rng_ratio"]
            flag("volexp", sym, tier(rr, T["vol_expansion"]), "both", round(rr, 2),
                 f"last hour range {rr:.1f}x the normal hourly range", "Hyperliquid perp")
            if sym not in cb and sym not in bn:
                rng = pct(cs["hi24"], cs["lo24"])
                px = mark
                if rng >= T["min_range"]:
                    if px >= cs["hi24"] * (1 - T["range_edge"] / 100):
                        flag("breakout", sym, 2 if px >= cs["hi24"] else 1, "up", round(rng, 1),
                             f"at 24h high (range {rng:.1f}%)", "Hyperliquid perp")
                    elif px <= cs["lo24"] * (1 + T["range_edge"] / 100):
                        flag("breakout", sym, 2 if px <= cs["lo24"] else 1, "down", round(rng, 1),
                             f"at 24h low (range {rng:.1f}%)", "Hyperliquid perp")
        elif ago:
            m1 = pct(mark, ago[1])
            flag("move1h", sym, tier(m1, T["move1h"]), "up" if m1 > 0 else "down",
                 round(m1, 2), f"{m1:+.1f}% in {round((now - ago[0]) / 60)}m", "Hyperliquid perp")

    # ---- Spot: volume vs 30-day, 24h range edges ----------------------------
    for sym, s in cb.items():
        if s["vol"] < T["min_spot_vol"]:
            continue
        if s["vol30_daily"]:
            ratio = s["vol"] / s["vol30_daily"]
            flag("volume", sym, tier(ratio, T["vol_surge_30d"]), "both", round(ratio, 2),
                 f"24h volume {ratio:.1f}x its 30-day average ({fmt_usd(s['vol'])})", "Coinbase")
    for sym in set(cb) | set(bn):
        s = cb.get(sym) if sym in cb and cb[sym]["vol"] >= T["min_spot_vol"] else bn.get(sym)
        if not s or s["vol"] < T["min_spot_vol"] or not s["high"] or not s["low"]:
            continue
        venue = "Coinbase" if s is cb.get(sym) else "Binance.US"
        rng = pct(s["high"], s["low"])
        if rng < T["min_range"]:
            continue
        if s["last"] >= s["high"] * (1 - T["range_edge"] / 100):
            flag("breakout", sym, 2 if s["last"] >= s["high"] else 1, "up", round(rng, 1),
                 f"at 24h high (range {rng:.1f}%)", venue)
        elif s["last"] <= s["low"] * (1 + T["range_edge"] / 100):
            flag("breakout", sym, 2 if s["last"] <= s["low"] else 1, "down", round(rng, 1),
                 f"at 24h low (range {rng:.1f}%)", venue)

    # ---- Events --------------------------------------------------------------
    for e in events:
        base, _ = hl_base(e["name"])
        age_h = (now - e["t"]) / 3600
        if e["kind"] == "new":
            flag("listing", base, 2, "both", None, f"new Hyperliquid perp ({age_h:.0f}h ago)", "Hyperliquid")
        else:
            flag("listing", base, 3, "both", None, f"delisted on Hyperliquid ({age_h:.0f}h ago)", "Hyperliquid")
        asset(base)

    macro_out = []
    for e in sorted(macro, key=lambda x: x["t"]):
        dt = e["t"] - now
        if dt > T["macro_ahead_h"] * 3600 or dt < -T["macro_after_h"] * 3600:
            continue
        imp = e["impact"]
        if e["country"] == "USD":
            sev = {"High": 3, "Medium": 2, "Low": 0}.get(imp, 0)
        else:
            sev = 1 if imp == "High" else 0
        if sev:
            macro_out.append({**e, "sev": sev})
            when = "released" if dt < 0 else "upcoming"
            flags.append({"group": "macro", "sym": e["country"], "sev": sev, "dir": "both",
                          "value": e["t"], "text": f"{e['title']} ({when})",
                          "venue": "ForexFactory", "t": e["t"],
                          "forecast": e["forecast"], "previous": e["previous"]})

    # ---- Assemble -------------------------------------------------------------
    by_group = {g: [] for g in GROUP_IDS}
    for f in flags:
        a = assets.get(f["sym"])
        f["vol"] = a["vol"] if a else None
        by_group[f["group"]].append(f)
        if a and f["group"] != "macro":
            a.setdefault("flags", []).append(f["group"])
            a["score"] = a.get("score", 0) + f["sev"]
    for g, lst in by_group.items():
        if g == "macro":
            lst.sort(key=lambda f: f["t"])
        else:
            lst.sort(key=lambda f: (-f["sev"], -abs(f["value"] or 0)))

    flagged = {k: v for k, v in assets.items() if v.get("flags")}
    for v in flagged.values():
        v["flags"] = sorted(set(v["flags"]), key=GROUP_IDS.index)

    return {
        "status": "ok",
        "updated": now,
        "sources": {k: {"ok": v["ok"], "age": round(now - v["t"]), "err": v["err"]}
                    for k, v in sources.items()},
        "warmup_minutes": round(warm_mins),
        "counts": {"perps": len(live), "spot": sum(1 for a in assets.values() if a["spot"]),
                   "assets": len(assets), "flags": len(flags)},
        "groups": [{"id": g, "name": nm, "family": fam, "what": what, "flags": by_group[g]}
                   for g, nm, fam, what in GROUPS],
        "assets": flagged,
        "macro": macro_out,
        "thresholds": T,
    }


# ---------------------------------------------------------------------------
# Loops
# ---------------------------------------------------------------------------
def main_loop():
    last = {"spot": 0, "macro": 0, "save": 0}
    while True:
        t0 = time.time()
        run_source("hyperliquid", fetch_hyperliquid)
        run_source("funding_venues", fetch_predicted_funding)
        run_source("oi_cap", fetch_oi_cap)
        if t0 - last["spot"] >= 60:
            run_source("coinbase", fetch_coinbase)
            run_source("binance_us", fetch_binance_us)
            last["spot"] = t0
        if t0 - last["macro"] >= 1800 or not (SRC.get("macro") or {}).get("ok"):
            if t0 - last["macro"] >= 120:      # don't hammer the calendar on errors
                run_source("macro", fetch_macro)
                last["macro"] = t0
        with LOCK:
            perps = DATA.get("hyperliquid")
        if perps and SRC["hyperliquid"]["ok"]:
            update_history(perps)
            update_listings(perps)
        try:
            res = scan()
            with LOCK:
                RESULT.clear()
                RESULT.update(res)
        except Exception:
            traceback.print_exc()
        if t0 - last["save"] >= 300:
            try:
                save_state()
            except Exception:
                traceback.print_exc()
            last["save"] = t0
        time.sleep(max(1, 30 - (time.time() - t0)))


def candle_loop():
    while True:
        t0 = time.time()
        with LOCK:
            perps = DATA.get("hyperliquid") or {}
        top = sorted((p for p in perps.values() if not p["delisted"]),
                     key=lambda p: -p["vol"])[: T["candle_top_n"]]
        ok = err = 0
        last_err = ""
        for p in top:
            try:
                c = fetch_candles(p["name"])
                with LOCK:
                    CANDLES[p["name"]] = c
                ok += 1
                if "candles" not in SRC:
                    mark_source("candles", True)   # show it as live during the first pass
            except Exception as e:
                err += 1
                last_err = f"{type(e).__name__}: {e}"
            time.sleep(1.2)                 # stay far under the public rate limit
        if top:
            mark_source("candles", err == 0 or ok > 0,
                        f"{err} of {len(top)} failed: {last_err}" if err else "")
        time.sleep(max(5, 300 - (time.time() - t0)) if top else 5)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/api/scan":
            with LOCK:
                body = json.dumps(RESULT).encode()
            self._send(200, body, "application/json")
        elif path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain")


def main():
    load_state()
    threading.Thread(target=main_loop, daemon=True).start()
    threading.Thread(target=candle_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Market Scanner running: http://127.0.0.1:{PORT}  (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            save_state()
        except Exception:
            pass


if __name__ == "__main__":
    main()
