"""
Unit & Integration Tests for Fyers API v3 Market Data Connector & Market Recorder.
All network calls are mocked and DBs are isolated to temp files.
"""

import base64
import csv
import hashlib
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ["IRON_BOT_TEST_MODE"] = "1"
_TMP_DIR = tempfile.mkdtemp(prefix="iron_bot_fyers_tests_")
os.environ.setdefault("IRON_BOT_DB_PATH", os.path.join(_TMP_DIR, "trades_test.db"))

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import config
import database
import fyers_connector
import market_recorder
import native_scanner
import option_chain_shield
import webhook_server
import backtester


def _fake_jwt(sub: str) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"HS256"}').rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(json.dumps({"sub": sub}).encode()).rstrip(b"=").decode()
    return f"{hdr}.{body}.sig1234567890"


class TestFyersConnector(unittest.TestCase):
    def setUp(self):
        self.db_path = os.path.join(_TMP_DIR, f"trades_{self._testMethodName}.db")
        self.mdb_path = os.path.join(_TMP_DIR, f"market_{self._testMethodName}.db")
        os.environ["IRON_BOT_DB_PATH"] = self.db_path
        os.environ["IRON_BOT_MARKET_DB_PATH"] = self.mdb_path
        database.init_db()
        market_recorder.close_pooled_connections()
        market_recorder._initialized_paths.clear()
        market_recorder._last_snap_record_ts = 0.0
        fyers_connector.reset_chain_stall_tracker()
        for k in ("FYERS_APP_ID", "FYERS_SECRET_KEY", "FYERS_ACCESS_TOKEN", "FYERS_REDIRECT_URI"):
            os.environ.pop(k, None)

    def tearDown(self):
        market_recorder.close_pooled_connections()
        for k in ("FYERS_APP_ID", "FYERS_SECRET_KEY", "FYERS_ACCESS_TOKEN", "FYERS_REDIRECT_URI"):
            os.environ.pop(k, None)

    def test_extract_auth_code_and_auth_url(self):
        jwt_code = _fake_jwt("auth_code")
        full_url = f"https://trade.fyers.in/api-login/redirect-uri/index.html?s=ok&code=200&auth_code={jwt_code}&state=ironbot"
        self.assertEqual(fyers_connector.extract_auth_code(full_url), jwt_code)
        self.assertEqual(fyers_connector.extract_auth_code(jwt_code), jwt_code)

        with patch.dict(os.environ, {"FYERS_APP_ID": "TESTAPP-200"}):
            auth_url = fyers_connector.get_auth_url()
            self.assertIn("client_id=TESTAPP-200", auth_url)
            self.assertIn("response_type=code", auth_url)

    def test_exchange_auth_code_computes_sha256_and_persists_token(self):
        auth_jwt = _fake_jwt("auth_code")
        access_jwt = _fake_jwt("access_token") + "_long_enough_for_check"
        seen_payloads = []

        def fake_http(url, payload=None, headers=None, timeout=6.0):
            if "validate-authcode" in url:
                seen_payloads.append(payload)
                return 200, {"s": "ok", "code": 200, "access_token": access_jwt}, ""
            if "profile" in url:
                return 200, {"s": "ok", "data": {"fy_id": "FAL49172", "name": "CHIRAG RAVAT"}}, ""
            return 404, None, "not found"

        with patch.dict(os.environ, {"FYERS_APP_ID": "APP123-200", "FYERS_SECRET_KEY": "SEC456"}):
            with patch.object(fyers_connector, "_http_json", side_effect=fake_http):
                res = fyers_connector.update_access_token(
                    f"https://trade.fyers.in/api-login/redirect-uri/index.html?auth_code={auth_jwt}"
                )

        self.assertTrue(res["success"])
        self.assertEqual(res["fy_id"], "FAL49172")
        expected_hash = hashlib.sha256(b"APP123-200:SEC456").hexdigest()
        self.assertEqual(seen_payloads[0]["appIdHash"], expected_hash)
        self.assertEqual(seen_payloads[0]["code"], auth_jwt)
        self.assertEqual(database.get_config("FYERS_ACCESS_TOKEN"), access_jwt)

    def test_fetch_historical_candles_chunks_dedupes_and_filters_bad_bars(self):
        calls = []

        def fake_http(url, payload=None, headers=None, timeout=6.0):
            calls.append(url)
            if "2026-01-01" in url:
                return 200, {
                    "s": "ok",
                    "candles": [
                        [1700000300, 25010.0, 25020.0, 25005.0, 25015.0, 100],
                        [1700000000, 25000.0, 25015.0, 24995.0, 25010.0, 200],
                        [1700000600, -5.0, 10.0, 1.0, 5.0, 10],  # invalid negative open
                        [1700000900, 100.0, 90.0, 110.0, 95.0, 10],  # invalid high < low
                    ],
                }, ""
            return 200, {
                "s": "ok",
                "candles": [
                    [1700000300, 25010.0, 25020.0, 25005.0, 25015.0, 100],  # duplicate ts
                    [1700001200, 25015.0, 25030.0, 25010.0, 25025.0, 300],
                ],
            }, ""

        with patch.dict(os.environ, {"FYERS_APP_ID": "APP123-200", "FYERS_ACCESS_TOKEN": "tok_" + "x" * 30}), \
             patch.object(fyers_connector, "_http_json", side_effect=fake_http), \
             patch("time.sleep"):
            bars = fyers_connector.fetch_historical_candles(
                symbol="NSE:NIFTY50-INDEX",
                resolution="5",
                range_from="2026-01-01",
                range_to="2026-06-01",
            )

        self.assertGreaterEqual(len(calls), 2, "Must chunk >95 day intraday window")
        self.assertEqual([b["time"] for b in bars], [1700000000, 1700000300, 1700001200])

    def test_fetch_historical_candles_aborts_immediately_on_401(self):
        calls = []

        def fake_http(url, **kwargs):
            calls.append(url)
            return 401, {"s": "error", "code": -16, "message": "Token expired"}, ""

        with patch.dict(os.environ, {"FYERS_APP_ID": "APP123-200", "FYERS_ACCESS_TOKEN": "tok_" + "x" * 30}), \
             patch.object(fyers_connector, "_http_json", side_effect=fake_http):
            bars = fyers_connector.fetch_historical_candles(
                range_from="2026-01-01", range_to="2026-10-01", resolution="1"
            )
        self.assertEqual(bars, [])
        self.assertEqual(len(calls), 1)

    def test_fetch_option_chain_normalizes_fyers_payload(self):
        sample_chain = {
            "s": "ok",
            "data": {
                "callOi": 2000000,
                "putOi": 2400000,
                "expiryData": [{"date": "01-12-2026"}],
                "indiavixData": {"ltp": 16.55},
                "optionsChain": [
                    {"option_type": "", "strike_price": -1, "ltp": 25607.2, "symbol": "NSE:NIFTY50-INDEX"},
                    {"option_type": "CE", "strike_price": 25600, "ltp": 143.75, "bid": 142.55, "ask": 143.75, "oi": 5393245, "oich": 1000, "symbol": "NSE:NIFTY26D0125600CE"},
                    {"option_type": "PE", "strike_price": 25600, "ltp": 158.25, "bid": 158.25, "ask": 159.55, "oi": 5504135, "oich": 2000, "symbol": "NSE:NIFTY26D0125600PE"},
                    {"option_type": "CE", "strike_price": 25700, "ltp": 103.10, "bid": 103.00, "ask": 104.00, "oi": 7821645, "oich": 5000, "symbol": "NSE:NIFTY26D0125700CE"},
                ],
            },
        }
        with patch.dict(os.environ, {"FYERS_APP_ID": "APP123-200", "FYERS_ACCESS_TOKEN": "tok_" + "x" * 30}), \
             patch.object(fyers_connector, "_http_json", return_value=(200, sample_chain, "")):
            snap = fyers_connector.fetch_option_chain()

        self.assertIsNotNone(snap)
        self.assertEqual(snap["source"], "fyers")
        self.assertFalse(snap["is_simulated"])
        self.assertEqual(snap["spot"], 25607.2)
        self.assertEqual(snap["atm_strike"], 25600)
        self.assertEqual(snap["vix"], 16.55)
        self.assertEqual(snap["pcr"], 1.2)
        self.assertEqual(snap["call_wall_resistance"], 25700)
        self.assertEqual(snap["ce_bid"], 142.55)
        self.assertEqual(snap["ce_ask"], 143.75)
        self.assertEqual(snap["pe_bid"], 158.25)
        self.assertEqual(snap["pe_ask"], 159.55)


class TestMarketRecorderAndIntegration(unittest.TestCase):
    def setUp(self):
        self.db_path = os.path.join(_TMP_DIR, f"trades_{self._testMethodName}.db")
        self.mdb_path = os.path.join(_TMP_DIR, f"market_{self._testMethodName}.db")
        os.environ["IRON_BOT_DB_PATH"] = self.db_path
        os.environ["IRON_BOT_MARKET_DB_PATH"] = self.mdb_path
        database.init_db()
        market_recorder._initialized_paths.clear()
        market_recorder._last_snap_record_ts = 0.0

    def test_candle_upsert_load_and_csv_export(self):
        bars = [
            {"time": 1795664700, "open": 25800.0, "high": 25830.0, "low": 25790.0, "close": 25820.0, "volume": 1000},
            {"time": 1795665000, "open": 25820.0, "high": 25840.0, "low": 25810.0, "close": 25835.0, "volume": 1200},
        ]
        n = market_recorder.upsert_candles("NSE:NIFTY50-INDEX", "5", bars, source="fyers")
        self.assertEqual(n, 2)
        # Re-upsert same bars must stay idempotent (still 2 rows)
        market_recorder.upsert_candles("NSE:NIFTY50-INDEX", "5", bars, source="fyers")
        loaded = market_recorder.load_candles("NSE:NIFTY50-INDEX", "5")
        self.assertEqual(len(loaded), 2)
        self.assertEqual(loaded[1]["close"], 25835.0)

        csv_out = os.path.join(_TMP_DIR, "nifty_5m.csv")
        cnt = market_recorder.export_candles_csv(csv_out, "NSE:NIFTY50-INDEX", "5")
        self.assertEqual(cnt, 2)
        with open(csv_out, "r", encoding="utf-8") as handle:
            rows = list(csv.reader(handle))
        self.assertEqual(rows[0][:5], ["ts", "iso_ist", "symbol", "resolution", "open"])
        self.assertEqual(len(rows), 3)

    def test_snapshot_recorder_filters_simulated_stale_and_records_real_ticks(self):
        self.assertFalse(market_recorder.record_option_snapshot({"spot": 25600.0, "is_simulated": True}, force=True))
        self.assertFalse(market_recorder.record_option_snapshot({"spot": 25600.0, "is_stale": True}, force=True))
        self.assertFalse(market_recorder.record_option_snapshot({"spot": 0.0, "is_simulated": False}, force=True))

        real_snap = {
            "source": "fyers",
            "spot": 25607.2,
            "vix": 16.55,
            "expiry": "01-12-2026",
            "atm_strike": 25600,
            "pcr": 0.85,
            "call_wall_resistance": 25700,
            "put_wall_support": 25500,
            "is_simulated": False,
            "is_stale": False,
            "strikes": {
                25600: {
                    "CE": {"lastPrice": 143.75, "bidprice": 142.55, "askPrice": 143.75, "openInterest": 5393245},
                    "PE": {"lastPrice": 158.25, "bidprice": 158.25, "askPrice": 159.55, "openInterest": 5504135},
                },
                26500: {  # >500 pts from ATM -> excluded from strike tick table
                    "CE": {"lastPrice": 1.5, "bidprice": 1.4, "askPrice": 1.6, "openInterest": 100},
                },
            },
        }
        self.assertTrue(market_recorder.record_option_snapshot(real_snap, min_interval_sec=60.0))
        # Second immediate write throttled
        self.assertFalse(market_recorder.record_option_snapshot(real_snap, min_interval_sec=60.0))

        stats = market_recorder.get_recording_stats()
        self.assertEqual(stats["option_snapshots"], 1)
        self.assertEqual(stats["option_strike_ticks"], 1)

    def test_scanner_prefers_fyers_and_falls_back_to_yahoo(self):
        fake_bars = [
            {"time": 1700000000 + i * 300, "open": 25000.0 + i, "high": 25010.0 + i, "low": 24995.0 + i, "close": 25005.0 + i, "volume": 100}
            for i in range(30)
        ]
        sc = native_scanner.NativeMarketScanner()
        with patch.dict(os.environ, {"FYERS_APP_ID": "APP123-200", "FYERS_ACCESS_TOKEN": "tok_" + "x" * 30}), \
             patch.object(fyers_connector, "fetch_intraday_candles_5m", return_value=fake_bars):
            candles = sc.fetch_intraday_candles()
        self.assertEqual(len(candles), 30)
        self.assertEqual(sc.data_source, "fyers")
        self.assertEqual(len(market_recorder.load_candles("NSE:NIFTY50-INDEX", "5")), 30)

        # Failover to Yahoo when Fyers returns empty (use 300s-aligned timestamps)
        yahoo_payload = json.dumps({
            "chart": {"result": [{
                "timestamp": [1700000100 + i * 300 for i in range(5)],
                "indicators": {"quote": [{
                    "open": [25000.0] * 5, "high": [25010.0] * 5, "low": [24990.0] * 5, "close": [25005.0] * 5
                }]},
            }]}
        }).encode()

        class FakeYahooResp:
            def read(self): return yahoo_payload
            def __enter__(self): return self
            def __exit__(self, *a): return False

        with patch.dict(os.environ, {"FYERS_APP_ID": "APP123-200", "FYERS_ACCESS_TOKEN": "tok_" + "x" * 30}), \
             patch.object(fyers_connector, "fetch_intraday_candles_5m", return_value=[]), \
             patch("urllib.request.urlopen", return_value=FakeYahooResp()):
            y_candles = sc.fetch_intraday_candles()
        self.assertEqual(len(y_candles), 5)
        self.assertEqual(sc.data_source, "yahoo")

    def test_option_chain_shield_prefers_fyers_and_falls_back_to_relay(self):
        fake_fyers_snap = {
            "spot": 25600.0, "atm_strike": 25600, "strikes": {}, "pcr": 1.1,
            "call_wall_resistance": 25700, "put_wall_support": 25500, "source": "fyers",
        }
        with patch.dict(os.environ, {"FYERS_APP_ID": "APP123-200", "FYERS_ACCESS_TOKEN": "tok_" + "x" * 30}), \
             patch.object(fyers_connector, "fetch_option_chain", return_value=fake_fyers_snap):
            snap = option_chain_shield.fetch_live_nse_option_chain()
        self.assertEqual(snap["source"], "fyers")

        relay_payload = json.dumps({
            "records": {
                "underlyingValue": 25610.0,
                "expiryDates": ["01-12-2026"],
                "data": [{"expiryDate": "01-12-2026", "strikePrice": 25600, "CE": {"lastPrice": 140.0, "openInterest": 50000}, "PE": {"lastPrice": 150.0, "openInterest": 60000}}],
            }
        }).encode()

        class FakeRelayResp:
            def read(self): return relay_payload
            def __enter__(self): return self
            def __exit__(self, *a): return False

        with patch.dict(os.environ, {"FYERS_APP_ID": "APP123-200", "FYERS_ACCESS_TOKEN": "tok_" + "x" * 30}), \
             patch.object(fyers_connector, "fetch_option_chain", return_value=None), \
             patch("urllib.request.urlopen", return_value=FakeRelayResp()):
            relay_snap = option_chain_shield.fetch_live_nse_option_chain()
        self.assertIsNotNone(relay_snap)
        self.assertEqual(relay_snap["spot"], 25610.0)

    def test_health_includes_data_source_and_recorder_metrics(self):
        health = webhook_server.get_health()
        self.assertIn("scanner_source", health)
        self.assertIn("fyers_configured", health)
        self.assertIn("market_recorder", health)
        self.assertIn("candles_5m", health["market_recorder"])

    def test_historical_replay_computes_deterministic_metrics_from_db(self):
        base_ts = 1765000500  # grid-aligned 5m IST epoch
        bars_5m = []
        bars_1m = []
        px = 25000.0
        for i in range(60):
            t5 = base_ts + i * 300
            px = px + (8.0 if i > 28 else (-2.0 if i % 2 == 0 else 2.0))
            bars_5m.append({"time": t5, "open": px - 3.0, "high": px + 5.0, "low": px - 6.0, "close": px, "volume": 100})
            for j in range(5):
                t1 = t5 + j * 60
                bars_1m.append({"time": t1, "open": px - 1.0, "high": px + 4.0, "low": px - 3.0, "close": px + j * 0.5, "volume": 20})
        market_recorder.upsert_candles("NSE:NIFTY50-INDEX", "5", bars_5m, source="test")
        market_recorder.upsert_candles("NSE:NIFTY50-INDEX", "1", bars_1m, source="test")

        res = backtester.run_historical_replay(initial_capital=100000.0, daily_loss_limit=2500.0, max_daily_trades=4)
        self.assertEqual(res["bars_5m"], 60)
        self.assertEqual(res["bars_1m"], 300)
        self.assertGreaterEqual(res["raw_ut_signals"], 1)
        self.assertEqual(res["params"]["capital"], 100000.0)
        self.assertEqual(res["params"]["daily_loss_limit"], 2500.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
