"""Answers Tradier /markets/* requests from Alpaca's free market data, in Tradier's own JSON shape.

tradier._get() calls markets_get() when no Tradier key is set, or when Tradier refuses a request, and Alpaca keys are
present (ALPACA_API_KEY_ID / ALPACA_API_SECRET_KEY). Every caller of tradier.quotes / expirations / chain / history /
timesales / daily_bars, and code that calls tradier._get directly, therefore keeps working unchanged.

Read-only: only data.alpaca.markets GET endpoints are used (through alpaca_options).

Differences from real Tradier data, all on Alpaca's free plan:
  * option bid/ask are Alpaca's *indicative* feed (derived from OPRA, not exchange quotes); open_interest is None.
  * stock quotes are IEX-only (real time, but one venue); `close` is None, as Tradier's is intraday.
  * history and timesales are consolidated (SIP) bars, available once they are more than 15 minutes old.
  * every emulated quote and option carries "source": "alpaca-<feed>" so logs can tell the sources apart.
"""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

try:                                  # package layout (apex_chronos/, deliver/) or flat scripts
    from . import alpaca_options as alp
except ImportError:                   # pragma: no cover - flat layout
    import alpaca_options as alp

NY = ZoneInfo("America/New_York")
SUPPORTED = ("/markets/quotes", "/markets/options/expirations", "/markets/options/chains", "/markets/history", "/markets/timesales")


class EmulationError(Exception):
    pass


def available(env=None):
    import os
    e = os.environ if env is None else env
    return bool((e.get("ALPACA_API_KEY_ID") or e.get("APCA_API_KEY_ID") or "").strip()
                and (e.get("ALPACA_API_SECRET_KEY") or e.get("APCA_API_SECRET_KEY") or "").strip())


def _ms(ts):
    """RFC 3339 UTC -> epoch milliseconds (Tradier's *_date fields), or None."""
    if not ts:
        return None
    try:
        import re
        s = re.sub(r"(\.\d{6})\d+", r"\1", str(ts).replace("Z", "+00:00"))
        return int(dt.datetime.fromisoformat(s).timestamp() * 1000)
    except (TypeError, ValueError):
        return None


def _stock_quote(sym, snap):
    lt, lq = snap.get("latestTrade") or {}, snap.get("latestQuote") or {}
    db, pdb = snap.get("dailyBar") or {}, snap.get("prevDailyBar") or {}
    return {"symbol": sym, "type": "etf" if sym in ("SPY", "QQQ", "IWM", "DIA", "GLD", "TLT") else "stock",
            "last": lt.get("p"), "bid": lq.get("bp"), "ask": lq.get("ap"), "bidsize": lq.get("bs"), "asksize": lq.get("as"),
            "volume": db.get("v"), "open": db.get("o"), "high": db.get("h"), "low": db.get("l"), "close": None,
            "prevclose": pdb.get("c"), "trade_date": _ms(lt.get("t")), "bid_date": _ms(lq.get("t")), "ask_date": _ms(lq.get("t")),
            "source": "alpaca-iex"}


def _option(r, greeks=True):
    o = {"symbol": r["occ"], "root_symbol": r["root"], "underlying": r["root"], "type": "option", "strike": r["K"],
         "option_type": "call" if r["cp"] == "C" else "put", "expiration_date": r["exp"].isoformat(),
         "bid": r["bid"], "ask": r["ask"], "bidsize": r["bid_size"], "asksize": r["ask_size"], "last": r["last"],
         "volume": r["volume"], "open_interest": None, "bid_date": _ms(r["quote_time"]), "ask_date": _ms(r["quote_time"]),
         "trade_date": _ms(r.get("trade_time")), "source": r["source"],
         "description": f"{r['root']} {r['exp']:%b %d %Y} ${r['K']:g} {'Call' if r['cp'] == 'C' else 'Put'}"}
    if greeks:
        o["greeks"] = {"delta": r["delta"], "gamma": r["gamma"], "theta": r["theta"], "vega": r["vega"], "rho": None,
                       "mid_iv": r["iv"], "bid_iv": None, "ask_iv": None, "smv_vol": r["iv"]}
    return o


def _quotes(params):
    syms = [s.strip().upper() for s in str(params.get("symbols") or "").split(",") if s.strip()]
    greeks = str(params.get("greeks", "false")).lower() == "true"
    opts = [s for s in syms if alp.parse_occ(s)]
    stocks = [s for s in syms if s not in opts]
    out = []
    if stocks:
        for sym, snap in alp.stock_snapshots(stocks).items():
            out.append(_stock_quote(sym, snap))
    if opts:
        for sym, r in alp.snapshots(opts).items():
            out.append(_option(r, greeks))
    return {"quotes": {"quote": out}} if out else {"quotes": {"unmatched_symbols": {"symbol": syms}}}


def _today():
    return dt.datetime.now(NY).date()


def _expirations(params):
    sym = str(params.get("symbol") or "").upper()
    spot = alp.stock_last(sym)
    rows = alp.chain(sym, type="call", exp_gte=_today(), strike_gte=round(spot * 0.97, 2), strike_lte=round(spot * 1.03, 2))
    all_roots = str(params.get("includeAllRoots", "false")).lower() == "true"
    dates = sorted({r["exp"] for r in rows if all_roots or r["root"] == sym})
    return {"expirations": {"date": [d.isoformat() for d in dates]}}


def _chains(params):
    sym = str(params.get("symbol") or "").upper()
    exp = dt.date.fromisoformat(str(params.get("expiration")))
    greeks = str(params.get("greeks", "false")).lower() == "true"
    rows = alp.chain(sym, exp_gte=exp, exp_lte=exp)
    return {"options": {"option": [_option(r, greeks) for r in rows if r["exp"] == exp]}}


def _history(params):
    interval = str(params.get("interval") or "daily").lower()
    tf = {"daily": "1Day", "weekly": "1Week", "monthly": "1Month"}.get(interval)
    if tf is None:
        raise EmulationError(f"history interval {interval!r} not supported")
    start = dt.date.fromisoformat(str(params.get("start"))[:10])
    end = params.get("end")
    e_utc = None if not end else dt.datetime.combine(dt.date.fromisoformat(str(end)[:10]) + dt.timedelta(days=1), dt.time(0), dt.timezone.utc)
    bars = alp.stock_bars(str(params.get("symbol")).upper(), tf, dt.datetime.combine(start, dt.time(0), dt.timezone.utc), e_utc)
    return {"history": {"day": [{"date": b["t"][:10], "open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"],
                                 "volume": int(b["volume"])} for b in bars]} if bars else None}


def _ny(s):
    """'YYYY-MM-DD HH:MM' (New York) -> aware datetime."""
    s = str(s).strip()
    fmt = "%Y-%m-%d %H:%M" if len(s) > 10 else "%Y-%m-%d"
    return dt.datetime.strptime(s, fmt).replace(tzinfo=NY)


def _timesales(params):
    interval = str(params.get("interval") or "1min").lower()
    tf = {"1min": "1Min", "5min": "5Min", "15min": "15Min"}.get(interval)
    if tf is None:
        raise EmulationError(f"timesales interval {interval!r} not supported")
    start = _ny(params.get("start"))
    end = _ny(params["end"]) if params.get("end") else None
    bars = alp.stock_bars(str(params.get("symbol")).upper(), tf, start.astimezone(dt.timezone.utc),
                          None if end is None else end.astimezone(dt.timezone.utc))
    out = []
    open_only = str(params.get("session_filter") or "all").lower() == "open"
    for b in bars:
        t = dt.datetime.fromisoformat(b["t"].replace("Z", "+00:00")).astimezone(NY)
        if open_only and not (dt.time(9, 30) <= t.time() < dt.time(16, 0)):
            continue
        out.append({"time": t.replace(tzinfo=None).isoformat(timespec="seconds"), "timestamp": int(t.timestamp()),
                    "open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"], "volume": int(b["volume"]),
                    "vwap": b["vwap"], "price": b["close"]})
    return {"series": {"data": out} if out else None}


def markets_get(path, params=None):
    """Tradier-shaped JSON for one /markets/* path from Alpaca. Raises EmulationError (or alp.AlpacaError)."""
    params = params or {}
    handler = {"/markets/quotes": _quotes, "/markets/options/expirations": _expirations, "/markets/options/chains": _chains,
               "/markets/history": _history, "/markets/timesales": _timesales}.get(path)
    if handler is None:
        raise EmulationError(f"{path} is not available from Alpaca")
    return handler(params)
