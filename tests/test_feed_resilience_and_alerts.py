"""
Regression & Resilience Tests for Multi-Source Candle Feeds, Angel One TOTP Fallback,
Fyers 401 Cooldown, Yahoo 429 Exponential Backoff, and Telegram Alert Delivery.
All network/broker calls are deterministically mocked; DBs use isolated temp files.
"""

from datetime import datetime
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

os.environ["IRON_BOT_TEST_MODE"] = "1"
_TMP_DIR = tempfile.mkdtemp(prefix="iron_bot_resilience_tests_")
os.environ.setdefault("IRON_BOT_DB_PATH", os.path.join(_TMP_DIR, "trades_resilience.db"))

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import angel_connector
import config
import database
import dhan_connector
import fyers_connector
import macro_radar
import market_recorder
import native_scanner
import option_chain_shield
import paper_engine
import risk_manager
import squeeze_scanner
import telegram_notifier
import webhook_server


def _has_unbalanced_markdown_underscores(text: str) -> bool:
    """Checks whether text outside `backticks` has an odd number of '_' characters."""
    outside_parts = text.split("`")[::2]
    outside = "".join(outside_parts)
    return (outside.count("_") % 2) != 0


class TestFeedResilienceAndAlerts(unittest.TestCase):
    def setUp(self):
        self.db_path = os.path.join(_TMP_DIR, f"trades_{self._testMethodName}.db")
        self.mdb_path = os.path.join(_TMP_DIR, f"market_{self._testMethodName}.db")
        os.environ["IRON_BOT_DB_PATH"] = self.db_path
        os.environ["IRON_BOT_MARKET_DB_PATH"] = self.mdb_path
        database.init_db()
        market_recorder.close_pooled_connections()
        market_recorder._initialized_paths.clear()
        fyers_connector.reset_chain_stall_tracker()
        angel_connector.reset_session()
        with macro_radar._cache_lock:
            macro_radar._candles_cache.clear()
            macro_radar._candles_cache_time.clear()
            macro_radar._yahoo_429_until.clear()
            macro_radar._quote_cache.clear()

    def tearDown(self):
        market_recorder.close_pooled_connections()
        angel_connector.reset_session()
        fyers_connector.reset_chain_stall_tracker()

    def test_angel_fetch_historical_candles_parses_filters_and_sorts(self):
        class FakeSmart:
            def getCandleData(self, params):
                return {
                    "status": True,
                    "message": "SUCCESS",
                    "data": [
                        ["2026-12-11T09:30:00+05:30", 25910.0, 25925.0, 25905.0, 25920.0, 0],
                        ["2026-12-11T09:15:00+05:30", 25900.0, 25915.0, 25895.0, 25910.0, 0],
                        ["2026-12-11T09:00:00+05:30", 25890.0, 25890.0, 25890.0, 25890.0, 0],  # pre-open excluded
                        ["2026-12-11T15:30:00+05:30", 25921.8, 25921.8, 25921.8, 25921.8, 0],  # post-close synthetic excluded
                        ["2026-12-11T09:45:00+05:30", -10.0, 25930.0, 25900.0, 25920.0, 0],     # invalid negative open
                        ["2026-12-11T10:00:00+05:30", 25920.0, 25900.0, 25930.0, 25910.0, 0],   # invalid high < low
                        ["bad-timestamp", 25900.0, 25910.0, 25890.0, 25905.0, 0],               # invalid ts
                    ],
                }

        fixed_now = datetime(2026, 12, 11, 15, 35, tzinfo=config.IST_TIMEZONE)
        with patch.object(angel_connector, "get_smart_connect", return_value=FakeSmart()):
            bars = angel_connector.fetch_historical_candles(resolution="15", days=1, now_ist=fixed_now)

        self.assertEqual(len(bars), 2)
        expected_ts0 = int(datetime(2026, 12, 11, 9, 15, tzinfo=config.IST_TIMEZONE).timestamp())
        expected_ts1 = int(datetime(2026, 12, 11, 9, 30, tzinfo=config.IST_TIMEZONE).timestamp())
        self.assertEqual([b["time"] for b in bars], [expected_ts0, expected_ts1])
        self.assertEqual(bars[0]["open"], 25900.0)
        self.assertEqual(bars[1]["close"], 25920.0)

        # Unsupported resolution & unconfigured client fail closed to []
        self.assertEqual(angel_connector.fetch_historical_candles(resolution="999", days=1, now_ist=fixed_now), [])
        with patch.object(angel_connector, "get_smart_connect", return_value=None):
            self.assertEqual(angel_connector.fetch_historical_candles(resolution="15", days=1, now_ist=fixed_now), [])

    def test_angel_fetch_candles_reauthenticates_once_on_expired_token(self):
        attempts = {"login": 0, "candle": 0}

        class StaleSmart:
            def getCandleData(self, params):
                attempts["candle"] += 1
                return {"status": False, "errorcode": "AG8001", "message": "Invalid Token"}

        class FreshSmart:
            def getCandleData(self, params):
                attempts["candle"] += 1
                return {
                    "status": True,
                    "data": [["2026-12-11T10:15:00+05:30", 25900.0, 25920.0, 25890.0, 25915.0, 0]],
                }

        def fake_connect(force_refresh=False):
            attempts["login"] += 1
            return FreshSmart() if force_refresh else StaleSmart()

        fixed_now = datetime(2026, 12, 11, 10, 35, tzinfo=config.IST_TIMEZONE)
        with patch.object(angel_connector, "get_smart_connect", side_effect=fake_connect):
            bars = angel_connector.fetch_historical_candles(resolution="15", days=1, now_ist=fixed_now)

        self.assertEqual(attempts["login"], 2)
        self.assertEqual(attempts["candle"], 2)
        self.assertEqual(len(bars), 1)
        self.assertEqual(bars[0]["close"], 25915.0)

    def test_8am_markdown_alerts_have_no_unclosed_underscores_and_plain_fallback_works(self):
        sent_messages = []

        with patch.object(fyers_connector, "get_connection_status", return_value={"connected": False, "status_text": "TOKEN_EXPIRED_NEEDS_LOGIN"}), \
             patch.object(telegram_notifier, "send_telegram_alert", side_effect=lambda m: sent_messages.append(m) or True):
            res_f = fyers_connector.run_8am_handshake()
        self.assertEqual(res_f["status"], "DISCONNECTED")

        with patch.object(dhan_connector, "get_connection_status", return_value={"connected": False}), \
             patch.object(telegram_notifier, "send_telegram_alert", side_effect=lambda m: sent_messages.append(m) or True):
            res_d = dhan_connector.run_8am_handshake()
        self.assertEqual(res_d["status"], "DISCONNECTED")

        with patch.object(dhan_connector, "get_connection_status", return_value={
            "connected": True, "client_id": "1100", "token_validity": "01/01/2020 09:00", "available_balance": 100.0
        }), patch.object(telegram_notifier, "send_telegram_alert", side_effect=lambda m: sent_messages.append(m) or True):
            res_exp = dhan_connector.run_8am_handshake()
        self.assertEqual(res_exp["status"], "EXPIRING_SOON")

        with patch.object(macro_radar, "get_macro_sentiment", return_value={
            "score": 15, "bias": "BULL", "advisory": "ok",
            "gift_nifty": {"price": 25900.0, "change": 0.2},
            "dow": {"price": 44000.0, "change": 0.1},
            "nasdaq": {"price": 19000.0, "change": 0.1},
            "crude": {"price": 75.0, "change": -0.2},
            "usdinr": {"price": 84.5, "change": 0.0},
            "vix": {"price": 14.5, "change": 0.0, "regime": "SWEET_SPOT (Stable 12.5 - 16.5)"},
            "nifty": {"price": 25900.0, "change": 0.1},
        }), patch.object(telegram_notifier, "send_telegram_alert", side_effect=lambda m: sent_messages.append(m) or True):
            macro_radar.send_morning_briefing()

        self.assertEqual(len(sent_messages), 4)
        for msg in sent_messages:
            self.assertFalse(_has_unbalanced_markdown_underscores(msg), f"Unbalanced Markdown '_' found in: {msg}")

        # Verify _dispatch_telegram_http falls back to plain text on HTTP 400 entity parse error
        seen_payloads = []

        class FakeOkResp:
            status = 200
            def read(self): return b'{"ok":true}'
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def fake_urlopen(req, context=None, timeout=10):
            payload = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(payload)
            if payload.get("parse_mode") == "Markdown":
                raise urllib.error.HTTPError(
                    req.full_url,
                    400,
                    "Bad Request",
                    {},
                    io.BytesIO(b'{"ok":false,"error_code":400,"description":"Bad Request: can\'t parse entities: Can\'t find end of the entity starting at byte offset 279"}'),
                )
            return FakeOkResp()

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            ok = telegram_notifier._dispatch_telegram_http("Test _broken_url", "tok", "123")
        self.assertTrue(ok)
        self.assertEqual(len(seen_payloads), 2)
        self.assertEqual(seen_payloads[0].get("parse_mode"), "Markdown")
        self.assertNotIn("parse_mode", seen_payloads[1])

    def test_fyers_401_token_cooldown_and_reset_on_update(self):
        tok = "expired_token_" + "a" * 30
        with patch.dict(os.environ, {"IRON_BOT_TEST_MODE": "0", "FYERS_APP_ID": "APP123-200", "FYERS_ACCESS_TOKEN": tok}):
            self.assertFalse(fyers_connector._is_token_in_cooldown(tok, now_mono=100.0))
            fyers_connector._mark_token_failed(tok, cooldown_sec=300.0, now_mono=100.0)
            self.assertTrue(fyers_connector._is_token_in_cooldown(tok, now_mono=250.0))
            self.assertFalse(fyers_connector._is_token_in_cooldown(tok, now_mono=450.0))
            self.assertFalse(fyers_connector._is_token_in_cooldown("fresh_token_" + "b" * 30, now_mono=150.0))

            # End-to-end: 401 marks token failed -> second fetch skips HTTP call completely
            fyers_connector.reset_chain_stall_tracker()
            http_calls = {"n": 0}

            def fake_401(*args, **kwargs):
                http_calls["n"] += 1
                return 401, {"s": "error", "code": -16, "message": "Token expired"}, ""

            with patch.object(fyers_connector, "_http_json", side_effect=fake_401), \
                 patch("time.monotonic", return_value=150.0):
                self.assertEqual(fyers_connector.fetch_historical_candles(days=5), [])
                self.assertEqual(http_calls["n"], 1)
                self.assertEqual(fyers_connector.fetch_historical_candles(days=5), [])
                self.assertIsNone(fyers_connector.fetch_option_chain())
                self.assertEqual(http_calls["n"], 1)

            fyers_connector.reset_chain_stall_tracker()
            self.assertFalse(fyers_connector._is_token_in_cooldown(tok, now_mono=150.0))

    def test_squeeze_and_native_scanner_failover_to_angel_and_yahoo_429_backoff(self):
        bars_15m = [
            {"time": 1700000100 + i * 900, "open": 25800.0 + i, "high": 25810.0 + i, "low": 25790.0 + i, "close": 25805.0 + i, "volume": 0}
            for i in range(40)
        ]
        sq = squeeze_scanner.SqueezeScanner()
        with patch.dict(os.environ, {"FYERS_APP_ID": "APP-100", "FYERS_ACCESS_TOKEN": "tok_" + "x" * 30}), \
             patch.object(fyers_connector, "fetch_historical_candles", return_value=[]), \
             patch.object(angel_connector, "is_configured", return_value=True), \
             patch.object(angel_connector, "fetch_intraday_candles_15m", return_value=bars_15m), \
             patch("urllib.request.urlopen") as mock_yahoo:
            got_15 = sq.fetch_intraday_candles_15m(now_ts=1700050000.0)
        self.assertEqual(len(got_15), 40)
        self.assertEqual(sq.data_source, "angel")
        mock_yahoo.assert_not_called()
        self.assertEqual(len(market_recorder.load_candles("NSE:NIFTY50-INDEX", "15")), 40)

        bars_5m = [
            {"time": 1700000100 + i * 300, "open": 25800.0 + i, "high": 25810.0 + i, "low": 25790.0 + i, "close": 25805.0 + i, "volume": 0}
            for i in range(30)
        ]
        ns = native_scanner.NativeMarketScanner()
        with patch.dict(os.environ, {"FYERS_APP_ID": "APP-100", "FYERS_ACCESS_TOKEN": "tok_" + "x" * 30}), \
             patch.object(fyers_connector, "fetch_intraday_candles_5m", return_value=[]), \
             patch.object(angel_connector, "is_configured", return_value=True), \
             patch.object(angel_connector, "fetch_intraday_candles_5m", return_value=bars_5m), \
             patch("urllib.request.urlopen") as mock_yahoo5:
            got_5 = ns.fetch_intraday_candles()
        self.assertEqual(len(got_5), 30)
        self.assertEqual(ns.data_source, "angel")
        mock_yahoo5.assert_not_called()
        self.assertEqual(len(market_recorder.load_candles("NSE:NIFTY50-INDEX", "5")), 30)

        # Yahoo 429 exponential cooldown skips subsequent Yahoo calls until cooldown expires
        sq2 = squeeze_scanner.SqueezeScanner()
        ns2 = native_scanner.NativeMarketScanner()
        calls_429 = {"count": 0}

        def raise_429(req, context=None, timeout=6):
            calls_429["count"] += 1
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)

        with patch.dict(os.environ, {"IRON_BOT_TEST_MODE": "0", "ENABLE_FYERS_DATA": "0", "ENABLE_ANGEL_DATA": "0"}), \
             patch.object(config, "ENABLE_FYERS_DATA", False), \
             patch.object(config, "ENABLE_ANGEL_DATA", False), \
             patch("urllib.request.urlopen", side_effect=raise_429):
            self.assertEqual(sq2.fetch_intraday_candles_15m(now_ts=1000.0), [])
            self.assertEqual(calls_429["count"], 2)  # query1 + query2 once
            self.assertEqual(sq2.fetch_intraday_candles_15m(now_ts=1020.0), [])
            self.assertEqual(calls_429["count"], 2)  # both hosts in cooldown, 0 new calls!

            with patch("time.time", return_value=1000.0):
                self.assertEqual(ns2.fetch_intraday_candles(), [])
                self.assertEqual(calls_429["count"], 3)
            with patch("time.time", return_value=1020.0):
                self.assertEqual(ns2.fetch_intraday_candles(), [])
                self.assertEqual(calls_429["count"], 3)  # 5m scanner in cooldown!

    def test_macro_radar_falls_back_to_angel_and_health_exposes_angel_flag(self):
        sample_bars = [
            {"time": 1700000100, "open": 25800.0, "high": 25810.0, "low": 25795.0, "close": 25808.0, "volume": 0}
        ]

        def raise_429(req, context=None, timeout=5):
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)

        with patch.dict(os.environ, {"IRON_BOT_TEST_MODE": "0"}), \
             patch("urllib.request.urlopen", side_effect=raise_429), \
             patch.object(angel_connector, "fetch_historical_candles", return_value=sample_bars) as mock_ang:
            got = macro_radar.fetch_candles("^NSEI", "5m", "2d")
        self.assertEqual(got, sample_bars)
        mock_ang.assert_called_once()
        self.assertGreaterEqual(mock_ang.call_args.kwargs["days"], 5)

        health = webhook_server.get_health()
        self.assertIn("angel_configured", health)

    def test_cache_invalidates_across_bar_close_boundary_for_15m_and_5m(self):
        bar_open = 1796012100  # 15m aligned
        unclosed_15m = [
            {"time": bar_open - (39 - i) * 900, "open": 25000.0, "high": 25005.0, "low": 24995.0, "close": 25000.0, "volume": 0}
            for i in range(40)
        ]
        closed_15m = [dict(b) for b in unclosed_15m]
        closed_15m[-1]["close"] = 25042.0

        sq = squeeze_scanner.SqueezeScanner()
        fetch_seq = [unclosed_15m, closed_15m]
        with patch.dict(os.environ, {"IRON_BOT_TEST_MODE": "0", "ENABLE_FYERS_DATA": "0"}), \
             patch.object(config, "ENABLE_FYERS_DATA", False), \
             patch.object(config, "ENABLE_ANGEL_DATA", True), \
             patch.object(angel_connector, "is_configured", return_value=True), \
             patch.object(angel_connector, "fetch_intraday_candles_15m", side_effect=fetch_seq) as mock_15:
            b1 = sq.fetch_intraday_candles_15m(now_ts=float(bar_open + 860))
            b2 = sq.fetch_intraday_candles_15m(now_ts=float(bar_open + 902))
        self.assertEqual(mock_15.call_count, 2, "Cache MUST invalidate once 15m bar confirmation boundary crosses!")
        self.assertEqual(b1[-1]["close"], 25000.0)
        self.assertEqual(b2[-1]["close"], 25042.0)

        # 5m scanner must likewise invalidate when crossing 300s boundary
        bar5_open = 1796012100
        unclosed_5m = [
            {"time": bar5_open - (29 - i) * 300, "open": 25000.0, "high": 25005.0, "low": 24995.0, "close": 25000.0, "volume": 0}
            for i in range(30)
        ]
        closed_5m = [dict(b) for b in unclosed_5m]
        closed_5m[-1]["close"] = 25025.0
        ns = native_scanner.NativeMarketScanner()
        with patch.dict(os.environ, {"IRON_BOT_TEST_MODE": "0", "ENABLE_FYERS_DATA": "0"}), \
             patch.object(config, "ENABLE_FYERS_DATA", False), \
             patch.object(config, "ENABLE_ANGEL_DATA", True), \
             patch.object(angel_connector, "is_configured", return_value=True), \
             patch.object(angel_connector, "fetch_intraday_candles_5m", side_effect=[unclosed_5m, closed_5m]) as mock_5, \
             patch("time.time", side_effect=[float(bar5_open + 289), float(bar5_open + 300)]):
            c1 = ns.fetch_intraday_candles()
            c2 = ns.fetch_intraday_candles()
        self.assertEqual(mock_5.call_count, 2, "5m cache MUST invalidate across bar confirmation boundary!")
        self.assertEqual(c1[-1]["close"], 25000.0)
        self.assertEqual(c2[-1]["close"], 25025.0)

    def test_yahoo_mismatched_array_lengths_do_not_raise_index_error(self):
        payload = json.dumps({
            "chart": {"result": [{
                "timestamp": [1700000100, 1700001000, 1700001900],
                "indicators": {"quote": [{
                    "open": [25000.0, 25010.0],
                    "high": [25010.0, 25020.0],
                    "low": [24990.0, 25000.0],
                    "close": [25005.0, 25015.0],
                }]},
            }]}
        }).encode()

        class FakeResp:
            def read(self): return payload
            def __enter__(self): return self
            def __exit__(self, *a): return False

        sq = squeeze_scanner.SqueezeScanner()
        ns = native_scanner.NativeMarketScanner()
        with patch.dict(os.environ, {"ENABLE_FYERS_DATA": "0", "ENABLE_ANGEL_DATA": "0"}), \
             patch.object(config, "ENABLE_FYERS_DATA", False), \
             patch.object(config, "ENABLE_ANGEL_DATA", False), \
             patch("urllib.request.urlopen", return_value=FakeResp()):
            bars15 = sq.fetch_intraday_candles_15m(now_ts=1700005000.0)
            bars5 = ns.fetch_intraday_candles()
        self.assertEqual(len(bars15), 2)
        self.assertEqual(len(bars5), 2)

    def test_angel_pre_open_clamp_multichunk_fail_closed_and_status_lock(self):
        seen_params = []

        class PreOpenSmart:
            def getCandleData(self, params):
                seen_params.append(dict(params))
                return {"status": True, "data": [["2026-12-10T15:15:00+05:30", 25800.0, 25820.0, 25790.0, 25810.0, 0]]}

        pre_open_now = datetime(2026, 12, 11, 8, 30, tzinfo=config.IST_TIMEZONE)
        with patch.object(angel_connector, "get_smart_connect", return_value=PreOpenSmart()):
            bars = angel_connector.fetch_historical_candles(resolution="15", days=5, now_ist=pre_open_now)
        self.assertEqual(len(bars), 1)
        self.assertLessEqual(seen_params[0]["fromdate"], seen_params[0]["todate"])
        self.assertTrue(seen_params[0]["todate"].startswith("2026-12-10"))

        # Multi-chunk failure must fail closed to [] instead of returning truncated chunk 1
        chunk_calls = {"n": 0}

        class PartialFailSmart:
            def getCandleData(self, params):
                chunk_calls["n"] += 1
                if chunk_calls["n"] == 1:
                    return {"status": True, "data": [["2026-10-15T09:15:00+05:30", 25000.0, 25010.0, 24990.0, 25005.0, 0]]}
                return {"status": False, "message": "Rate limit"}

        with patch.object(angel_connector, "get_smart_connect", return_value=PartialFailSmart()):
            partial = angel_connector.fetch_historical_candles(resolution="15", days=75, now_ist=datetime(2026, 12, 11, 14, 0, tzinfo=config.IST_TIMEZONE))
        self.assertEqual(partial, [])

        # _refresh_if_stale only resets once when failed_client matches
        c_old = object()
        c_new = object()
        angel_connector._smart_connect = c_old
        angel_connector._session_data = {"refreshToken": "r1"}
        with patch.object(angel_connector, "get_smart_connect", return_value=c_new) as mock_conn:
            got_new = angel_connector._refresh_if_stale(c_old)
            self.assertIs(got_new, c_new)
            angel_connector._smart_connect = c_new
            got_reused = angel_connector._refresh_if_stale(c_old)
            self.assertIs(got_reused, c_new)
            mock_conn.assert_called_once()

        # get_broker_status safely handles None _session_data without AttributeError
        angel_connector._session_data = None
        with patch.object(angel_connector, "get_smart_connect", return_value=c_new):
            st = angel_connector.get_broker_status()
        self.assertFalse(st["connected"])
        self.assertIn("DISCONNECTED", st["status_text"])

    def test_fyers_multichunk_401_returns_empty_and_code_minus8_triggers_cooldown(self):
        tok = "bad_tok_minus8_" + "x" * 25
        calls = {"n": 0}

        def fake_http(url, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1 and "2026-01-01" in url:
                return 200, {"s": "ok", "candles": [[1700000000, 25000.0, 25010.0, 24990.0, 25005.0, 100]]}, ""
            return 400, {"s": "error", "code": -8, "message": "Your token has expired"}, ""

        with patch.dict(os.environ, {"IRON_BOT_TEST_MODE": "0", "FYERS_APP_ID": "APP123-200", "FYERS_ACCESS_TOKEN": tok}), \
             patch.object(fyers_connector, "_http_json", side_effect=fake_http), \
             patch("time.sleep"), \
             patch("time.monotonic", return_value=200.0):
            bars = fyers_connector.fetch_historical_candles(range_from="2026-01-01", range_to="2026-05-01", resolution="5")
            self.assertEqual(bars, [])
            self.assertTrue(fyers_connector._is_token_in_cooldown(tok, now_mono=250.0))

    def test_concurrent_d1_trade_preserved_inside_engine_lock(self):
        paper_engine.engine.sync_state()
        dt_mkt = datetime(2026, 11, 30, 11, 0, tzinfo=config.IST_TIMEZONE)
        bars_5m = [
            {"time": int(dt_mkt.timestamp()) - (29 - i) * 300, "open": 25000.0, "high": 25010.0, "low": 24990.0, "close": 25005.0, "volume": 100}
            for i in range(30)
        ]
        sig = {"signal": "BUY_CE", "spot": 25050.0, "candle_range": 22.0, "atr": 25.0, "timestamp": bars_5m[-1]["time"]}
        quote = {"ltp": 200.0, "ask": 200.6, "bid": 199.4, "delta": 0.50, "strike": 25050, "expiry": "30-11-2026", "symbol": "NIFTY25050CE", "is_simulated": False, "is_stale": False, "age_seconds": 1.0}
        snap = {"spot": 25050.0, "atm_strike": 25050, "expiry": "30-11-2026", "pcr": 1.0, "call_wall_resistance": 25500, "put_wall_support": 24500, "is_simulated": False, "is_stale": False, "age_seconds": 1.0, "strikes": {25050: {"CE": {"lastPrice": 200.0}, "PE": {"lastPrice": 180.0}}}}

        # Simulate D1 BUY_PE appearing after pre-lock check inside evaluate_signal_confluence
        def inject_d1_during_oi(*args, **kwargs):
            with patch("config.get_now_ist", return_value=dt_mkt):
                paper_engine.engine.process_entry({
                    "signal_type": "BUY_PE",
                    "symbol": "NIFTY25150PE",
                    "spot_price": 25050.0,
                    "entry_price": 210.0,
                    "sl_price": 190.0,
                    "target_price": 254.0,
                    "quantity": 65,
                    "strategy": "15M_BBKC_ADX16",
                    "bb_mid_sl": 25120.0,
                })
            return {"has_confluence": True, "status": "NEUTRAL_CLEAR", "advisory": "", "pcr": 1.0, "call_wall": 25500, "put_wall": 24500}

        ns = native_scanner.NativeMarketScanner()
        with patch.object(config, "get_active_strategy_mode", return_value="UT_BOT"), \
             patch("config.get_now_ist", return_value=dt_mkt), \
             patch.object(ns, "fetch_intraday_candles", return_value=bars_5m), \
             patch.object(ns, "evaluate_ut_bot", return_value=(1, 25050.0, sig)), \
             patch.object(option_chain_shield, "get_oi_snapshot", return_value=snap), \
             patch.object(option_chain_shield, "get_real_option_quote", return_value=quote), \
             patch.object(option_chain_shield, "evaluate_signal_confluence", side_effect=inject_d1_during_oi):
            ns.scan_and_execute_cycle()

        active = database.get_active_trade()
        self.assertIsNotNone(active)
        self.assertEqual(active["strategy"], "15M_BBKC_ADX16")
        self.assertEqual(active["symbol"], "NIFTY25150PE")

        # Also verify webhook_server.handle_webhook preserves concurrent D1 trade inside engine.lock
        class DummyHandler(webhook_server.WebhookHandler):
            def __init__(self):
                self.responses = []
            def _send_json(self, code, data):
                self.responses.append((code, data))

        os.environ["IRON_BOT_DB_PATH"] = os.path.join(_TMP_DIR, f"trades_{self._testMethodName}_wh.db")
        database.init_db()
        paper_engine.engine.sync_state()
        dh = DummyHandler()
        with patch("config.get_now_ist", return_value=dt_mkt), \
             patch.object(option_chain_shield, "get_oi_snapshot", return_value=snap), \
             patch.object(option_chain_shield, "get_real_option_quote", return_value=quote), \
             patch.object(option_chain_shield, "evaluate_signal_confluence", side_effect=inject_d1_during_oi):
            dh.handle_webhook({"signal": "BUY_CE", "spot": 25050.0, "candle_range": 22.0}, internal=True)
        self.assertEqual(dh.responses[-1][0], 409)
        active_wh = database.get_active_trade()
        self.assertIsNotNone(active_wh)
        self.assertEqual(active_wh["strategy"], "15M_BBKC_ADX16")


if __name__ == "__main__":
    unittest.main(verbosity=2)
