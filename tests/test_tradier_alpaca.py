"""Offline tests for the Alpaca fallback inside tradier.py and the Tradier-shaped emulator (tradier_alpaca.py)."""
import datetime as dt
import importlib
import os
import sys
import unittest
import urllib.error
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

PKG = os.environ.get("TRADIER_PKG", "")          # e.g. "apex_chronos." in a package layout
tradier = importlib.import_module(PKG + "tradier")
emu = importlib.import_module(PKG + "tradier_alpaca")
alp = importlib.import_module(PKG + "alpaca_options")

ALP = {"ALPACA_API_KEY_ID": "PKTEST", "ALPACA_API_SECRET_KEY": "s"}
SNAP = {"latestQuote": {"bp": 1.0, "ap": 1.1, "bs": 5, "as": 6, "t": "2026-12-09T20:50:00Z"},
        "latestTrade": {"p": 1.05, "t": "2026-12-09T20:49:00Z"}, "greeks": {"delta": 0.3, "gamma": 0.01, "theta": -0.2, "vega": 0.1},
        "impliedVolatility": 0.18, "dailyBar": {"v": 42}}


def rows(*occs):
    return [alp.row_from_snapshot(o, SNAP) for o in occs]


class Configuration(unittest.TestCase):
    def test_configured_with_either_source(self):
        self.assertFalse(tradier.configured({}))
        self.assertTrue(tradier.configured(dict(ALP)))
        self.assertTrue(tradier.configured({"TRADIER_API_KEY": "t"}))

    def test_labels(self):
        self.assertIn("Alpaca", tradier.data_mode(dict(ALP)))
        self.assertTrue(tradier.is_delayed(dict(ALP)))
        self.assertEqual(tradier.data_mode({"TRADIER_API_KEY": "t"}), "Tradier production")
        self.assertFalse(tradier.is_delayed({"TRADIER_API_KEY": "t", **ALP}))

    def test_non_market_paths_still_refused(self):
        with self.assertRaises(tradier.TradierError):
            tradier._get("/accounts/x/orders", env=dict(ALP))


class Routing(unittest.TestCase):
    def test_no_tradier_key_goes_to_alpaca(self):
        with mock.patch.object(emu, "markets_get", return_value={"ok": 1}) as mg:
            self.assertEqual(tradier._get("/markets/quotes", {"symbols": "SPY", "x": None}, env=dict(ALP)), {"ok": 1})
        mg.assert_called_once_with("/markets/quotes", {"symbols": "SPY"})

    def test_tradier_refusal_falls_back(self):
        def op(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 401, "no", {}, None)
        with mock.patch.dict(os.environ, ALP), mock.patch.object(emu, "markets_get", return_value={"alp": 1}):
            out = tradier._get("/markets/quotes", {"symbols": "SPY"}, env={"TRADIER_API_KEY": "t", **ALP}, opener=op,
                               sleep=lambda s: None)
        self.assertEqual(out, {"alp": 1})

    def test_both_fail_names_both(self):
        def op(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 401, "no", {}, None)
        with mock.patch.object(emu, "markets_get", side_effect=alp.AlpacaError("Alpaca HTTP 403")):
            with self.assertRaises(tradier.TradierError) as cm:
                tradier._get("/markets/quotes", {"symbols": "SPY"}, env={"TRADIER_API_KEY": "t", **ALP}, opener=op,
                             sleep=lambda s: None)
        self.assertIn("HTTP 401", str(cm.exception))
        self.assertIn("Alpaca HTTP 403", str(cm.exception))

    def test_tradier_ok_is_used(self):
        import io

        class R(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False
        with mock.patch.object(emu, "markets_get") as mg:
            out = tradier._get("/markets/quotes", {"symbols": "SPY"}, env={"TRADIER_API_KEY": "t", **ALP},
                               opener=lambda req, timeout=None: R(b'{"quotes": {"quote": {"symbol": "SPY"}}}'), sleep=lambda s: None)
        self.assertEqual(out["quotes"]["quote"]["symbol"], "SPY")
        mg.assert_not_called()


class EmulatedShapes(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {**ALP, "TRADIER_API_KEY": "", "TRADIER_TOKEN": ""})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_quotes_stock_and_option(self):
        stock = {"SPY": {"latestTrade": {"p": 724.1, "t": "2026-12-09T20:59:59Z"}, "latestQuote": {"bp": 724.0, "ap": 724.2, "t": "2026-12-09T20:59:59Z"},
                         "dailyBar": {"o": 720, "h": 726, "l": 719, "v": 1000}, "prevDailyBar": {"c": 721.0}}}
        with mock.patch.object(alp, "stock_snapshots", return_value=stock), \
                mock.patch.object(alp, "snapshots", return_value={"SPY261218C00740000": rows("SPY261218C00740000")[0]}):
            qs = tradier.quotes(["SPY", "SPY261218C00740000"])
        self.assertEqual(qs["SPY"]["last"], 724.1)
        self.assertEqual(qs["SPY"]["prevclose"], 721.0)
        self.assertIsNone(qs["SPY"]["close"])
        self.assertIsNotNone(tradier.quote_age_s(qs["SPY"]))
        o = qs["SPY261218C00740000"]
        self.assertEqual((o["bid"], o["ask"], o["option_type"], o["strike"]), (1.0, 1.1, "call", 740.0))
        self.assertEqual(tradier.mid(o), 1.05)
        self.assertTrue(o["source"].startswith("alpaca"))

    def test_expirations_and_chain(self):
        with mock.patch.object(alp, "stock_last", return_value=724.0), \
                mock.patch.object(alp, "chain", return_value=rows("SPY261218C00720000", "SPY261231C00725000", "SPYW261218C00720000")):
            ex = tradier.expirations("SPY")
        self.assertEqual(ex, ["2026-12-18", "2026-12-31"])
        with mock.patch.object(alp, "chain", return_value=rows("SPY261218C00720000", "SPY261218P00700000")) as ch:
            opts = tradier.chain("SPY", "2026-12-18", greeks=True)
        self.assertEqual(ch.call_args.kwargs["exp_gte"], dt.date(2026, 12, 18))
        self.assertEqual({o["option_type"] for o in opts}, {"call", "put"})
        self.assertEqual(opts[0]["greeks"]["delta"], 0.3)
        self.assertEqual(opts[0]["greeks"]["mid_iv"], 0.18)
        self.assertIsNone(opts[0]["open_interest"])

    def test_history_and_timesales(self):
        bars = [dict(t="2026-12-08T05:00:00Z", open=1, high=2, low=0.5, close=1.5, volume=10, vwap=1.2)]
        with mock.patch.object(alp, "stock_bars", return_value=bars) as sb:
            h = tradier.history("SPY", "2026-12-01", "2026-12-08")
        self.assertEqual(h, [{"date": "2026-12-08", "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 10}])
        self.assertEqual(sb.call_args.args[1], "1Day")
        mins = [dict(t="2026-12-08T14:29:00Z", open=1, high=1, low=1, close=1, volume=1, vwap=1),     # 09:29 ET, filtered
                dict(t="2026-12-08T14:30:00Z", open=2, high=2, low=2, close=2, volume=2, vwap=2)]     # 09:30 ET
        with mock.patch.object(alp, "stock_bars", return_value=mins) as sb:
            ts = tradier.timesales("SPY", "2026-12-08 09:30", "2026-12-08 16:00")
        self.assertEqual(len(ts), 1)
        self.assertEqual(ts[0]["time"], "2026-12-08T09:30:00")
        self.assertEqual(sb.call_args.args[2], dt.datetime(2026, 12, 8, 14, 30, tzinfo=dt.timezone.utc))

    def test_unsupported_interval_is_a_tradier_error(self):
        with self.assertRaises(tradier.TradierError):
            tradier.history("SPY", "2026-12-01", interval="hourly")

    def test_empty_quotes_report_unmatched(self):
        with mock.patch.object(alp, "stock_snapshots", return_value={}):
            self.assertEqual(tradier.quotes(["ZZZZ"]), {})


if __name__ == "__main__":
    unittest.main()
