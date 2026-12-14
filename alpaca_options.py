"""Alpaca free market-data client for option chains and quotes (stdlib only, no extra dependencies).

Keys come from the environment (GitHub Actions secrets):
    ALPACA_API_KEY_ID, ALPACA_API_SECRET_KEY   (paper-account keys work; they cannot move money)
Optional:
    ALPACA_OPTIONS_FEED   "indicative" (default, free) or "opra" (needs the paid Algo Trader Plus plan)
    ALPACA_STOCK_FEED     "iex" (default, free) or "sip" (paid)

What the free plan gives (Alpaca docs, Dec 2026):
  * Option snapshots on the "indicative" feed: bid/ask derived from OPRA but not actual exchange quotes, plus greeks
    and implied volatility. Treat bid/ask as estimates; every row is tagged source="alpaca-indicative".
  * Stock snapshots on the IEX feed (real time, IEX venue only).

Endpoints:
  GET https://data.alpaca.markets/v1beta1/options/snapshots/{underlying}   (chain, paginated, limit<=1000)
  GET https://data.alpaca.markets/v1beta1/options/snapshots?symbols=...    (specific contracts)
  GET https://data.alpaca.markets/v2/stocks/{symbol}/snapshot              (underlying last price)
Response: {"snapshots": {OCC: {"latestQuote": {ap, as, bp, bs, t, ...}, "latestTrade": {p, s, t, ...},
           "greeks": {delta, gamma, theta, vega, rho}, "impliedVolatility": x, "dailyBar": {..., v}}}, "next_page_token": ...}

Secrets are only sent as request headers to data.alpaca.markets; they are never printed or logged.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://data.alpaca.markets"
_OCC = re.compile(r"^([A-Z]{1,6})(\d{6})([CP])(\d{8})$")


class AlpacaError(RuntimeError):
    pass


def keys():
    """(key_id, secret) from the environment, or (None, None)."""
    k = (os.environ.get("ALPACA_API_KEY_ID") or os.environ.get("APCA_API_KEY_ID") or "").strip()
    s = (os.environ.get("ALPACA_API_SECRET_KEY") or os.environ.get("APCA_API_SECRET_KEY") or "").strip()
    return (k or None, s or None)


def have_keys() -> bool:
    k, s = keys()
    return bool(k and s)


def options_feed() -> str:
    f = (os.environ.get("ALPACA_OPTIONS_FEED") or "indicative").strip().lower()
    return f if f in ("indicative", "opra") else "indicative"


def source_tag() -> str:
    return "alpaca-" + options_feed()


def _get(path, params=None, tries=3, timeout=30, opener=None):
    k, s = keys()
    if not (k and s):
        raise AlpacaError("ALPACA_API_KEY_ID / ALPACA_API_SECRET_KEY are not set")
    q = urllib.parse.urlencode({a: b for a, b in (params or {}).items() if b is not None and b != ""})
    url = BASE + path + ("?" + q if q else "")
    req = urllib.request.Request(url, headers={"APCA-API-KEY-ID": k, "APCA-API-SECRET-KEY": s, "Accept": "application/json",
                                               "User-Agent": "samedame-bots/1.0"})
    last = None
    for i in range(tries):
        try:
            with (opener or urllib.request.urlopen)(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            code = e.code
            if code in (401, 403):
                raise AlpacaError(f"Alpaca HTTP {code} on {path}: key rejected or the plan does not cover this data "
                                  f"(feed={options_feed()})") from None
            last = f"HTTP {code}"
            if code == 429:
                time.sleep(2 + 2 * i)
                continue
            if code < 500:
                raise AlpacaError(f"Alpaca HTTP {code} on {path}") from None
        except Exception as e:  # noqa: BLE001 - network errors
            last = type(e).__name__
        time.sleep(1 + i)
    raise AlpacaError(f"Alpaca request failed on {path}: {last}")


def utc_to_et_naive(ts):
    """'2026-12-09T20:59:59.123Z' -> '2026-12-09T15:59:59' (US/Eastern, no offset), or None."""
    if not ts:
        return None
    try:
        from zoneinfo import ZoneInfo
        s = re.sub(r"(\.\d{6})\d+", r"\1", str(ts).replace("Z", "+00:00"))   # nanoseconds -> microseconds (Python < 3.11)
        t = dt.datetime.fromisoformat(s)
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt.timezone.utc)
        return t.astimezone(ZoneInfo("America/New_York")).replace(tzinfo=None).isoformat(timespec="seconds")
    except (TypeError, ValueError):
        return None


def parse_occ(sym):
    """'SPY261218C00700000' -> (root, date, 'C', 700.0) or None."""
    m = _OCC.match(sym or "")
    if not m:
        return None
    e = m.group(2)
    return m.group(1), dt.date(2000 + int(e[:2]), int(e[2:4]), int(e[4:6])), m.group(3), int(m.group(4)) / 1000.0


def occ_symbol(root, exp, cp, K):
    return f"{root}{exp.strftime('%y%m%d')}{cp.upper()[0]}{int(round(float(K) * 1000)):08d}"


def _f(x, d=0.0):
    try:
        return d if x is None else float(x)
    except (TypeError, ValueError):
        return d


def row_from_snapshot(sym, snap):
    """One normalised row. Missing numbers become 0.0 (bid/ask) or None (greeks/iv)."""
    p = parse_occ(sym)
    if p is None:
        return None
    root, exp, cp, K = p
    q = snap.get("latestQuote") or {}
    t = snap.get("latestTrade") or {}
    g = snap.get("greeks") or {}
    bar = snap.get("dailyBar") or {}
    return dict(occ=sym, root=root, exp=exp, cp=cp, K=K,
                bid=_f(q.get("bp")), ask=_f(q.get("ap")), bid_size=_f(q.get("bs")), ask_size=_f(q.get("as")),
                quote_time=q.get("t"), trade_time=t.get("t"), last=(None if t.get("p") is None else _f(t.get("p"))),
                iv=(None if snap.get("impliedVolatility") is None else _f(snap.get("impliedVolatility"))),
                delta=(None if g.get("delta") is None else _f(g.get("delta"))), gamma=g.get("gamma"), theta=g.get("theta"),
                vega=g.get("vega"), volume=_f(bar.get("v")), oi=None, source=source_tag())


def chain(underlying, type=None, exp_gte=None, exp_lte=None, strike_gte=None, strike_lte=None, max_pages=20, opener=None):
    """All option snapshots for an underlying, filtered server-side. Returns a list of rows (see row_from_snapshot)."""
    params = dict(feed=options_feed(), limit=1000, type=type,
                  expiration_date_gte=(exp_gte.isoformat() if isinstance(exp_gte, dt.date) else exp_gte),
                  expiration_date_lte=(exp_lte.isoformat() if isinstance(exp_lte, dt.date) else exp_lte),
                  strike_price_gte=strike_gte, strike_price_lte=strike_lte)
    rows, token = [], None
    for _ in range(max_pages):
        if token:
            params["page_token"] = token
        js = _get(f"/v1beta1/options/snapshots/{urllib.parse.quote(underlying)}", params, opener=opener)
        for sym, snap in (js.get("snapshots") or {}).items():
            r = row_from_snapshot(sym, snap or {})
            if r is not None:
                rows.append(r)
        token = js.get("next_page_token")
        if not token:
            break
    if not rows:
        raise AlpacaError(f"Alpaca returned no option snapshots for {underlying}")
    rows.sort(key=lambda r: (r["exp"], r["cp"], r["K"]))
    return rows


def snapshots(symbols, opener=None):
    """{occ: row} for specific contracts (batches of 100). Contracts Alpaca does not return are absent."""
    out = {}
    symbols = [s for s in dict.fromkeys(symbols) if s]
    for i in range(0, len(symbols), 100):
        js = _get("/v1beta1/options/snapshots", dict(symbols=",".join(symbols[i:i + 100]), feed=options_feed(), limit=1000),
                  opener=opener)
        for sym, snap in (js.get("snapshots") or {}).items():
            r = row_from_snapshot(sym, snap or {})
            if r is not None:
                out[sym] = r
    return out


def stock_snapshot(symbol, opener=None):
    """Raw stock snapshot: {latestTrade: {p, t}, latestQuote: {bp, ap, t}, dailyBar: {o, h, l, c, v, t}, ...} (IEX on the free plan)."""
    feed = (os.environ.get("ALPACA_STOCK_FEED") or "iex").strip().lower()
    return _get(f"/v2/stocks/{urllib.parse.quote(symbol)}/snapshot", dict(feed=feed), opener=opener)


def stock_last(symbol, opener=None):
    """Last trade price of a stock/ETF from Alpaca's stock snapshot (IEX feed on the free plan)."""
    js = stock_snapshot(symbol, opener=opener)
    for path in (("latestTrade", "p"), ("minuteBar", "c"), ("dailyBar", "c"), ("prevDailyBar", "c")):
        v = (js.get(path[0]) or {}).get(path[1])
        if v:
            return float(v)
    raise AlpacaError(f"Alpaca stock snapshot for {symbol} had no price")


def stock_snapshots(symbols, opener=None):
    """{SYMBOL: raw snapshot} for several stocks/ETFs in one call (IEX on the free plan)."""
    feed = (os.environ.get("ALPACA_STOCK_FEED") or "iex").strip().lower()
    syms = [x.strip().upper() for x in symbols if x and x.strip()]
    out = {}
    for i in range(0, len(syms), 100):
        js = _get("/v2/stocks/snapshots", dict(symbols=",".join(syms[i:i + 100]), feed=feed), opener=opener)
        for k, v in (js or {}).items():
            if isinstance(v, dict):
                out[k.upper()] = v
    return out


def stock_bars(symbol, timeframe, start_utc, end_utc=None, opener=None):
    """Consolidated (SIP) bars, unadjusted: [{t (UTC string), open, high, low, close, volume, vwap}]. timeframe: '1Min',
    '5Min', '15Min', '1Hour', '1Day', '1Week', '1Month'. The free plan serves SIP data only when it is more than
    15 minutes old, so the end is capped at now - 16 minutes."""
    cap = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=16)
    end_utc = min(end_utc or cap, cap)
    out, token = [], None
    for _ in range(50):
        params = dict(timeframe=timeframe, start=start_utc.strftime("%Y-%m-%dT%H:%M:%SZ"), end=end_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                      feed="sip", adjustment="raw", limit=10000, page_token=token)
        js = _get(f"/v2/stocks/{urllib.parse.quote(symbol)}/bars", params, opener=opener)
        for b in js.get("bars") or []:
            out.append(dict(t=str(b["t"]), open=_f(b.get("o")), high=_f(b.get("h")), low=_f(b.get("l")), close=_f(b.get("c")),
                            volume=_f(b.get("v")), vwap=_f(b.get("vw"))))
        token = js.get("next_page_token")
        if not token:
            break
    return out


def stock_daily_bars(symbol, start, end, opener=None):
    """Consolidated (SIP) daily bars [{date, open, high, low, close, volume}] for start..end inclusive, unadjusted."""
    s = start if isinstance(start, dt.date) else dt.date.fromisoformat(str(start)[:10])
    s_utc = dt.datetime.combine(s, dt.time(0), dt.timezone.utc)
    e_utc = None
    if end is not None:
        e = end if isinstance(end, dt.date) else dt.date.fromisoformat(str(end)[:10])
        e_utc = dt.datetime.combine(e + dt.timedelta(days=1), dt.time(0), dt.timezone.utc)
    return [dict(date=dt.date.fromisoformat(b["t"][:10]), open=b["open"], high=b["high"], low=b["low"], close=b["close"],
                 volume=b["volume"]) for b in stock_bars(symbol, "1Day", s_utc, e_utc, opener=opener)]


def daily_bar_close(occ, day, opener=None):
    """Closing trade price of one contract on a past session from Alpaca's historical option bars, or None.
    Tries the default (OPRA, allowed on the free plan once older than 15 minutes) and then the indicative feed.
    Used to settle positions whose exit was missed; a trade close is not a bid, so callers should label it."""
    d = day.isoformat() if isinstance(day, dt.date) else str(day)
    for feed in (None, "indicative"):
        try:
            js = _get("/v1beta1/options/bars", dict(symbols=occ, timeframe="1Day", start=d, end=d, feed=feed, limit=10),
                      opener=opener)
        except AlpacaError:
            continue
        bars = (js.get("bars") or {}).get(occ) or []
        for b in bars:
            if str(b.get("t", ""))[:10] == d and b.get("c") is not None:
                return float(b["c"])
    return None


def check(underlying="SPY", opener=None):
    """One-line health check for ping/status modes. Never raises."""
    if not have_keys():
        return "Alpaca: no keys set (ALPACA_API_KEY_ID / ALPACA_API_SECRET_KEY)"
    try:
        today = dt.date.today()
        rows = chain(underlying, type="call", exp_gte=today, exp_lte=today + dt.timedelta(days=10), opener=opener)
        quoted = sum(1 for r in rows if r["ask"] > 0)
        return f"Alpaca OK: {len(rows)} {underlying} calls in the next 10 days, {quoted} with an ask (feed {options_feed()})"
    except Exception as e:  # noqa: BLE001
        return f"Alpaca FAILED: {e}"
