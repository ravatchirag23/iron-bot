"""
Comprehensive Unit & Integration Tests for Dual-Sleeve Paper Architecture:
- Option A (D1): 15M BB-KC Squeeze Release + MACD + ADX < 16 + ITM 0.70 Delta + Ratchet + Yearly Compounding
- Option B (A3): 0-DTE ATM Short Straddle @ 09:25 IST + Independent 40% Leg SL + Isolated 2L Ledger
"""

from datetime import datetime, timedelta
import importlib
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ["IRON_BOT_TEST_MODE"] = "1"
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import config
import dashboard
import database
import native_scanner
import option_chain_shield
import paper_engine
import risk_manager
import squeeze_scanner
import straddle_engine
import webhook_server


def _build_squeeze_bars(bullish: bool = True, adx_coiled: bool = True):
    """Generates deterministic 50-bar 15m OHLC candles ending in a clean BB-KC squeeze release."""
    base_dt = datetime(2026, 11, 27, 9, 15, tzinfo=config.IST_TIMEZONE)
    bars = []
    # First 45 bars tight flat range -> builds Squeeze ON & low ADX
    for i in range(46):
        bar_dt = base_dt + timedelta(minutes=15 * i)
        # Keep inside trading hours cleanly
        bar_ts = int(bar_dt.timestamp())
        osc = (0.8 if (i % 2 == 0) else -0.8) if adx_coiled else (i * 18.0)
        mid = 25000.0 + osc
        bars.append({
            "time": bar_ts,
            "open": round(mid - 2.0, 2),
            "high": round(mid + (4.0 if adx_coiled else 25.0), 2),
            "low": round(mid - (4.0 if adx_coiled else 2.0), 2),
            "close": round(mid, 2),
        })

    # Tight coil for bars 25..48 before release bar at 49 (during market hours on 2026-11-30 10:15 close)
    rel_open_dt = datetime(2026, 11, 30, 10, 0, tzinfo=config.IST_TIMEZONE)
    for j in range(4):
        idx = 46 + j
        ts = int((rel_open_dt - timedelta(minutes=15 * (3 - j))).timestamp())
        if j < 3:
            c = 25000.0 + (0.5 if bullish else -0.5)
            bars.append({"time": ts, "open": 25000.0, "high": 25004.0, "low": 24996.0, "close": c})
        else:
            # Final expansion breakout out of Keltner/BB envelope on 10:00-10:15 bar
            move = 95.0 if bullish else -95.0
            c = 25000.0 + move
            bars.append({
                "time": ts,
                "open": 25000.0,
                "high": max(25005.0, c + 5.0),
                "low": min(24995.0, c - 5.0),
                "close": c,
            })
    return bars


class IsolatedDualSleeveTestCase(unittest.TestCase):
    def setUp(self):
        self._prev_db_env = os.environ.get("IRON_BOT_DB_PATH")
        fd, self.db_path = tempfile.mkstemp(prefix="iron_dual_", suffix=".db")
        os.close(fd)
        os.environ["IRON_BOT_DB_PATH"] = self.db_path
        config.WEBHOOK_SECRET = "test_secret_dual"
        database.init_db()
        database.init_campaign_wallet(initial_capital=100000.0, start_date="2026-11-30")
        database.reset_straddle_wallet(initial_capital=200000.0, start_date="2026-11-30")
        squeeze_scanner.squeeze_scanner.last_candle_time = 0
        paper_engine.engine.sync_state()

    def tearDown(self):
        if self._prev_db_env is None:
            os.environ.pop("IRON_BOT_DB_PATH", None)
        else:
            os.environ["IRON_BOT_DB_PATH"] = self._prev_db_env
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.db_path + suffix)
            except OSError:
                pass


class TestOptionASqueezeD1(IsolatedDualSleeveTestCase):
    def test_insufficient_bars_returns_none(self):
        bars = _build_squeeze_bars(bullish=True)[:20]
        pos, spot, sig = squeeze_scanner.squeeze_scanner.evaluate_15m_squeeze(bars, now_ts=bars[-1]["time"] + 910)
        self.assertIsNone(sig)
        self.assertEqual(pos, 0)

    def test_squeeze_release_bullish_and_bearish_signals(self):
        bars_bull = _build_squeeze_bars(bullish=True, adx_coiled=True)
        sq = squeeze_scanner.SqueezeScanner()
        ind = squeeze_scanner.compute_squeeze_indicators(bars_bull)
        self.assertTrue(ind["squeeze_on"][-2], "Prev closed bar must be inside BB-KC squeeze")
        self.assertFalse(ind["squeeze_on"][-1], "Breakout bar must release squeeze")

        pos, spot, sig = sq.evaluate_15m_squeeze(bars_bull, now_ts=bars_bull[-1]["time"] + 910)
        self.assertIsNotNone(sig)
        self.assertEqual(sig["signal"], "BUY_CE")
        self.assertEqual(sig["strategy"], "15M_BBKC_ADX16")
        self.assertAlmostEqual(sig["target_delta"], 0.70, places=2)
        self.assertLess(sig["adx"], 16.0)
        self.assertGreater(sig["spot"], sig["bb_mid"])

        # Same bar deduplicates cleanly
        _, _, sig_dup = sq.evaluate_15m_squeeze(bars_bull, now_ts=bars_bull[-1]["time"] + 910)
        self.assertIsNone(sig_dup)

        bars_bear = _build_squeeze_bars(bullish=False, adx_coiled=True)
        sq2 = squeeze_scanner.SqueezeScanner()
        _, _, sig_pe = sq2.evaluate_15m_squeeze(bars_bear, now_ts=bars_bear[-1]["time"] + 910)
        self.assertIsNotNone(sig_pe)
        self.assertEqual(sig_pe["signal"], "BUY_PE")
        self.assertLess(sig_pe["spot"], sig_pe["bb_mid"])

    def test_adx_above_16_blocks_squeeze_signal(self):
        bars = _build_squeeze_bars(bullish=True, adx_coiled=True)
        sq = squeeze_scanner.SqueezeScanner()
        ind_hot = squeeze_scanner.compute_squeeze_indicators(bars)
        ind_hot["adx14"][-1] = 24.5
        with patch.object(squeeze_scanner, "compute_squeeze_indicators", return_value=ind_hot):
            _, _, sig = sq.evaluate_15m_squeeze(bars, now_ts=bars[-1]["time"] + 910)
        self.assertIsNone(sig)

    def test_option_chain_by_delta_picks_itm_070(self):
        fake_snap = {
            "spot": 25000.0,
            "expiry": "30-11-2026",
            "pcr": 1.12,
            "call_wall_resistance": 25200,
            "put_wall_support": 24800,
            "is_simulated": False,
            "is_stale": False,
            "age_seconds": 1.0,
            "strikes": {
                24800: {"CE": {"lastPrice": 310.0, "askPrice": 310.6, "bidprice": 309.4, "delta": 0.79}, "PE": {"lastPrice": 40.0, "delta": -0.21}},
                24900: {"CE": {"lastPrice": 235.0, "askPrice": 235.6, "bidprice": 234.4, "delta": 0.71}, "PE": {"lastPrice": 62.0, "delta": -0.29}},
                25000: {"CE": {"lastPrice": 160.0, "askPrice": 160.6, "bidprice": 159.4, "delta": 0.52}, "PE": {"lastPrice": 155.0, "delta": -0.48}},
                25100: {"CE": {"lastPrice": 98.0, "askPrice": 98.6, "bidprice": 97.4, "delta": 0.34}, "PE": {"lastPrice": 225.0, "askPrice": 225.6, "bidprice": 224.4, "delta": -0.69}},
            },
        }
        with patch.object(option_chain_shield, "get_oi_snapshot", return_value=fake_snap):
            ce_q = option_chain_shield.get_option_quote_by_delta(25000.0, True, target_delta=0.70)
            pe_q = option_chain_shield.get_option_quote_by_delta(25000.0, False, target_delta=0.70)
        self.assertEqual(ce_q["strike"], 24900)
        self.assertAlmostEqual(ce_q["delta"], 0.71, places=2)
        self.assertEqual(pe_q["strike"], 25100)
        self.assertAlmostEqual(abs(pe_q["delta"]), 0.69, places=2)

    def test_risk_armor_compounding_and_margin_clamp(self):
        # Mock time during midday 12:15 (UT Bot would block chop, D1 allows squeeze + 2 lots @ 50k/lot)
        midday_dt = datetime(2026, 11, 30, 12, 15, tzinfo=config.IST_TIMEZONE)
        sig = {
            "signal": "BUY_CE",
            "strategy": "15M_BBKC_ADX16",
            "target_delta": 0.70,
            "min_option_premium": 25.0,
            "max_option_premium": 800.0,
            "spot": 25080.0,
            "candle_range": 14.0,
            "atr": 30.0,
            "adx": 13.5,
            "bb_mid": 25010.0,
        }
        cheap_quote = {
            "ltp": 300.0, "ask": 300.6, "bid": 299.4, "delta": 0.71,
            "strike": 24950, "expiry": "30-11-2026", "symbol": "NIFTY24950CE",
            "source": "chain", "is_simulated": False, "is_stale": False, "age_seconds": 1.0,
        }
        resolved_out = {}
        with patch("config.get_now_ist", return_value=midday_dt), \
             patch.object(option_chain_shield, "get_option_quote_by_delta", return_value=cheap_quote):
            ok, reason = risk_manager.validate_signal_armor(sig, out_resolved=resolved_out)
            self.assertTrue(ok, reason)
            params = risk_manager.calculate_trade_parameters(sig, resolved_premium=resolved_out)
        # 100k wallet / 50k per lot = 2 lots (130 qty), 130 * 300.6 = 39,078 <= 50,000 margin cap!
        self.assertEqual(params["quantity"], 130)
        self.assertEqual(params["strategy"], "15M_BBKC_ADX16")
        self.assertEqual(params["bb_mid_sl"], 25010.0)
        # sl_points = max(12, min(35, 0.70 * 30.0)) = 21.0 pts
        self.assertAlmostEqual(params["entry_price"] - params["sl_price"], 21.0, places=2)

        # Expensive 550 ITM premium: 2 lots would be 71,500 > 50,000 cap -> cleanly clamps to 1 lot (65 qty)
        exp_quote = dict(cheap_quote, ltp=550.0, ask=550.6, bid=549.4)
        resolved_out2 = {}
        with patch("config.get_now_ist", return_value=midday_dt), \
             patch.object(option_chain_shield, "get_option_quote_by_delta", return_value=exp_quote):
            ok2, reason2 = risk_manager.validate_signal_armor(sig, out_resolved=resolved_out2)
            self.assertTrue(ok2, reason2)
            params2 = risk_manager.calculate_trade_parameters(sig, resolved_premium=resolved_out2)
        self.assertEqual(params2["quantity"], 65)

    def test_yearly_compounding_step_up(self):
        y2026 = datetime(2026, 6, 1, 10, 0, tzinfo=config.IST_TIMEZONE)
        y2027 = datetime(2027, 1, 2, 10, 0, tzinfo=config.IST_TIMEZONE)
        c1 = database.get_compounded_lots("option_a", 100000.0, 50000.0, now_ist=y2026)
        self.assertEqual(c1["lots"], 2)
        # Mid-year equity spike to 175k keeps 2026 at 2 lots
        c1_mid = database.get_compounded_lots("option_a", 175000.0, 50000.0, now_ist=y2026)
        self.assertEqual(c1_mid["lots"], 2)
        # Jan 2027 rollover steps up to 3 lots!
        c2 = database.get_compounded_lots("option_a", 175000.0, 50000.0, now_ist=y2027)
        self.assertEqual(c2["lots"], 3)
        c_disabled = database.get_compounded_lots("option_a", 300000.0, 50000.0, now_ist=y2027, enable_compounding=False)
        self.assertEqual(c_disabled["lots"], 1)

    def test_december_pe_bb_mid_sl_direction_and_stale_bar_guard(self):
        # Regression: 'DECEMBER' contains 'CE', must NOT invert BUY_PE BB_MID spot stop direction!
        entry_dt = datetime(2026, 12, 24, 10, 15, tzinfo=config.IST_TIMEZONE)
        with patch("config.get_now_ist", return_value=entry_dt):
            tid = paper_engine.engine.process_entry({
                "signal_type": "BUY_PE",
                "symbol": "NIFTY25200PE (24 DECEMBER)",
                "spot_price": 24950.0,
                "entry_price": 250.0,
                "sl_price": 225.0,
                "target_price": 305.0,
                "quantity": 65,
                "strategy": "15M_BBKC_ADX16",
                "bb_mid_sl": 25020.0,
            })
        self.assertGreater(tid, 0)
        # Spot moving DOWN to 24900 is profitable for PE -> must stay ACTIVE (not trigger false CE stop!)
        res_ok = paper_engine.engine.update_tick(270.0, now_ist=entry_dt, current_spot=24900.0)
        self.assertEqual(res_ok["status"], "ACTIVE")
        # Spot rising UP >= 25020 -> stops PE out with BB_MID_SPOT_SL
        res_sl = paper_engine.engine.update_tick(240.0, now_ist=entry_dt, current_spot=25025.0)
        self.assertEqual(res_sl["status"], "CLOSED")
        self.assertEqual(res_sl["reason"], "BB_MID_SPOT_SL")

        # Stale / holiday bar from previous day must be rejected even if bar close HH:MM in 09:30-14:15
        bars = _build_squeeze_bars(bullish=True, adx_coiled=True)
        next_day_ts = bars[-1]["time"] + 86400 + 910
        sq = squeeze_scanner.SqueezeScanner()
        _, _, sig_stale = sq.evaluate_15m_squeeze(bars, now_ts=next_day_ts)
        self.assertIsNone(sig_stale)

        # Missing deltas on relay snapshot must fall back to ITM ±100 (not ATM)
        no_delta_snap = {
            "spot": 25000.0, "expiry": "30-11-2026", "is_simulated": False, "is_stale": False, "age_seconds": 1.0,
            "strikes": {
                24900: {"CE": {"lastPrice": 235.0, "askPrice": 235.6, "bidprice": 234.4}, "PE": {"lastPrice": 62.0}},
                25000: {"CE": {"lastPrice": 160.0, "askPrice": 160.6, "bidprice": 159.4}, "PE": {"lastPrice": 155.0}},
                25100: {"CE": {"lastPrice": 98.0}, "PE": {"lastPrice": 225.0, "askPrice": 225.6, "bidprice": 224.4}},
            },
        }
        with patch.object(option_chain_shield, "get_oi_snapshot", return_value=no_delta_snap):
            q_ce = option_chain_shield.get_option_quote_by_delta(25000.0, True, target_delta=0.70)
            q_pe = option_chain_shield.get_option_quote_by_delta(25000.0, False, target_delta=0.70)
        self.assertEqual(q_ce["strike"], 24900)
        self.assertEqual(q_pe["strike"], 25100)

    def test_d1_ratchet_trailing_and_bb_mid_sl(self):
        entry_dt = datetime(2026, 11, 30, 10, 15, tzinfo=config.IST_TIMEZONE)
        with patch("config.get_now_ist", return_value=entry_dt):
            tid = paper_engine.engine.process_entry({
                "signal_type": "BUY_CE",
                "symbol": "NIFTY24900CE",
                "spot_price": 25090.0,
                "entry_price": 250.0,
                "sl_price": 230.0,       # sl_dist = 20.0
                "target_price": 294.0,   # 2.2R arm level (must NOT cap exit!)
                "quantity": 130,
                "is_runner": True,
                "strategy": "15M_BBKC_ADX16",
                "bb_mid_sl": 25010.0,
            })
        self.assertGreater(tid, 0)

        # 60 minutes later flat (251.0): UT Bot would trigger 45m stagnation, D1 MUST hold!
        t_stag = datetime(2026, 11, 30, 11, 20, tzinfo=config.IST_TIMEZONE)
        res_hold = paper_engine.engine.update_tick(251.0, now_ist=t_stag, current_spot=25080.0)
        self.assertEqual(res_hold["status"], "ACTIVE")

        # Stage 1: +1.4R = 250 + 28 = 278.0 -> locks +0.4R = 258.0
        res_s1 = paper_engine.engine.update_tick(279.0, now_ist=t_stag, current_spot=25120.0)
        self.assertEqual(res_s1["status"], "ACTIVE")
        self.assertAlmostEqual(res_s1["sl"], 258.0, places=2)

        # Stage 2: +2.5R = 300.0 (past target_price 294.0!) -> stays ACTIVE and trails 300 - 0.7*20 = 286.0
        res_s2 = paper_engine.engine.update_tick(300.0, now_ist=t_stag, current_spot=25160.0)
        self.assertEqual(res_s2["status"], "ACTIVE")
        self.assertAlmostEqual(res_s2["sl"], 286.0, places=2)

        # Even if spot touches old bb_mid_sl after ratchet locked profits, ratchet protects runner until trail SL hits!
        res_post_ratchet = paper_engine.engine.update_tick(290.0, now_ist=t_stag, current_spot=25005.0)
        self.assertEqual(res_post_ratchet["status"], "ACTIVE")

        # Pullback hits 285.0 <= 286.0 -> closes cleanly with D1_RATCHET_TRAIL_SL
        res_exit = paper_engine.engine.update_tick(285.0, now_ist=t_stag, current_spot=25000.0)
        self.assertEqual(res_exit["status"], "CLOSED")
        self.assertEqual(res_exit["reason"], "D1_RATCHET_TRAIL_SL")

        # Fresh D1 trade: pre-ratchet spot <= bb_mid_sl exits immediately on BB_MID_SPOT_SL
        with patch("config.get_now_ist", return_value=entry_dt):
            tid2 = paper_engine.engine.process_entry({
                "signal_type": "BUY_CE",
                "symbol": "NIFTY24900CE",
                "spot_price": 25090.0,
                "entry_price": 250.0,
                "sl_price": 230.0,
                "target_price": 294.0,
                "quantity": 65,
                "is_runner": True,
                "strategy": "15M_BBKC_ADX16",
                "bb_mid_sl": 25010.0,
            })
        self.assertGreater(tid2, 0)
        res_bb = paper_engine.engine.update_tick(248.0, now_ist=t_stag, current_spot=25009.0)
        self.assertEqual(res_bb["status"], "CLOSED")
        self.assertEqual(res_bb["reason"], "BB_MID_SPOT_SL")

    def test_native_scanner_executes_d1_end_to_end(self):
        bars = _build_squeeze_bars(bullish=True, adx_coiled=True)
        now_ts = bars[-1]["time"] + 910
        mkt_dt = datetime.fromtimestamp(now_ts, tz=config.IST_TIMEZONE)
        fake_quote = {
            "ltp": 240.0, "ask": 240.6, "bid": 239.4, "delta": 0.71,
            "strike": 24950, "expiry": "30-11-2026", "symbol": "NIFTY24950CE",
            "pcr": 1.15, "call_wall": 25300, "put_wall": 24800,
            "is_simulated": False, "is_stale": False, "age_seconds": 1.0,
        }
        fake_snap = {
            "spot": bars[-1]["close"], "atm_strike": 25100, "expiry": "30-11-2026",
            "pcr": 1.15, "call_wall_resistance": 25300, "put_wall_support": 24800,
            "is_simulated": False, "is_stale": False, "age_seconds": 1.0,
            "strikes": {24950: {"CE": {"lastPrice": 240.0, "askPrice": 240.6, "bidprice": 239.4, "delta": 0.71}, "PE": {"lastPrice": 50.0, "delta": -0.29}}},
        }
        sc = native_scanner.NativeMarketScanner()
        with patch("config.get_now_ist", return_value=mkt_dt), \
             patch("time.time", return_value=float(now_ts)), \
             patch.object(squeeze_scanner.squeeze_scanner, "fetch_intraday_candles_15m", return_value=bars), \
             patch.object(option_chain_shield, "get_oi_snapshot", return_value=fake_snap), \
             patch.object(option_chain_shield, "get_option_quote_by_delta", return_value=fake_quote):
            sc.scan_and_execute_cycle()

        active = database.get_active_trade()
        self.assertIsNotNone(active)
        self.assertEqual(active["strategy"], "15M_BBKC_ADX16")
        self.assertEqual(active["quantity"], 130)
        self.assertIsNotNone(active["bb_mid_sl"])


class TestOptionB0DTEStraddle(IsolatedDualSleeveTestCase):
    def _make_chain_snap(self, expiry_str: str, spot: float, ce_ltp: float, pe_ltp: float, ce_ask=None, pe_ask=None, strike_override: int = None):
        atm = int(strike_override if strike_override is not None else round(spot / 50.0) * 50)
        return {
            "spot": spot,
            "atm_strike": int(round(spot / 50.0) * 50),
            "expiry": expiry_str,
            "pcr": 1.0,
            "is_simulated": False,
            "is_stale": False,
            "age_seconds": 1.0,
            "strikes": {
                atm: {
                    "CE": {
                        "lastPrice": ce_ltp,
                        "askPrice": ce_ask if ce_ask is not None else round(ce_ltp + 0.6, 2),
                        "bidprice": round(max(0.05, ce_ltp - 0.6), 2),
                    },
                    "PE": {
                        "lastPrice": pe_ltp,
                        "askPrice": pe_ask if pe_ask is not None else round(pe_ltp + 0.6, 2),
                        "bidprice": round(max(0.05, pe_ltp - 0.6), 2),
                    },
                }
            },
        }

    def test_expiry_guard_window_independent_40_leg_sl_and_wallet_isolation(self):
        eng = straddle_engine.StraddleEngine()
        # Same day is expiry day 2026-11-30
        dt_early = datetime(2026, 11, 30, 9, 24, tzinfo=config.IST_TIMEZONE)
        dt_entry = datetime(2026, 11, 30, 9, 25, tzinfo=config.IST_TIMEZONE)
        dt_late = datetime(2026, 11, 30, 10, 30, tzinfo=config.IST_TIMEZONE)
        dt_eod = datetime(2026, 11, 30, 15, 15, tzinfo=config.IST_TIMEZONE)

        # 1. Wrong expiry date (non 0-DTE) rejected even at 09:25
        wrong_exp = self._make_chain_snap("03-12-2026", 25000.0, 100.6, 100.6)
        with patch.object(option_chain_shield, "get_oi_snapshot", return_value=wrong_exp):
            r_early = eng.monitor_straddle_tick(now_ist=dt_early)
            self.assertIsNone(r_early)
            r_not_0dte = eng.monitor_straddle_tick(now_ist=dt_entry)
            self.assertEqual(r_not_0dte["status"], "NOT_0DTE")

        # 2. Valid 0-DTE expiry 30-11-2026 at 09:25 enters both legs (entry fills = bid 100.0 -> 40% SL = 140.0)
        exp_snap = self._make_chain_snap("30-11-2026", 25000.0, 100.6, 100.6)
        with patch.object(option_chain_shield, "get_oi_snapshot", return_value=exp_snap):
            r_in = eng.monitor_straddle_tick(now_ist=dt_entry)
        self.assertEqual(r_in["status"], "ENTERED")
        self.assertEqual(r_in["lots"], 1)
        self.assertEqual(r_in["quantity"], 65)

        # Also verify Option A can concurrently run on its OWN isolated table without index collision!
        with patch("config.get_now_ist", return_value=dt_entry):
            opt_a_id = paper_engine.engine.process_entry({
                "signal_type": "BUY_CE",
                "symbol": "NIFTY24900CE",
                "spot_price": 25000.0,
                "entry_price": 250.0,
                "sl_price": 230.0,
                "target_price": 294.0,
                "quantity": 65,
                "strategy": "15M_BBKC_ADX16",
            })
        self.assertGreater(opt_a_id, 0)
        self.assertIsNotNone(database.get_active_straddle())
        self.assertIsNotNone(database.get_active_trade())

        # 3. CE surges to 145.0 (>= 140.0 SL), PE decays to 55.0 -> ONLY CE exits with LEG_SL40, PE stays ACTIVE!
        ce_sl_snap = self._make_chain_snap("30-11-2026", 25150.0, 145.0, 55.0, ce_ask=145.6, strike_override=25000)
        with patch.object(option_chain_shield, "get_oi_snapshot", return_value=ce_sl_snap):
            r_ce = eng.monitor_straddle_tick(now_ist=dt_late)
        self.assertEqual(r_ce["status"], "ACTIVE")
        self.assertEqual(len(r_ce["events"]), 1)
        self.assertEqual(r_ce["events"][0][0], "CE")
        self.assertEqual(r_ce["events"][0][2], "LEG_SL40")

        active_after_ce = database.get_active_straddle()
        self.assertEqual(active_after_ce["ce_status"], "CLOSED")
        self.assertEqual(active_after_ce["pe_status"], "ACTIVE")

        # 4. EOD 15:15 closes remaining PE leg at 5.0 (ask 5.6) -> +94.4 pts profit on PE!
        eod_snap = self._make_chain_snap("30-11-2026", 25180.0, 160.0, 5.0, pe_ask=5.6, strike_override=25000)
        with patch.object(option_chain_shield, "get_oi_snapshot", return_value=eod_snap):
            r_eod = eng.monitor_straddle_tick(now_ist=dt_eod)
        self.assertEqual(r_eod["status"], "CLOSED")
        self.assertIsNone(database.get_active_straddle())

        # Verify isolated Option B wallet updated (+(100-145.6)*65 + (100-5.6)*65 = +48.8*65 = +3172.0 INR)
        sw = database.get_straddle_wallet_stats(now_ist=dt_entry)
        self.assertAlmostEqual(sw["realized_pnl"], 3172.0, places=2)
        self.assertAlmostEqual(sw["current_balance"], 203172.0, places=2)

        # Verify idempotency: second attempt same day cannot re-enter
        with patch.object(option_chain_shield, "get_oi_snapshot", return_value=exp_snap):
            r_dup = eng.monitor_straddle_tick(now_ist=dt_entry)
        self.assertEqual(r_dup["status"], "ALREADY_TRADED_TODAY")

    def test_dashboard_state_and_health_expose_both_sleeves(self):
        state = dashboard.get_live_dashboard_state()
        self.assertIn("strategy_mode", state)
        self.assertIn("straddle_sleeve", state)
        self.assertEqual(state["straddle_sleeve"]["wallet"]["initial_capital"], 200000.0)
        health = webhook_server.get_health()
        self.assertIn("strategy_mode", health)
        self.assertIn("straddle_enabled", health)
        self.assertTrue(health["paper_mode"])
        self.assertFalse(health["allow_live_orders"])

    def test_stale_prior_day_straddle_recovery_and_reset_isolation(self):
        # Insert an unclosed prior-day straddle from 2026-11-26 on next trading day 2026-11-30
        database.record_straddle_entry({
            "trade_date": "2026-11-26",
            "expiry_date": "2026-11-26",
            "timestamp": "2026-11-26 09:25:00",
            "spot_entry": 25000.0,
            "quantity": 65,
            "lot_count": 1,
            "ce_strike": 25000,
            "ce_symbol": "NIFTY25000CE",
            "ce_entry_price": 100.0,
            "ce_sl_price": 140.0,
            "pe_strike": 25000,
            "pe_symbol": "NIFTY25000PE",
            "pe_entry_price": 100.0,
            "pe_sl_price": 140.0,
        })
        eng = straddle_engine.StraddleEngine()
        next_morning = datetime(2026, 11, 30, 9, 20, tzinfo=config.IST_TIMEZONE)
        rec_res = eng.monitor_straddle_tick(now_ist=next_morning)
        self.assertEqual(rec_res["status"], "CLOSED")
        self.assertEqual(rec_res["events"][0][2], "STALE_EXPIRY_RECOVERY")
        self.assertIsNone(database.get_active_straddle())

        # Reset straddle wallet on 2026-11-30 -> excludes prior-day closed P&L via straddle_start_date
        with patch("config.get_today_ist", return_value="2026-11-30"):
            database.reset_straddle_wallet(initial_capital=200000.0)
        sw = database.get_straddle_wallet_stats(now_ist=next_morning)
        self.assertEqual(sw["total_trades"], 0)
        self.assertEqual(sw["current_balance"], 200000.0)

    def test_eod_expiry_roll_settles_via_prior_marks_not_next_week_quotes(self):
        eng = straddle_engine.StraddleEngine()
        dt_entry = datetime(2026, 11, 30, 9, 25, tzinfo=config.IST_TIMEZONE)
        dt_eod = datetime(2026, 11, 30, 15, 15, tzinfo=config.IST_TIMEZONE)
        exp_snap = self._make_chain_snap("30-11-2026", 25000.0, 100.6, 100.6)
        with patch.object(option_chain_shield, "get_oi_snapshot", return_value=exp_snap):
            r_in = eng.monitor_straddle_tick(now_ist=dt_entry)
        self.assertEqual(r_in["status"], "ENTERED")

        # Update marks mid-day to decayed 0-DTE profits (1.0 / 2.0)
        mid_snap = self._make_chain_snap("30-11-2026", 25005.0, 1.0, 2.0, ce_ask=1.6, pe_ask=2.6)
        with patch.object(option_chain_shield, "get_oi_snapshot", return_value=mid_snap):
            r_mid = eng.monitor_straddle_tick(now_ist=datetime(2026, 11, 30, 14, 55, tzinfo=config.IST_TIMEZONE))
        self.assertEqual(r_mid["status"], "ACTIVE")

        # At 15:15 EOD, feed rolls to next week's 07-12-2026 expiry with high premiums (180 / 170)
        rolled_snap = self._make_chain_snap("07-12-2026", 25005.0, 180.0, 170.0, ce_ask=180.6, pe_ask=170.6)
        with patch.object(option_chain_shield, "get_oi_snapshot", return_value=rolled_snap):
            r_eod = eng.monitor_straddle_tick(now_ist=dt_eod)
        self.assertEqual(r_eod["status"], "CLOSED")
        self.assertEqual([ev[2] for ev in r_eod["events"]], ["1515_EOD", "1515_EOD"])
        self.assertAlmostEqual(r_eod["total_pnl_rupees"], ((100.0 - 1.0) + (100.0 - 2.0)) * 65.0, places=2)


if __name__ == "__main__":
    unittest.main()
