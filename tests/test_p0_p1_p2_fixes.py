"""
Regression Tests for Iron Bot P0, P1, and P2 Audit Fixes (20 Defects).
Covers security redaction, single-broker locking, non-blocking I/O, Fyers checks,
Black-Scholes Greeks, quote stall detection, HTTP 429 retry, R:R expectancy, and route auth.
"""

import importlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from unittest.mock import patch

os.environ["IRON_BOT_TEST_MODE"] = "1"
_TMP_DIR = tempfile.mkdtemp(prefix="iron_bot_p0_p2_tests_")
os.environ.setdefault("IRON_BOT_DB_PATH", os.path.join(_TMP_DIR, "trades_init.db"))

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import config
import database
import dhan_connector
import angel_connector
import fyers_connector
import market_recorder
import native_scanner
import option_chain_shield
import paper_engine
import risk_manager
import webhook_server


class IsolatedP0P2TestCase(unittest.TestCase):
    def setUp(self):
        self.db_path = os.path.join(_TMP_DIR, f"trades_{self._testMethodName}.db")
        self.mdb_path = os.path.join(_TMP_DIR, f"market_{self._testMethodName}.db")
        os.environ["IRON_BOT_TEST_MODE"] = "1"
        os.environ["IRON_BOT_DB_PATH"] = self.db_path
        os.environ["IRON_BOT_MARKET_DB_PATH"] = self.mdb_path
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        if os.path.exists(self.mdb_path):
            os.remove(self.mdb_path)
        database.init_db()
        database.reset_daily_limits()
        database.init_campaign_wallet(initial_capital=100000.0, start_date="2026-11-25")
        market_recorder.close_pooled_connections()
        market_recorder._initialized_paths.clear()
        market_recorder._last_snap_record_ts = 0.0
        fyers_connector.reset_chain_stall_tracker()
        paper_engine.engine.sync_state()
        config.WEBHOOK_SECRET = "test_secret_123"
        config.ACTIVE_BROKER = "NONE"

    def tearDown(self):
        market_recorder.close_pooled_connections()
        for k in (
            "FYERS_APP_ID",
            "FYERS_SECRET_KEY",
            "FYERS_ACCESS_TOKEN",
            "FYERS_REDIRECT_URI",
            "IRON_BOT_ALLOW_LIVE_ORDERS",
        ):
            os.environ.pop(k, None)


class TestP0CriticalBlockers(IsolatedP0P2TestCase):
    def test_p0_1_raw_text_secret_redaction_in_form_webhook_and_logs(self):
        srv = webhook_server.ThreadingHTTPServer(("127.0.0.1", 0), webhook_server.WebhookHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        log_buf = []
        try:
            config.WEBHOOK_SECRET = "TOP_SECRET"
            now_mkt = datetime(2026, 11, 30, 10, 30, tzinfo=config.IST_TIMEZONE)
            orig_info = webhook_server.logger.info
            with patch("config.get_now_ist", return_value=now_mkt), \
                 patch.object(webhook_server.logger, "info", side_effect=lambda msg, *a: log_buf.append(str(msg) % a if a else str(msg)) or orig_info(msg, *a)):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/webhook",
                    data=b"secret=TOP_SECRET&signal=BUY_CE&spot=25050&entry_price=200&candle_range=20",
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    method="POST",
                )
                with urllib.request.urlopen(req) as resp:
                    self.assertEqual(resp.status, 200)

            with database.db_session() as conn:
                rows = [r[0] for r in conn.execute("SELECT details FROM audit_logs").fetchall()]
            self.assertTrue(len(rows) > 0)
            self.assertFalse(any("TOP_SECRET" in r for r in rows), f"Secret leaked in audit_logs: {rows}")
            self.assertFalse(any("TOP_SECRET" in line for line in log_buf), f"Secret leaked in log: {log_buf}")
            self.assertTrue(any("***REDACTED***" in r for r in rows))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_p0_2_single_active_broker_and_no_network_inside_engine_lock(self):
        lock_state_inside_broker = []

        def check_lock_and_route(payload, **kwargs):
            # Another thread must be able to acquire engine.lock immediately because broker call is OUTSIDE lock
            acquired = [False]
            def probe():
                if paper_engine.engine.lock.acquire(timeout=0.05):
                    acquired[0] = True
                    paper_engine.engine.lock.release()
            t = threading.Thread(target=probe)
            t.start()
            t.join(timeout=1.0)
            lock_state_inside_broker.append(acquired[0])
            return {"routed": False, "mode": "PAPER_TRADING"}

        trade_params = {
            "signal_type": "BUY_CE",
            "symbol": "NIFTY25200CE",
            "spot_price": 25200.0,
            "entry_price": 200.0,
            "sl_price": 185.0,
            "target_price": 227.0,
            "quantity": 65,
            "is_runner": False,
        }

        with patch.object(config, "ACTIVE_BROKER", "DHAN"), \
             patch.object(dhan_connector, "route_order_to_broker", side_effect=check_lock_and_route) as mock_dhan, \
             patch.object(angel_connector, "route_order_to_broker") as mock_angel, \
             patch.object(dhan_connector, "route_exit_to_broker", side_effect=check_lock_and_route) as mock_dhan_exit:
            tid = paper_engine.engine.process_entry(dict(trade_params))
            self.assertGreater(tid, 0)
            mock_dhan.assert_called_once()
            mock_angel.assert_not_called()
            self.assertEqual(lock_state_inside_broker, [True])

            paper_engine.engine.force_exit(exit_price=205.0, reason="MANUAL_TEST")
            mock_dhan_exit.assert_called_once()
            self.assertEqual(lock_state_inside_broker, [True, True])

    def test_p0_3_fyers_8am_handshake_and_weekend_gate(self):
        # Weekday Monday 08:00 AM IST with invalid Fyers token -> Telegram warning with /update_token
        mon_8am = datetime(2026, 11, 30, 8, 5, tzinfo=config.IST_TIMEZONE)
        self.assertEqual(mon_8am.weekday(), 0)
        with patch.object(fyers_connector, "get_profile", return_value=None), \
             patch.dict(os.environ, {"FYERS_APP_ID": "APP123-200", "FYERS_ACCESS_TOKEN": "expired_" + "x" * 25}), \
             patch("telegram_notifier.send_telegram_alert", return_value=True) as mock_tg, \
             patch("angel_connector.run_8am_handshake", return_value={"status": "DISCONNECTED"}), \
             patch("macro_radar.send_morning_briefing", return_value=True):
            done_date = webhook_server._run_8am_tasks_if_due(mon_8am, None)
        self.assertEqual(done_date, "2026-11-30")
        mock_tg.assert_called()
        self.assertIn("/update_token", mock_tg.call_args_list[0].args[0])

        # Weekend Saturday 08:00 AM IST -> Completely bypassed!
        sat_8am = datetime(2026, 11, 28, 8, 5, tzinfo=config.IST_TIMEZONE)
        self.assertEqual(sat_8am.weekday(), 5)
        with patch.object(fyers_connector, "run_8am_handshake") as mock_fy, \
             patch("angel_connector.run_8am_handshake") as mock_an, \
             patch("macro_radar.send_morning_briefing") as mock_ma:
            out_date = webhook_server._run_8am_tasks_if_due(sat_8am, None)
        self.assertIsNone(out_date)
        mock_fy.assert_not_called()
        mock_an.assert_not_called()
        mock_ma.assert_not_called()

    def test_p0_4_env_var_standardization_allow_live_orders(self):
        try:
            with patch.dict(os.environ, {"IRON_BOT_ALLOW_LIVE_ORDERS": "1"}):
                importlib.reload(config)
                self.assertTrue(config.ALLOW_LIVE_ORDERS)
            os.environ.pop("IRON_BOT_ALLOW_LIVE_ORDERS", None)
            importlib.reload(config)
            self.assertFalse(config.ALLOW_LIVE_ORDERS)
        finally:
            os.environ.pop("IRON_BOT_ALLOW_LIVE_ORDERS", None)
            importlib.reload(config)
            config.WEBHOOK_SECRET = "test_secret_123"


class TestP1ExecutionConcurrencyAndData(IsolatedP0P2TestCase):
    def test_p1_1_unvalidated_opposite_signal_preserves_active_trade(self):
        # Enter active CE trade first
        now_mkt = datetime(2026, 11, 30, 10, 30, tzinfo=config.IST_TIMEZONE)
        tid = paper_engine.engine.process_entry({
            "signal_type": "BUY_CE",
            "symbol": "NIFTY25200CE",
            "spot_price": 25200.0,
            "entry_price": 200.0,
            "sl_price": 185.0,
            "target_price": 227.0,
            "quantity": 65,
            "is_runner": False,
        })
        self.assertGreater(tid, 0)

        srv = webhook_server.ThreadingHTTPServer(("127.0.0.1", 0), webhook_server.WebhookHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            # Send opposite BUY_PE at 20:00 IST (out of hours) -> MUST reject 400 and preserve CE trade!
            after_hrs = datetime(2026, 11, 30, 20, 0, tzinfo=config.IST_TIMEZONE)
            with patch("config.get_now_ist", return_value=after_hrs):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/webhook",
                    data=json.dumps({"signal": "BUY_PE", "spot": 25150.0, "entry_price": 200.0, "candle_range": 20.0}).encode(),
                    headers={"Content-Type": "application/json", "X-Iron-Secret": "test_secret_123"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req)
                self.assertEqual(ctx.exception.code, 400)
                ctx.exception.close()
            active = database.get_active_trade()
            self.assertIsNotNone(active)
            self.assertEqual(active["id"], tid)

            # Now send valid BUY_PE at 10:30 IST -> closes CE and opens PE
            with patch("config.get_now_ist", return_value=now_mkt):
                req2 = urllib.request.Request(
                    f"http://127.0.0.1:{port}/webhook",
                    data=json.dumps({"signal": "BUY_PE", "spot": 25150.0, "entry_price": 200.0, "candle_range": 22.0}).encode(),
                    headers={"Content-Type": "application/json", "X-Iron-Secret": "test_secret_123"},
                    method="POST",
                )
                with urllib.request.urlopen(req2) as resp2:
                    self.assertEqual(resp2.status, 200)
            active2 = database.get_active_trade()
            self.assertIsNotNone(active2)
            self.assertEqual(active2["signal_type"], "BUY_PE")
            self.assertNotEqual(active2["id"], tid)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_p1_2_http_io_runs_outside_engine_lock(self):
        entered_http = threading.Event()
        release_http = threading.Event()
        monitor_acquired = [False]

        def slow_quote(*args, **kwargs):
            entered_http.set()
            release_http.wait(timeout=2.0)
            return {
                "ltp": 200.0, "ask": 200.6, "bid": 199.4, "delta": 0.50,
                "strike": 25050, "expiry": "Weekly", "symbol": "NIFTY25050CE",
                "source": "chain", "is_simulated": False, "is_stale": False, "age_seconds": 0.1,
            }

        srv = webhook_server.ThreadingHTTPServer(("127.0.0.1", 0), webhook_server.WebhookHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            now_mkt = datetime(2026, 11, 30, 10, 30, tzinfo=config.IST_TIMEZONE)
            resp_holder = []

            def send_wh():
                with patch("config.get_now_ist", return_value=now_mkt), \
                     patch("option_chain_shield.get_real_option_quote", side_effect=slow_quote):
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/webhook",
                        data=json.dumps({"signal": "BUY_CE", "spot": 25050.0, "candle_range": 22.0}).encode(),
                        headers={"Content-Type": "application/json", "X-Iron-Secret": "test_secret_123"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req) as resp:
                        resp_holder.append(resp.status)

            t = threading.Thread(target=send_wh)
            t.start()
            self.assertTrue(entered_http.wait(timeout=2.0))
            if paper_engine.engine.lock.acquire(timeout=0.1):
                monitor_acquired[0] = True
                paper_engine.engine.lock.release()
            release_http.set()
            t.join(timeout=3.0)
            self.assertTrue(monitor_acquired[0], "engine.lock was held during external HTTP fetch!")
            self.assertEqual(resp_holder, [200])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_p1_3_and_p1_5_fyers_bs_greeks_and_frozen_feed_staleness(self):
        sample_chain = {
            "s": "ok",
            "data": {
                "callOi": 1000000,
                "putOi": 1200000,
                "expiryData": [{"date": "01-12-2026"}],
                "indiavixData": {"ltp": 16.0},
                "optionsChain": [
                    {"option_type": "", "strike_price": -1, "ltp": 25600.0},
                    {"option_type": "CE", "strike_price": 25400, "ltp": 245.0, "oi": 100000, "oich": 500, "volume": 1200},
                    {"option_type": "CE", "strike_price": 25600, "ltp": 135.0, "oi": 500000, "oich": 1200, "volume": 4500},
                    {"option_type": "PE", "strike_price": 25600, "ltp": 130.0, "oi": 520000, "oich": -800, "volume": 4100},
                    {"option_type": "CE", "strike_price": 25900, "ltp": 32.0, "oi": 700000, "oich": 9000, "volume": 8000},
                ],
            },
        }
        mon_1030 = datetime(2026, 11, 30, 10, 30, tzinfo=config.IST_TIMEZONE)
        t_clock = [1796014800.0]

        with patch.dict(os.environ, {"FYERS_APP_ID": "APP123-200", "FYERS_ACCESS_TOKEN": "tok_" + "x" * 30}), \
             patch("config.get_now_ist", return_value=mon_1030), \
             patch.object(fyers_connector, "_http_json", return_value=(200, sample_chain, "")), \
             patch("fyers_connector.time.time", side_effect=lambda: t_clock[0]):
            snap1 = fyers_connector.fetch_option_chain()
            self.assertIsNotNone(snap1)
            # P1-5: BS delta scales realistically ITM > ATM > OTM and populates IV
            d_itm = snap1["strikes"][25400]["CE"]["delta"]
            d_atm = snap1["strikes"][25600]["CE"]["delta"]
            d_otm = snap1["strikes"][25900]["CE"]["delta"]
            self.assertGreater(d_itm, d_atm)
            self.assertGreater(d_atm, d_otm)
            self.assertGreater(snap1["strikes"][25600]["CE"]["impliedVolatility"], 5.0)
            self.assertEqual(snap1["frozen_polls"], 1)

            # Advance wall clock 75s with IDENTICAL payload during market hours -> P1-3 frozen detection
            t_clock[0] += 75.0
            snap2 = fyers_connector.fetch_option_chain()
            self.assertEqual(snap2["frozen_polls"], 2)
            self.assertEqual(snap2["upstream_ts"], snap1["upstream_ts"])

            # option_chain_shield._finalize_snapshot must mark frozen feed stale during market hours
            fin = option_chain_shield._finalize_snapshot(snap2, now=t_clock[0], age=0.5, stale_limit=20.0)
            self.assertTrue(fin["is_stale"])

    def test_p1_4_scanner_emits_dynamic_atr_in_signal(self):
        sc = native_scanner.NativeMarketScanner()
        # Flat range followed by strong breakout bar producing UT Bot BUY_CE crossover above 20 EMA
        bars = [
            {
                "time": 1700000000 + i * 300,
                "open": 25000.0,
                "high": 25010.0,
                "low": 24990.0,
                "close": 24995.0,
            }
            for i in range(24)
        ]
        bars.append({"time": 1700000000 + 24 * 300, "open": 24995.0, "high": 25140.0, "low": 24995.0, "close": 25135.0})
        bars.append({"time": 1700000000 + 25 * 300, "open": 25135.0, "high": 25145.0, "low": 25130.0, "close": 25140.0})
        _, _, sig = sc.evaluate_ut_bot(bars)
        self.assertIsNotNone(sig)
        self.assertIn("atr", sig)
        self.assertGreater(sig["atr"], 0.0)

    def test_p1_6_no_inverted_target_clamp(self):
        res = risk_manager.calculate_trade_parameters({"spot": 25200.0, "signal": "BUY_CE", "entry_price": 200.0, "atr": 25.0})
        sl_pts = round(res["entry_price"] - res["sl_price"], 1)
        tp_pts = round(res["target_price"] - res["entry_price"], 1)
        self.assertGreaterEqual(tp_pts, round(max(1.8 * sl_pts, 20.0), 1))

    def test_p1_7_cost_lock_exit_reason_classified_correctly(self):
        mkt_now = datetime(2026, 11, 30, 10, 15, tzinfo=config.IST_TIMEZONE)
        with patch.object(config, "get_now_ist", return_value=mkt_now):
            paper_engine.engine.process_entry({
                "signal_type": "BUY_CE",
                "symbol": "NIFTY25200CE",
                "spot_price": 25200.0,
                "entry_price": 200.0,
                "sl_price": 185.0,
                "target_price": 230.0,
                "quantity": 65,
            })
            paper_engine.engine.update_tick(211.5)
            self.assertEqual(paper_engine.engine.milestone_reached, 2)
            res = paper_engine.engine.update_tick(200.0)
            self.assertEqual(res["reason"], "COST_LOCK_SL_HIT")

    def test_p1_8_fyers_history_exponential_backoff_retries_and_raises(self):
        responses = [
            (429, {"s": "error", "message": "Rate limited"}, ""),
            (503, {"s": "error", "message": "Upstream unavailable"}, ""),
            (200, {"s": "ok", "candles": [[1700000000, 25000.0, 25020.0, 24990.0, 25010.0, 100]]}, ""),
        ]
        with patch.dict(os.environ, {"FYERS_APP_ID": "APP123-200", "FYERS_ACCESS_TOKEN": "tok_" + "x" * 30}), \
             patch.object(fyers_connector, "_http_json", side_effect=responses), \
             patch("fyers_connector.time.sleep") as mock_sleep:
            bars = fyers_connector.fetch_historical_candles(range_from="2026-11-01", range_to="2026-11-10")
        self.assertEqual(len(bars), 1)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [1.0, 2.0])

        # Persistent 429 across all retries -> sleeps 1, 2, 4s then raises RuntimeError
        with patch.dict(os.environ, {"FYERS_APP_ID": "APP123-200", "FYERS_ACCESS_TOKEN": "tok_" + "x" * 30}), \
             patch.object(fyers_connector, "_http_json", return_value=(429, {"s": "error", "message": "Too many requests"}, "")), \
             patch("fyers_connector.time.sleep") as mock_sleep_fail:
            with self.assertRaises(RuntimeError):
                fyers_connector.fetch_historical_candles(range_from="2026-11-01", range_to="2026-11-10")
        self.assertEqual([c.args[0] for c in mock_sleep_fail.call_args_list], [1.0, 2.0, 4.0])

    def test_p1_9_oich_iv_volume_saved_post_commit_throttle_and_pruning(self):
        snap = {
            "source": "fyers",
            "spot": 25600.0,
            "vix": 15.0,
            "expiry": "01-12-2026",
            "atm_strike": 25600,
            "pcr": 1.0,
            "call_wall_resistance": 25700,
            "put_wall_support": 25500,
            "is_simulated": False,
            "is_stale": False,
            "strikes": {
                25600: {
                    "CE": {"lastPrice": 140.0, "bidprice": 139.5, "askPrice": 140.5, "openInterest": 50000, "oich": 1234, "impliedVolatility": 15.4, "volume": 9876},
                    "PE": {"lastPrice": 145.0, "bidprice": 144.5, "askPrice": 145.5, "openInterest": 55000, "oich": -432, "impliedVolatility": 16.1, "volume": 8765},
                }
            },
        }
        # If DB commit fails, _last_snap_record_ts must NOT advance
        with patch.object(market_recorder, "market_db_session", side_effect=RuntimeError("disk full")):
            with self.assertRaises(RuntimeError):
                market_recorder.record_option_snapshot(snap, min_interval_sec=60.0)
        self.assertEqual(market_recorder._last_snap_record_ts, 0.0)

        # Normal commit stores oich, iv, volume and updates _last_snap_record_ts
        self.assertTrue(market_recorder.record_option_snapshot(snap, min_interval_sec=60.0))
        self.assertGreater(market_recorder._last_snap_record_ts, 0.0)

        with market_recorder.market_db_session() as conn:
            row = dict(conn.execute("SELECT * FROM option_strike_ticks LIMIT 1").fetchone())
            self.assertEqual(row["ce_oich"], 1234)
            self.assertEqual(row["pe_oich"], -432)
            self.assertAlmostEqual(row["ce_iv"], 15.4, places=1)
            self.assertEqual(row["ce_volume"], 9876)
            # Backdate snapshot timestamp to test pruning
            old_ts = time.time() - (20 * 86400.0)
            conn.execute("UPDATE option_snapshots SET ts = ?", (old_ts,))

        pruned = market_recorder.prune_old_market_data(keep_snapshot_days=14)
        self.assertEqual(pruned["deleted_snapshots"], 1)
        self.assertEqual(pruned["deleted_ticks"], 1)


class TestP2HardeningAndHygiene(IsolatedP0P2TestCase):
    def test_p2_1_sensitive_get_routes_require_auth(self):
        srv = webhook_server.ThreadingHTTPServer(("127.0.0.1", 0), webhook_server.WebhookHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            for ep in ("/dhan", "/fyers", "/trades", "/api/live_state", "/option_chain"):
                req_no_auth = urllib.request.Request(f"http://127.0.0.1:{port}{ep}", method="GET")
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_no_auth)
                self.assertEqual(ctx.exception.code, 401, f"{ep} should reject unauthenticated GET")
                ctx.exception.close()

                req_auth = urllib.request.Request(
                    f"http://127.0.0.1:{port}{ep}",
                    headers={"X-Iron-Secret": "test_secret_123"},
                    method="GET",
                )
                with urllib.request.urlopen(req_auth) as resp:
                    self.assertEqual(resp.status, 200, f"{ep} failed authenticated GET")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_p2_2_reset_wallet_acquires_engine_lock(self):
        srv = webhook_server.ThreadingHTTPServer(("127.0.0.1", 0), webhook_server.WebhookHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            lock_blocked = threading.Event()
            # Acquire engine.lock from main test thread and launch /reset_wallet in background
            paper_engine.engine.lock.acquire()
            completed = []

            def hit_reset():
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/reset_wallet",
                    data=b"{}",
                    headers={"Content-Type": "application/json", "X-Iron-Secret": "test_secret_123"},
                    method="POST",
                )
                lock_blocked.set()
                with urllib.request.urlopen(req) as resp:
                    completed.append(resp.status)

            t = threading.Thread(target=hit_reset)
            t.start()
            lock_blocked.wait(timeout=1.0)
            time.sleep(0.08)
            self.assertEqual(completed, [], "handle_reset_wallet must wait for paper_engine.engine.lock")
            paper_engine.engine.lock.release()
            t.join(timeout=2.0)
            self.assertEqual(completed, [200])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_p2_3_single_premium_lookup_and_dynamic_wallet_message(self):
        srv = webhook_server.ThreadingHTTPServer(("127.0.0.1", 0), webhook_server.WebhookHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            now_mkt = datetime(2026, 11, 30, 10, 30, tzinfo=config.IST_TIMEZONE)
            sample_prem = {
                "ltp": 200.0, "ask": 200.6, "bid": 199.4, "delta": 0.5,
                "strike": 25050, "expiry": "", "symbol": "NIFTY25050CE",
                "source": "chain", "is_simulated": False, "is_stale": False, "age_seconds": 0.0,
            }
            with patch("config.get_now_ist", return_value=now_mkt), \
                 patch("risk_manager.resolve_entry_premium", return_value=sample_prem) as spy_res:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/webhook",
                    data=json.dumps({"signal": "BUY_CE", "spot": 25050.0, "candle_range": 22.0}).encode(),
                    headers={"Content-Type": "application/json", "X-Iron-Secret": "test_secret_123"},
                    method="POST",
                )
                with urllib.request.urlopen(req) as resp:
                    self.assertEqual(resp.status, 200)
                self.assertEqual(spy_res.call_count, 1)

            paper_engine.engine.force_exit(exit_price=200.0, reason="CLEANUP")
            # Dynamic wallet amount in rejection string (not hardcoded ₹50K)
            ok, msg = risk_manager.validate_signal_armor({
                "signal": "BUY_CE", "spot": 25050.0, "entry_price": 2000.0, "is_test": True
            })
            self.assertFalse(ok)
            self.assertNotIn("50K", msg)
            self.assertIn("100,000", msg)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_p2_4_max_slippage_deferred_init_and_exit_friction(self):
        self.assertEqual(config.MAX_SLIPPAGE_POINTS, 15.0)
        with patch("database.get_active_trade", side_effect=AssertionError("Import/deferred init must not hit SQLite")):
            eng = paper_engine.PaperTradingEngine(defer_db_init=True)
            self.assertIsNone(eng.active_trade)

        with patch("option_chain_shield.get_option_quote_by_strike", return_value={"ltp": 210.0, "bid": 0.0, "is_simulated": False, "is_stale": False}):
            px = paper_engine.engine._resolve_option_exit_price({"symbol": "NIFTY25200CE", "entry_price": 200.0, "spot_price": 25200.0})
            self.assertEqual(px, round(210.0 - config.BID_ASK_FRICTION_POINTS, 2))

    def test_p2_5_env_wins_over_stale_db_and_no_fyers_pin(self):
        self.assertFalse(hasattr(config, "FYERS_PIN"))
        database.set_config("FYERS_ACCESS_TOKEN", "STALE_SQLITE_TOKEN_" + "z" * 20)
        with patch.dict(os.environ, {"FYERS_ACCESS_TOKEN": "FRESH_ENV_TOKEN_" + "a" * 20}):
            self.assertTrue(fyers_connector.get_current_token().startswith("FRESH_ENV_TOKEN_"))

    def test_p2_6_pooled_connections_and_no_50k_candle_cap(self):
        with market_recorder.market_db_session() as c1:
            id1 = id(c1)
        with market_recorder.market_db_session() as c2:
            id2 = id(c2)
        self.assertEqual(id1, id2, "market_db_session must reuse thread-local pooled SQLite connection")

        # Insert 50,005 synthetic bars cleanly in one executemany transaction -> must load all 50,005
        market_recorder.ensure_schema(self.mdb_path)
        rows = [
            ("NSE:NIFTY50-INDEX", "1", 1700000000 + i * 60, 25000.0, 25005.0, 24995.0, 25002.0, 10, "fyers")
            for i in range(50005)
        ]
        with market_recorder.market_db_session() as conn:
            conn.executemany(
                "INSERT INTO market_candles (symbol, resolution, ts, open, high, low, close, volume, source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
        loaded = market_recorder.load_candles("NSE:NIFTY50-INDEX", "1")
        self.assertEqual(len(loaded), 50005)

    def test_p2_7_scanner_suppresses_weekends(self):
        sat = datetime(2026, 11, 28, 11, 0, tzinfo=config.IST_TIMEZONE)
        sun = datetime(2026, 11, 29, 11, 0, tzinfo=config.IST_TIMEZONE)
        mon = datetime(2026, 11, 30, 11, 0, tzinfo=config.IST_TIMEZONE)
        self.assertFalse(native_scanner.NativeMarketScanner._is_scanner_active_window(sat))
        self.assertFalse(native_scanner.NativeMarketScanner._is_scanner_active_window(sun))
        self.assertTrue(native_scanner.NativeMarketScanner._is_scanner_active_window(mon))


if __name__ == "__main__":
    unittest.main(verbosity=2)
