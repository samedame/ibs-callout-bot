"""Offline tests for alpaca_options (no network, no real keys)."""
import datetime as dt
import io
import json
import os
import sys
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import alpaca_options as ao
except ImportError:  # module lives in a package in some repos
    from importlib import import_module
    ao = import_module(os.environ.get("ALPACA_MODULE", "alpaca_options"))

SNAP = {"latestQuote": {"ap": 1.05, "as": 10, "bp": 1.02, "bs": 12, "t": "2026-12-09T20:50:00Z"},
        "latestTrade": {"p": 1.03, "s": 1, "t": "2026-12-09T20:49:00Z"},
        "greeks": {"delta": 0.15, "gamma": 0.02, "theta": -0.3, "vega": 0.1, "rho": 0.01},
        "impliedVolatility": 0.19, "dailyBar": {"v": 1234}}


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _opener(pages, seen):
    def op(req, timeout=None):
        seen.append(req)
        if isinstance(pages, Exception):
            raise pages
        return _Resp(json.dumps(pages.pop(0)).encode())
    return op


_ENV = ("ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY", "ALPACA_OPTIONS_FEED", "APCA_API_KEY_ID", "APCA_API_SECRET_KEY")
_SAVED = {}


def setup_function(_f=None):
    for k in _ENV:
        _SAVED[k] = os.environ.pop(k, None)


def teardown_function(_f=None):
    for k in _ENV:
        os.environ.pop(k, None)
        if _SAVED.get(k) is not None:
            os.environ[k] = _SAVED[k]


def _keys():
    os.environ["ALPACA_API_KEY_ID"] = "PKTEST"
    os.environ["ALPACA_API_SECRET_KEY"] = "secret"


def test_chain_paginates_and_parses():
    _keys()
    seen = []
    pages = [{"snapshots": {"SPY261218C00700000": SNAP}, "next_page_token": "abc"},
             {"snapshots": {"SPY261218P00650000": SNAP, "BAD": SNAP}, "next_page_token": None}]
    rows = ao.chain("SPY", exp_gte=dt.date(2026, 12, 9), opener=_opener(pages, seen))
    assert len(rows) == 2 and len(seen) == 2
    assert "page_token=abc" in seen[1].full_url and "feed=indicative" in seen[0].full_url
    assert "expiration_date_gte=2026-12-09" in seen[0].full_url
    assert seen[0].get_header("Apca-api-key-id") == "PKTEST"
    c = [r for r in rows if r["cp"] == "C"][0]
    assert c["K"] == 700.0 and c["exp"] == dt.date(2026, 12, 18) and c["bid"] == 1.02 and c["ask"] == 1.05
    assert c["delta"] == 0.15 and c["iv"] == 0.19 and c["volume"] == 1234 and c["source"] == "alpaca-indicative"


def test_missing_fields_are_safe():
    r = ao.row_from_snapshot("SPY261218C00700000", {})
    assert r["bid"] == 0.0 and r["ask"] == 0.0 and r["delta"] is None and r["iv"] is None


def test_no_keys_raises():
    os.environ.pop("ALPACA_API_KEY_ID", None)
    os.environ.pop("ALPACA_API_SECRET_KEY", None)
    try:
        ao.chain("SPY", opener=_opener([], []))
        assert False
    except ao.AlpacaError as e:
        assert "not set" in str(e)
    assert ao.check().startswith("Alpaca: no keys")


def test_auth_error_is_clear_and_secret_not_leaked():
    _keys()
    err = urllib.error.HTTPError("u", 403, "Forbidden", {}, None)
    try:
        ao.snapshots(["SPY261218C00700000"], opener=_opener(err, []))
        assert False
    except ao.AlpacaError as e:
        assert "403" in str(e) and "secret" not in str(e).lower().replace("alpaca_api_secret_key", "")


def test_snapshots_and_stock_last():
    _keys()
    out = ao.snapshots(["SPY261218C00700000"], opener=_opener([{"snapshots": {"SPY261218C00700000": SNAP}}], []))
    assert out["SPY261218C00700000"]["ask"] == 1.05
    assert ao.stock_last("SPY", opener=_opener([{"latestTrade": {"p": 724.5}}], [])) == 724.5


def test_daily_bar_close_falls_back_to_indicative():
    _keys()
    seen = []
    calls = {"n": 0}

    def op(req, timeout=None):
        seen.append(req)
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.HTTPError("u", 403, "Forbidden", {}, None)
        return _Resp(json.dumps({"bars": {"SPY261127C00741000": [{"t": "2026-11-23T05:00:00Z", "c": 0.12}]}}).encode())
    assert ao.daily_bar_close("SPY261127C00741000", dt.date(2026, 11, 23), opener=op) == 0.12
    assert "feed=indicative" in seen[1].full_url and "timeframe=1Day" in seen[1].full_url


def test_daily_bar_close_none_when_missing():
    _keys()
    assert ao.daily_bar_close("SPY261127C00741000", "2026-11-23",
                              opener=_opener([{"bars": {}}, {"bars": {}}], [])) is None


def test_trade_time_and_et_conversion():
    r = ao.row_from_snapshot("SPY261218C00700000", SNAP)
    assert r["trade_time"] == "2026-12-09T20:49:00Z"
    assert ao.utc_to_et_naive("2026-12-09T20:59:59.123456789Z") == "2026-12-09T15:59:59"
    assert ao.utc_to_et_naive(None) is None and ao.utc_to_et_naive("junk") is None


def test_stock_daily_bars():
    _keys()
    seen = []
    pages = [{"bars": [{"t": "2026-12-08T05:00:00Z", "o": 1, "h": 2, "l": 0.5, "c": 1.5, "v": 10}], "next_page_token": "p2"},
             {"bars": [{"t": "2026-12-09T05:00:00Z", "o": 1.5, "h": 2.5, "l": 1, "c": 2, "v": 11}], "next_page_token": None}]
    out = ao.stock_daily_bars("SPY", dt.date(2026, 12, 1), dt.date(2026, 12, 9), opener=_opener(pages, seen))
    assert [b["date"] for b in out] == [dt.date(2026, 12, 8), dt.date(2026, 12, 9)] and out[1]["close"] == 2.0
    assert "feed=sip" in seen[0].full_url and "adjustment=raw" in seen[0].full_url and "page_token=p2" in seen[1].full_url


def test_occ_roundtrip():
    s = ao.occ_symbol("SPY", dt.date(2026, 12, 18), "C", 700)
    assert s == "SPY261218C00700000" and ao.parse_occ(s)[3] == 700.0


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            setup_function(); f(); teardown_function()
    print("ok")
