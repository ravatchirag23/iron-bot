"""
Paper Trading Engine for Iron Bot
Simulates order fills, tracks active position, moves trailing SL, and manages exits.
100% Virtual Ledger (₹0 Real Money at Risk).
"""

import threading
import logging
import re
import sqlite3
import math
import os
from typing import Dict, Any, Optional
from datetime import datetime
import config
import database
import telegram_notifier

logger = logging.getLogger("IronBot.PaperEngine")


def _derive_milestone(trade: Optional[Dict[str, Any]]) -> int:
    """Reconstructs highest reached trailing milestone from DB trade state after restart."""
    if not trade:
        return 0
    entry = float(trade.get("entry_price") or 0.0)
    sl = float(trade.get("sl_price") or 0.0)
    if entry <= 0.0 or sl <= 0.0:
        return 0
    if str(trade.get("strategy") or "").upper() == "15M_BBKC_ADX16":
        init_sl = float(trade.get("initial_sl_price") or 0.0)
        sl_dist = max(5.0, round(entry - init_sl, 2)) if init_sl > 0.0 else 20.0
        if init_sl > 0.0 and sl >= round(entry + float(getattr(config, "SQUEEZE_RATCHET_STAGE1_LOCK_R", 0.4)) * sl_dist, 2) - 1e-6:
            return 2 if sl > round(entry + 1.0 * sl_dist, 2) else 1
        return 0
    soft_buffer = float(getattr(config, "SOFT_SL_BUFFER_POINTS", 6.0))
    if bool(trade.get("is_runner", 0)) and sl >= round(entry + 8.0, 2) - 1e-6:
        return 3
    if sl >= entry - 1e-6:
        return 2
    init_sl = float(trade.get("initial_sl_price") or 0.0)
    if sl >= round(entry - soft_buffer, 2) - 1e-6 and (init_sl <= 0.0 or sl > init_sl):
        return 1
    return 0


class PaperTradingEngine:
    def __init__(self, defer_db_init: bool = False):
        self.lock = threading.RLock()
        self.active_trade = None
        self.milestone_reached = 0
        self.initial_sl_dist = 0.0
        self.peak_price = 0.0
        self._state_loaded = False
        if not defer_db_init:
            self.sync_state()

    def _ensure_loaded(self):
        if not self._state_loaded:
            self.sync_state()

    def sync_state(self):
        with self.lock:
            prev_id = self.active_trade.get("id") if self.active_trade else None
            self.active_trade = database.get_active_trade()
            self._state_loaded = True
            if not self.active_trade:
                self.initial_sl_dist = 0.0
                self.milestone_reached = 0
                self.peak_price = 0.0
                return
            new_id = self.active_trade.get("id")
            if new_id != prev_id or self.initial_sl_dist <= 0.0:
                entry = float(self.active_trade.get("entry_price", 0.0))
                base_sl = float(self.active_trade.get("initial_sl_price") or self.active_trade.get("sl_price", 0.0))
                self.initial_sl_dist = max(5.0, abs(entry - base_sl))
            if new_id != prev_id or self.peak_price <= 0.0:
                entry = float(self.active_trade.get("entry_price", 0.0))
                self.peak_price = max(entry, float(self.active_trade.get("sl_price") or 0.0))
            if new_id != prev_id or self.milestone_reached == 0:
                self.milestone_reached = max(self.milestone_reached, _derive_milestone(self.active_trade))

    def _route_active_broker(self, action: str, trade_payload: Dict[str, Any], exit_reason: str = "") -> None:
        """
        Routes ONLY to the single configured ACTIVE_BROKER outside self.lock.
        Never executes network calls while holding paper_engine.engine.lock.
        """
        active_broker = str(getattr(config, "ACTIVE_BROKER", "NONE") or "NONE").strip().upper()
        if active_broker in ("", "NONE", "FYERS"):
            return

        if active_broker == "ANGEL":
            try:
                import angel_connector
                if action == "ENTRY":
                    entry_res = angel_connector.route_order_to_broker(trade_payload)
                    if entry_res.get("status") == "SUBMITTED":
                        angel_connector.place_sl_order(trade_payload)
                elif action == "EXIT":
                    angel_connector.route_exit_to_broker(trade_payload, exit_reason=exit_reason)
            except Exception as e:
                logger.warning(f"Angel broker {action} hook skipped safely: {e}")
        elif active_broker == "DHAN":
            try:
                import dhan_connector
                if action == "ENTRY":
                    entry_res = dhan_connector.route_order_to_broker(trade_payload)
                    if entry_res.get("routed"):
                        dhan_connector.place_sl_order(trade_payload)
                elif action == "EXIT":
                    dhan_connector.route_exit_to_broker(trade_payload, exit_reason=exit_reason)
            except Exception as e:
                logger.warning(f"Dhan broker {action} hook skipped safely: {e}")

    def process_entry(self, trade_params: Dict[str, Any], oi_advisory: str = "") -> int:
        """Executes a virtual trade entry atomically, then invokes broker & notifications outside lock."""
        with self.lock:
            entry_px = float(trade_params["entry_price"])
            init_sl = float(trade_params["sl_price"])
            trade_params["initial_sl_price"] = init_sl
            self.initial_sl_dist = max(5.0, abs(entry_px - init_sl))

            try:
                trade_id = database.record_trade_entry(trade_params)
            except sqlite3.IntegrityError as e:
                logger.warning(f"Blocked duplicate concurrent trade entry: {e}")
                self.sync_state()
                return -1

            self.active_trade = database.get_active_trade()
            self.milestone_reached = 0
            self.peak_price = entry_px
            self._state_loaded = True
            trade_params["trade_id"] = trade_id
            broker_payload = dict(trade_params)

        # Network broker gateway & Telegram calls run strictly OUTSIDE self.lock
        self._route_active_broker("ENTRY", broker_payload)

        telegram_notifier.notify_entry(
            symbol=broker_payload["symbol"],
            signal_type=broker_payload["signal_type"],
            entry_price=broker_payload["entry_price"],
            sl_price=broker_payload["sl_price"],
            target_price=broker_payload["target_price"],
            quantity=broker_payload["quantity"],
            oi_advisory=oi_advisory,
            is_runner=broker_payload.get("is_runner", False),
        )
        return trade_id

    def _check_and_lock_daily_limits(self, reason: str):
        """Locks the day only if max trades or max loss reached."""
        stats = database.get_today_stats()
        max_trades = getattr(config, "get_max_daily_trades", lambda: config.MAX_DAILY_TRADES)()
        max_loss = getattr(config, "get_max_daily_loss", lambda: config.MAX_DAILY_LOSS_RUPEES)()
        total_pnl = float(stats.get("total_pnl_rupees") or 0.0)
        if not math.isfinite(total_pnl):
            total_pnl = 0.0
        if (stats.get("trade_count") or 0) >= max_trades:
            database.lock_system_today(f"Max daily trades limit ({max_trades}) reached")
        elif total_pnl <= -max_loss:
            database.lock_system_today(f"Daily loss limit (-₹{max_loss}) hit")

    def update_tick(
        self,
        current_price: float,
        now_ist: Optional[datetime] = None,
        current_spot: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Processes price updates for the active trade.
        - UT Bot trades: Target Hit / Micro-SL / 45m stagnation / sequential trailing
        - D1 15M_BBKC_ADX16 trades: Capped Option SL + Pre-ratchet BB_MID spot SL + 1.4R/2.2R ratchet + 15:15 EOD
        """
        post_exit_event: Optional[Dict[str, Any]] = None
        post_trail_notices: list = []

        with self.lock:
            # Reject garbage, zero, negative, NaN, or Inf ticks (BUG-1 fix)
            try:
                current_price = float(current_price) if current_price is not None else float("nan")
            except (TypeError, ValueError):
                logger.warning(f"Rejected non-numeric tick price: {current_price}")
                return None
            if not math.isfinite(current_price) or current_price <= 0.0:
                logger.warning(f"Rejected invalid/zero tick price: {current_price}")
                return None

            self.sync_state()
            if not self.active_trade:
                return None

            trade = self.active_trade
            entry = float(trade["entry_price"])
            sl = float(trade["sl_price"])
            target = float(trade["target_price"])
            qty = int(trade["quantity"])
            symbol = trade["symbol"]
            trade_id = trade["id"]
            is_squeeze_d1 = (str(trade.get("strategy") or "UT_BOT").upper() == "15M_BBKC_ADX16")

            gain = round(current_price - entry, 2)
            now_ist = now_ist or config.get_now_ist()
            self.peak_price = max(float(getattr(self, "peak_price", 0.0) or entry), entry, current_price)

            # A. Mandatory 15:15 IST Square-Off (Gap #3: Expiry Zero Protection)
            if now_ist.time() >= config.AUTO_SQUARE_OFF_TIME:
                bid_exit = round(max(0.05, current_price - config.BID_ASK_FRICTION_POINTS), 2)
                pnl_pts = round(bid_exit - entry, 2)
                pnl_rupees = round(pnl_pts * qty, 2)
                database.record_trade_exit(trade_id, bid_exit, "15:15_PM_AUTO_SQUARE_OFF", pnl_pts, pnl_rupees)
                database.lock_system_today("15:15 PM Auto-Square-Off reached. Position closed safely!")
                post_exit_event = {
                    "trade": dict(trade),
                    "bid_exit": bid_exit,
                    "reason": "15:15_PM_AUTO_SQUARE_OFF",
                    "pnl_pts": pnl_pts,
                    "pnl_rupees": pnl_rupees,
                }
                self.active_trade = None
                self.initial_sl_dist = 0.0
                self.milestone_reached = 0
                self.peak_price = 0.0

            # D1 Strategy Exit & Ratchet Engine (no 45m stagnation cut & no fixed TP cap)
            if post_exit_event is None and is_squeeze_d1:
                init_sl = float(trade.get("initial_sl_price") or sl)
                sl_dist = max(5.0, round(entry - init_sl, 2))
                bb_mid_sl = trade.get("bb_mid_sl")

                # 1. Option SL / Ratchet SL hit
                if current_price <= sl:
                    max_slip = getattr(config, "MAX_SLIPPAGE_POINTS", 15.0)
                    clamped_price = max(sl - max_slip, current_price)
                    actual_exit = min(clamped_price, sl)
                    bid_exit = round(max(0.05, actual_exit - config.BID_ASK_FRICTION_POINTS), 2)
                    pnl_pts = round(bid_exit - entry, 2)
                    pnl_rupees = round(pnl_pts * qty, 2)
                    reason = "D1_RATCHET_TRAIL_SL" if self.milestone_reached >= 1 else "MICRO_SL_HIT"
                    database.record_trade_exit(trade_id, bid_exit, reason, pnl_pts, pnl_rupees)
                    self._check_and_lock_daily_limits(reason)
                    post_exit_event = {
                        "trade": dict(trade),
                        "bid_exit": bid_exit,
                        "reason": reason,
                        "pnl_pts": pnl_pts,
                        "pnl_rupees": pnl_rupees,
                    }
                    self.active_trade = None
                    self.initial_sl_dist = 0.0
                    self.milestone_reached = 0
                    self.peak_price = 0.0

                # 2. Pre-ratchet Spot BB_MID SL
                if post_exit_event is None and self.milestone_reached == 0 and bb_mid_sl is not None and current_spot is not None:
                    try:
                        spot_val = float(current_spot)
                        bb_mid_val = float(bb_mid_sl)
                        if math.isfinite(spot_val) and spot_val > 5000.0 and math.isfinite(bb_mid_val) and bb_mid_val > 5000.0:
                            sig_raw = str(trade.get("signal_type") or "").upper()
                            sym_base = str(symbol or "").split("(")[0].upper()
                            is_ce = not bool(re.search(r"\d+PE|(?:^|[^A-Z])(PE|PUT)(?:$|[^A-Z])", sig_raw or sym_base))
                            if (is_ce and spot_val <= bb_mid_val) or ((not is_ce) and spot_val >= bb_mid_val):
                                bid_exit = round(max(0.05, current_price - config.BID_ASK_FRICTION_POINTS), 2)
                                pnl_pts = round(bid_exit - entry, 2)
                                pnl_rupees = round(pnl_pts * qty, 2)
                                database.record_trade_exit(trade_id, bid_exit, "BB_MID_SPOT_SL", pnl_pts, pnl_rupees)
                                self._check_and_lock_daily_limits("BB_MID_SPOT_SL")
                                post_exit_event = {
                                    "trade": dict(trade),
                                    "bid_exit": bid_exit,
                                    "reason": "BB_MID_SPOT_SL",
                                    "pnl_pts": pnl_pts,
                                    "pnl_rupees": pnl_rupees,
                                }
                                self.active_trade = None
                                self.initial_sl_dist = 0.0
                                self.milestone_reached = 0
                                self.peak_price = 0.0
                    except (TypeError, ValueError):
                        pass

                # 3. 1.4R Lock (+0.4R) & 2.2R Continuous Ratchet (peak - 0.7R)
                if post_exit_event is None:
                    stage2_r = float(getattr(config, "SQUEEZE_RATCHET_STAGE2_R", 2.2))
                    trail_r = float(getattr(config, "SQUEEZE_RATCHET_TRAIL_R", 0.7))
                    stage1_r = float(getattr(config, "SQUEEZE_RATCHET_STAGE1_R", 1.4))
                    stage1_lock_r = float(getattr(config, "SQUEEZE_RATCHET_STAGE1_LOCK_R", 0.4))

                    if self.peak_price >= round(entry + stage2_r * sl_dist, 2):
                        new_sl = round(self.peak_price - trail_r * sl_dist, 2)
                        self.milestone_reached = max(self.milestone_reached, 2)
                        if new_sl > sl:
                            self._update_sl(trade_id, new_sl)
                            trade["sl_price"] = new_sl
                            sl = new_sl
                            locked_pts = round(sl - entry, 1)
                            post_trail_notices.append((
                                symbol,
                                f"🌊 D1 2.2R+ RATCHET: Trail SL raised to ₹{sl:.2f} (Locking {locked_pts:+.1f} pts)",
                                sl,
                                locked_pts * qty,
                            ))
                    elif current_price >= round(entry + stage1_r * sl_dist, 2) and self.milestone_reached < 1:
                        self.milestone_reached = 1
                        new_sl = round(entry + stage1_lock_r * sl_dist, 2)
                        if new_sl > sl:
                            self._update_sl(trade_id, new_sl)
                            trade["sl_price"] = new_sl
                            sl = new_sl
                            locked_pts = round(sl - entry, 1)
                            post_trail_notices.append((
                                symbol,
                                f"🔒 D1 +1.4R LOCK: SL moved to ₹{sl:.2f} (Guaranteed +{locked_pts:.1f} pts)",
                                sl,
                                locked_pts * qty,
                            ))

            # B. 45-Minute Stagnation Rule (Gap #2: Theta Decay Protection — legacy UT Bot only)
            if post_exit_event is None and not is_squeeze_d1:
                try:
                    entry_dt = datetime.strptime(trade["timestamp"], "%Y-%m-%d %H:%M:%S")
                    elapsed_mins = (now_ist.replace(tzinfo=None) - entry_dt).total_seconds() / 60.0
                    if elapsed_mins >= config.STAGNATION_TIMEOUT_MINUTES and gain < config.STAGNATION_MIN_GAIN_POINTS:
                        bid_exit = round(current_price - config.BID_ASK_FRICTION_POINTS, 2)
                        pnl_pts = round(bid_exit - entry, 2)
                        pnl_rupees = round(pnl_pts * qty, 2)
                        database.record_trade_exit(trade_id, bid_exit, "45MIN_THETA_STAGNATION_EXIT", pnl_pts, pnl_rupees)
                        self._check_and_lock_daily_limits("45MIN_THETA_STAGNATION_EXIT")
                        post_exit_event = {
                            "trade": dict(trade),
                            "bid_exit": bid_exit,
                            "reason": "45MIN_THETA_STAGNATION_EXIT",
                            "pnl_pts": pnl_pts,
                            "pnl_rupees": pnl_rupees,
                        }
                        self.active_trade = None
                        self.initial_sl_dist = 0.0
                        self.milestone_reached = 0
                except Exception:
                    pass

            if post_exit_event is None and not is_squeeze_d1:
                # 1. Target Hit & Runner Trailing Extension (supports multi-step gap ratchets)
                is_runner = bool(trade.get("is_runner", 0))
                universal_trailing = getattr(config, "get_enable_universal_trailing", lambda: getattr(config, "ENABLE_UNIVERSAL_TRAILING", False))()

                if current_price >= target:
                    if is_runner or universal_trailing:
                        first_old_target = target
                        steps = 0
                        while current_price >= target and steps < 20:
                            new_target = round(target + 10.0, 2)
                            new_sl = round(max(sl, target - 3.0), 2)
                            sl = new_sl
                            target = new_target
                            steps += 1
                        self._update_target(trade_id, target)
                        self._update_sl(trade_id, sl)
                        if not is_runner and universal_trailing:
                            with database.db_session() as conn:
                                cursor = conn.cursor()
                                cursor.execute("UPDATE trades SET is_runner = 1 WHERE id = ?", (trade_id,))
                            trade["is_runner"] = 1
                            is_runner = True
                        trade["target_price"] = target
                        trade["sl_price"] = sl
                        self.milestone_reached = max(self.milestone_reached, 3)
                        locked_pts = round(sl - entry, 1)
                        prefix = "🚀 UNIVERSAL TRAIL" if universal_trailing and steps == 1 else "🚀 RUNNER EXTENSION"
                        tag = f"{prefix}: Hit ₹{first_old_target:.2f}! Trailing Target extended to ₹{target:.2f} (SL locked @ ₹{sl:.2f} | +{locked_pts} pts profit)"
                        post_trail_notices.append((symbol, tag, sl, locked_pts * qty))
                    else:
                        # Fixed Target Exit (Hit & Run for Normal/Chop days)
                        bid_exit = round(target - config.BID_ASK_FRICTION_POINTS, 2)
                        pnl_pts = round(bid_exit - entry, 2)
                        pnl_rupees = round(pnl_pts * qty, 2)
                        database.record_trade_exit(trade_id, bid_exit, "TARGET_HIT", pnl_pts, pnl_rupees)
                        self._check_and_lock_daily_limits("TARGET_HIT")
                        post_exit_event = {
                            "trade": dict(trade),
                            "bid_exit": bid_exit,
                            "reason": "TARGET_HIT",
                            "pnl_pts": pnl_pts,
                            "pnl_rupees": pnl_rupees,
                        }
                        self.active_trade = None
                        self.initial_sl_dist = 0.0
                        self.milestone_reached = 0

                # 2. Stop-Loss Hit (Realistic Gap-Through Fill: clamped to realistic market slippage)
                if post_exit_event is None and current_price <= sl:
                    max_slip = getattr(config, "MAX_SLIPPAGE_POINTS", 15.0)
                    clamped_price = max(sl - max_slip, current_price)
                    if current_price < (sl - max_slip):
                        logger.warning(
                            f"SL gap slippage clamped for {symbol}: tick ₹{current_price:.2f} -> ₹{clamped_price:.2f} (SL=₹{sl:.2f}, max_slip={max_slip})"
                        )
                    actual_exit = min(clamped_price, sl)
                    bid_exit = round(actual_exit - config.BID_ASK_FRICTION_POINTS, 2)
                    pnl_pts = round(bid_exit - entry, 2)
                    pnl_rupees = round(pnl_pts * qty, 2)
                    if sl > entry:
                        reason = "RUNNER_TRAILING_HIT" if is_runner else "TRAILING_SL_HIT"
                    elif sl >= entry - 1e-6:
                        reason = "COST_LOCK_SL_HIT"
                    elif self.milestone_reached >= 1 and sl > (entry - 10.0):
                        reason = "SOFT_BUFFER_SL_HIT"
                    else:
                        reason = "MICRO_SL_HIT"
                    database.record_trade_exit(trade_id, bid_exit, reason, pnl_pts, pnl_rupees)
                    self._check_and_lock_daily_limits(reason)
                    post_exit_event = {
                        "trade": dict(trade),
                        "bid_exit": bid_exit,
                        "reason": reason,
                        "pnl_pts": pnl_pts,
                        "pnl_rupees": pnl_rupees,
                    }
                    self.active_trade = None
                    self.initial_sl_dist = 0.0
                    self.milestone_reached = 0

                # 3. Sequential Non-Starving Trailing Protection (Milestones 1 -> 2 -> 3 -> 4)
                if post_exit_event is None:
                    soft_trigger = getattr(config, "SOFT_SL_TRIGGER_POINTS", 7.5)
                    soft_buffer = getattr(config, "SOFT_SL_BUFFER_POINTS", 6.0)
                    cost_trigger = getattr(config, "COST_LOCK_TRIGGER_POINTS", 11.0)

                    # Milestone 1: Soft Risk Buffer (At +7.5 pts gain -> Tighten SL to Entry - 6.0 pts)
                    if gain >= soft_trigger and self.milestone_reached < 1:
                        self.milestone_reached = 1
                        new_sl = round(entry - soft_buffer, 2)
                        if gain < cost_trigger and new_sl > sl:
                            self._update_sl(trade_id, new_sl)
                            trade["sl_price"] = new_sl
                            sl = new_sl
                            tag = f"🛡️ SOFT RISK BUFFER: +{gain:.1f} pts gain! SL moved to ₹{new_sl:.2f} (Risk slashed 60%, 6 pt breathing room preserved)"
                            post_trail_notices.append((symbol, tag, new_sl, 0.0))

                    # Milestone 2: True Cost Lock (At +11.0 pts gain -> Move SL to Cost)
                    if gain >= cost_trigger and self.milestone_reached < 2:
                        self.milestone_reached = 2
                        new_sl = entry
                        if new_sl > sl and not (is_runner and gain >= 18.0):
                            self._update_sl(trade_id, new_sl)
                            trade["sl_price"] = new_sl
                            sl = new_sl
                            tag = f"+{gain:.1f} pts (Cost Lock - Runner Active)" if is_runner else f"🔒 COST LOCK: +{gain:.1f} pts gain! SL locked at ₹{new_sl:.2f} (Risk-Free Ride)"
                            post_trail_notices.append((symbol, tag, new_sl, 0.0))

                    # Milestone 3: Profit Lock for Confluence Trend Runners (At +18 pts -> Lock +8 pts)
                    if is_runner and gain >= 18.0 and self.milestone_reached < 3:
                        self.milestone_reached = 3
                        locked_pts = 8.0
                        new_sl = round(entry + locked_pts, 2)
                        if new_sl > sl:
                            self._update_sl(trade_id, new_sl)
                            trade["sl_price"] = new_sl
                            sl = new_sl
                            tag = f"🏃 RUNNER: Giant Momentum! Locked +{locked_pts} pts profit @ ₹{new_sl:.2f}"
                            post_trail_notices.append((symbol, tag, new_sl, locked_pts * qty))

                    # Milestone 4+: Ratchet Trailing for Mega Trend Runners (Gain >= 20.0 pts)
                    if is_runner and gain >= 20.0:
                        offset = getattr(config, "RUNNER_TRAIL_OFFSET_POINTS", 10.0)
                        dynamic_sl = round(current_price - offset, 2)
                        if dynamic_sl > (sl + 2.0):  # Step up whenever price moves 2+ pts higher
                            self._update_sl(trade_id, dynamic_sl)
                            trade["sl_price"] = dynamic_sl
                            sl = dynamic_sl
                            locked_gain = round(dynamic_sl - entry, 1)
                            post_trail_notices.append((
                                symbol,
                                f"🌊 RUNNER SURFING: +{gain:.1f} pts! Trailing SL raised to ₹{dynamic_sl:.2f} (Locking +{locked_gain} pts)",
                                dynamic_sl,
                                locked_gain * qty,
                            ))

        # Execute external broker exit & Telegram calls strictly OUTSIDE self.lock
        for sym, tag, sl_val, locked_cash in post_trail_notices:
            telegram_notifier.notify_trailing_update(sym, tag, sl_val, locked_cash)

        if post_exit_event is not None:
            self._route_active_broker("EXIT", post_exit_event["trade"], exit_reason=post_exit_event["reason"])
            telegram_notifier.notify_exit(
                post_exit_event["trade"]["symbol"],
                post_exit_event["bid_exit"],
                post_exit_event["reason"],
                post_exit_event["pnl_pts"],
                post_exit_event["pnl_rupees"],
            )
            return {"status": "CLOSED", "reason": post_exit_event["reason"], "pnl_rupees": post_exit_event["pnl_rupees"]}

        return {"status": "ACTIVE", "current_price": current_price, "sl": sl, "gain": gain}

    def _update_sl(self, trade_id: int, new_sl: float):
        with database.db_session() as conn:
            cursor = conn.cursor()
            cursor.execute("UPDATE trades SET sl_price = ? WHERE id = ?", (new_sl, trade_id))

    def _update_target(self, trade_id: int, new_target: float):
        with database.db_session() as conn:
            cursor = conn.cursor()
            cursor.execute("UPDATE trades SET target_price = ? WHERE id = ?", (new_target, trade_id))

    def _resolve_option_exit_price(self, trade: Dict[str, Any], fallback_spot: Optional[float] = None) -> float:
        """
        Anti-Corruption Guardrail:
        Resolves the true Option Premium exit price if a caller accidentally passed a Spot index (> 5000).
        Uses live option quote or delta-adjusted estimate to protect ledger integrity.
        """
        symbol = trade.get("symbol", "")
        entry = float(trade.get("entry_price", 200.0))
        entry_spot = float(trade.get("spot_price") or 25050.0)
        if not math.isfinite(entry_spot):
            entry_spot = 25050.0
        if fallback_spot is not None and math.isfinite(float(fallback_spot)) and float(fallback_spot) > 5000.0:
            current_spot = float(fallback_spot)
        else:
            current_spot = entry_spot
        is_call = not bool(re.search(r"\d+PE|(?:^|[^A-Z])(PE|PUT)(?:$|[^A-Z])", symbol.upper()))
        
        # Extract held strike
        strike_match = re.search(r'NIFTY(\d+)', symbol)
        held_strike = int(strike_match.group(1)) if strike_match else round(current_spot / 50.0) * 50
        
        try:
            import option_chain_shield
            quote = option_chain_shield.get_option_quote_by_strike(held_strike, is_call, spot_price=current_spot)
            is_test_mode = os.environ.get("IRON_BOT_TEST_MODE") == "1"
            quote_invalid = (not is_test_mode) and (
                bool(quote.get("is_simulated", False)) or bool(quote.get("is_stale", False)) or bool(quote.get("error"))
            )
            bid_val = float(quote.get("bid") or 0.0)
            ltp_val = float(quote.get("ltp") or 0.0)
            if not quote_invalid:
                if math.isfinite(bid_val) and bid_val > 0.0:
                    return round(bid_val, 2)
                if math.isfinite(ltp_val) and ltp_val > 0.0:
                    return round(max(0.05, ltp_val - float(getattr(config, "BID_ASK_FRICTION_POINTS", 0.6))), 2)
        except Exception as e:
            logger.debug(f"Option exit quote fallback triggered for {symbol}: {e}")
            
        # Delta-adjusted fallback estimate (0.50 delta for ATM)
        delta = 0.50 if is_call else -0.50
        spot_chg = current_spot - entry_spot
        est = round(max(1.0, entry + (delta * spot_chg) - config.BID_ASK_FRICTION_POINTS), 2)
        return est if math.isfinite(est) else round(max(1.0, entry), 2)

    def force_exit(
        self,
        exit_price: Optional[float] = None,
        reason: str = "MANUAL_EXIT",
        current_spot: Optional[float] = None,
        apply_friction: bool = False,
    ) -> Dict[str, Any]:
        """Force exits active trade with automatic spot-vs-option sanity validation."""
        # Validate inputs and fetch option quote OUTSIDE self.lock when no valid explicit exit_price was given
        valid_exit: Optional[float] = None
        if exit_price is not None:
            try:
                cand = float(exit_price)
                if math.isfinite(cand) and 0.0 < cand <= 5000.0:
                    valid_exit = cand
            except (TypeError, ValueError):
                valid_exit = None

        safe_spot: Optional[float] = None
        if current_spot is not None:
            try:
                cs = float(current_spot)
                if math.isfinite(cs) and cs > 0.0:
                    safe_spot = cs
            except (TypeError, ValueError):
                safe_spot = None

        resolved_quote_px: Optional[float] = None
        if valid_exit is None:
            with self.lock:
                self.sync_state()
                trade_snap = dict(self.active_trade) if self.active_trade else None
            if not trade_snap:
                return {"status": "NO_ACTIVE_TRADE"}
            fallback_spot = safe_spot if safe_spot is not None else (
                float(exit_price) if (exit_price is not None and isinstance(exit_price, (int, float)) and math.isfinite(float(exit_price))) else None
            )
            resolved_quote_px = self._resolve_option_exit_price(trade_snap, fallback_spot=fallback_spot)

        with self.lock:
            self.sync_state()
            if not self.active_trade:
                return {"status": "NO_ACTIVE_TRADE"}

            trade = self.active_trade
            entry = float(trade["entry_price"])
            qty = int(trade["quantity"])

            if valid_exit is not None:
                px = valid_exit - float(getattr(config, "BID_ASK_FRICTION_POINTS", 0.6)) if apply_friction else valid_exit
                final_exit = round(max(0.05, px), 2)
            elif resolved_quote_px is not None:
                final_exit = round(resolved_quote_px, 2)
            else:
                final_exit = round(self._resolve_option_exit_price(trade, fallback_spot=safe_spot), 2)

            pnl_pts = round(final_exit - entry, 2)
            pnl_rupees = round(pnl_pts * qty, 2)

            database.record_trade_exit(trade["id"], final_exit, reason, pnl_pts, pnl_rupees)
            self._check_and_lock_daily_limits(reason)
            trade_copy = dict(trade)
            self.active_trade = None
            self.initial_sl_dist = 0.0
            self.milestone_reached = 0

        self._route_active_broker("EXIT", trade_copy, exit_reason=reason)
        telegram_notifier.notify_exit(trade_copy["symbol"], final_exit, reason, pnl_pts, pnl_rupees)
        return {"status": "CLOSED", "reason": reason, "pnl_rupees": pnl_rupees}

# Global singleton engine (deferred DB init prevents SQLite queries during module import)
engine = PaperTradingEngine(defer_db_init=True)
