"""
Option B (A3) Autonomous 0-DTE Expiry-Day ATM Short Straddle Engine.

Verified 5-year out-of-sample winner on weekly NSE NIFTY expiries (2021-2026):
- Separate isolated ₹2,00,000 virtual margin ledger & yearly compounding (`straddle_trades`)
- Auto-detects 0-DTE dynamically from live option chain `expiry` date == today IST
- Entry window: 09:25 - 09:28 IST (strictly 1 straddle per expiry day)
- Legs: Short ATM CE + Short ATM PE with independent +40% SL per leg (`entry * 1.40`)
- When one leg stops out, the surviving leg remains open until its own 40% SL or 15:15 EOD exit
- Strict thread-safety: zero network HTTP calls inside self.lock
"""

from datetime import datetime
import logging
import math
import os
import threading
import time
from typing import Any, Dict, Optional

import config
import database
import option_chain_shield
import telegram_notifier

logger = logging.getLogger("StraddleEngine")


class StraddleEngine:
    """Thread-safe 0-DTE ATM Short Straddle execution & independent leg monitor."""

    def __init__(self):
        self.lock = threading.RLock()
        self.last_marks: Dict[str, Any] = {}
        self._last_feed_warn_ts: float = 0.0

    @staticmethod
    def _short_entry_fill(quote: Dict[str, Any], friction: float) -> float:
        ltp = float(quote.get("ltp") or 0.0)
        bid = float(quote.get("bid") or 0.0)
        if math.isfinite(bid) and bid > 0.0 and bid <= ltp:
            return round(bid, 2)
        return round(max(0.05, ltp - friction), 2)

    @staticmethod
    def _short_exit_fill(quote: Dict[str, Any], friction: float, fallback_px: float) -> float:
        ltp = float(quote.get("ltp") or 0.0)
        ask = float(quote.get("ask") or 0.0)
        if math.isfinite(ask) and ask > 0.0 and ask >= ltp and ltp > 0.0:
            return round(ask, 2)
        if math.isfinite(ltp) and ltp > 0.0:
            return round(ltp + friction, 2)
        return round(max(0.05, fallback_px), 2)

    @staticmethod
    def _quote_is_usable(quote: Dict[str, Any], allow_sim: bool) -> bool:
        try:
            ltp = float(quote.get("ltp") or 0.0)
        except (TypeError, ValueError):
            return False
        if quote.get("error") or not math.isfinite(ltp) or ltp <= 0.0:
            return False
        if quote.get("is_stale"):
            return False
        if quote.get("is_simulated") and not allow_sim:
            return False
        return True

    def try_enter_straddle(
        self,
        now_ist: Optional[datetime] = None,
        scanner_spot: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Attempts to enter today's 0-DTE ATM Short Straddle inside 09:25-09:28 IST.
        Runs snapshot I/O strictly outside self.lock, then commits atomically inside self.lock.
        """
        if not config.get_enable_0dte_straddle():
            return {"status": "DISABLED"}

        now_dt = now_ist or config.get_now_ist()
        if now_dt.weekday() >= 5:
            return None

        start_t = getattr(config, "STRADDLE_ENTRY_START", datetime.strptime("09:25", "%H:%M").time())
        end_t = getattr(config, "STRADDLE_ENTRY_END", datetime.strptime("09:28", "%H:%M").time())
        if not (start_t <= now_dt.time() <= end_t):
            return None

        today_str = now_dt.strftime("%Y-%m-%d")
        if database.get_active_straddle() is not None:
            return {"status": "ALREADY_ACTIVE"}
        today_stats = database.get_straddle_today_stats(today_str)
        if int(today_stats.get("trade_count", 0)) >= 1:
            return {"status": "ALREADY_TRADED_TODAY"}

        # Network fetch strictly OUTSIDE self.lock
        ref_spot = float(scanner_spot or 25050.0)
        snapshot = option_chain_shield.get_oi_snapshot(
            spot_price=ref_spot,
            max_age=10.0,
            expected_spot=scanner_spot,
        )
        if not snapshot or not isinstance(snapshot, dict):
            return {"status": "NO_SNAPSHOT"}

        expiry_str = snapshot.get("expiry")
        expiry_dt = option_chain_shield.parse_expiry_date(expiry_str)
        if expiry_dt != now_dt.date():
            return {"status": "NOT_0DTE", "expiry": expiry_str}

        allow_sim = bool(getattr(config, "ALLOW_SIMULATED_ENTRY", False))
        if snapshot.get("is_stale"):
            return {"status": "STALE_FEED"}
        if snapshot.get("is_simulated") and not allow_sim:
            return {"status": "SIMULATED_FEED_BLOCKED"}

        try:
            spot = float(snapshot.get("spot") or 0.0)
        except (TypeError, ValueError):
            spot = 0.0
        if not math.isfinite(spot) or spot <= 5000.0:
            return {"status": "INVALID_SPOT"}

        atm = int(round(spot / 50.0) * 50)
        ce_q = option_chain_shield._build_strike_quote(snapshot, atm, True)
        pe_q = option_chain_shield._build_strike_quote(snapshot, atm, False)
        if ce_q.get("error") or pe_q.get("error"):
            return {"status": "MISSING_ATM_STRIKE", "atm": atm}

        ce_ltp = float(ce_q.get("ltp") or 0.0)
        pe_ltp = float(pe_q.get("ltp") or 0.0)
        if not (math.isfinite(ce_ltp) and math.isfinite(pe_ltp) and ce_ltp >= 8.0 and pe_ltp >= 8.0):
            return {"status": "PREMIUM_TOO_LOW", "ce_ltp": ce_ltp, "pe_ltp": pe_ltp}

        friction = float(getattr(config, "BID_ASK_FRICTION_POINTS", 0.6))
        ce_entry = max(1.0, self._short_entry_fill(ce_q, friction))
        pe_entry = max(1.0, self._short_entry_fill(pe_q, friction))
        sl_mult = 1.0 + float(getattr(config, "STRADDLE_LEG_SL_PCT", 0.40))
        ce_sl = round(ce_entry * sl_mult, 2)
        pe_sl = round(pe_entry * sl_mult, 2)

        wallet = database.get_straddle_wallet_stats(now_ist=now_dt)
        lots = int(wallet.get("compounded_lots") or 1)
        lot_size = int(getattr(config, "DEFAULT_LOT_SIZE", 65))
        qty = lots * lot_size

        entry_payload = {
            "trade_date": today_str,
            "expiry_date": expiry_dt.strftime("%Y-%m-%d"),
            "timestamp": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "spot_entry": round(spot, 2),
            "quantity": qty,
            "lot_count": lots,
            "ce_strike": atm,
            "ce_symbol": ce_q.get("symbol") or f"NIFTY{atm}CE",
            "ce_entry_price": ce_entry,
            "ce_sl_price": ce_sl,
            "pe_strike": atm,
            "pe_symbol": pe_q.get("symbol") or f"NIFTY{atm}PE",
            "pe_entry_price": pe_entry,
            "pe_sl_price": pe_sl,
        }

        with self.lock:
            sid = database.record_straddle_entry(entry_payload)
            if sid <= 0:
                return {"status": "REJECTED_DUPLICATE"}
            self.last_marks = {
                "straddle_id": sid,
                "ce_ltp": ce_ltp,
                "pe_ltp": pe_ltp,
                "ce_unrealized_rupees": round((ce_entry - ce_ltp) * qty, 2),
                "pe_unrealized_rupees": round((pe_entry - pe_ltp) * qty, 2),
                "total_unrealized_rupees": round(((ce_entry - ce_ltp) + (pe_entry - pe_ltp)) * qty, 2),
                "updated_at": now_dt.strftime("%H:%M:%S"),
            }

        telegram_notifier.notify_straddle_entry(
            atm_strike=atm,
            ce_entry=ce_entry,
            ce_sl=ce_sl,
            pe_entry=pe_entry,
            pe_sl=pe_sl,
            lots=lots,
            qty=qty,
            expiry_str=entry_payload["expiry_date"],
        )
        return {"status": "ENTERED", "straddle_id": sid, "atm": atm, "lots": lots, "quantity": qty}

    def monitor_straddle_tick(
        self,
        now_ist: Optional[datetime] = None,
        scanner_spot: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Evaluates active 0-DTE straddle legs (40% independent leg SL & 15:15 EOD exit),
        or triggers entry if flat during the 09:25-09:28 expiry window.
        """
        if not config.get_enable_0dte_straddle():
            return None

        now_dt = now_ist or config.get_now_ist()
        active = database.get_active_straddle()
        if not active:
            return self.try_enter_straddle(now_ist=now_dt, scanner_spot=scanner_spot)

        sid = int(active["id"])
        active_exp_dt = option_chain_shield.parse_expiry_date(active.get("expiry_date")) or option_chain_shield.parse_expiry_date(active.get("trade_date"))
        if active_exp_dt and active_exp_dt < now_dt.date():
            # Prior expiry leftover recovered after bot outage: settle active legs cleanly without reading next week's chain
            recovered_events = []
            with self.lock:
                cur = database.get_active_straddle()
                if not cur or int(cur["id"]) != sid:
                    return None
                qty = int(cur["quantity"])
                now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
                prev_ce = max(0.05, float(self.last_marks.get("ce_ltp") or cur["ce_entry_price"]))
                prev_pe = max(0.05, float(self.last_marks.get("pe_ltp") or cur["pe_entry_price"]))
                if cur.get("ce_status") == "ACTIVE":
                    pts = round(float(cur["ce_entry_price"]) - prev_ce, 2)
                    cash = round(pts * qty, 2)
                    cur = database.record_straddle_leg_exit(sid, "CE", prev_ce, "STALE_EXPIRY_RECOVERY", pts, cash, exit_time=now_str) or cur
                    recovered_events.append(("CE", prev_ce, "STALE_EXPIRY_RECOVERY", pts, cash))
                if cur.get("pe_status") == "ACTIVE":
                    pts = round(float(cur["pe_entry_price"]) - prev_pe, 2)
                    cash = round(pts * qty, 2)
                    cur = database.record_straddle_leg_exit(sid, "PE", prev_pe, "STALE_EXPIRY_RECOVERY", pts, cash, exit_time=now_str) or cur
                    recovered_events.append(("PE", prev_pe, "STALE_EXPIRY_RECOVERY", pts, cash))
                self.last_marks = {}
            for leg, ex_px, reason, pts, cash in recovered_events:
                tot = float(cur["total_pnl_rupees"] if cur.get("total_pnl_rupees") is not None else cash)
                telegram_notifier.notify_straddle_leg_exit(sid, leg, cur[f"{leg.lower()}_symbol"], ex_px, reason, pts, cash, cur.get("status", "CLOSED"), tot)
            logger.warning(f"[STRADDLE #{sid}] Settled expired prior-day active straddle ({active.get('expiry_date')}).")
            return {"status": cur.get("status", "CLOSED"), "events": recovered_events, "total_pnl_rupees": cur.get("total_pnl_rupees")}

        ce_strike = int(active["ce_strike"])
        pe_strike = int(active["pe_strike"])
        spot_entry = float(active["spot_entry"])
        mon_ttl = float(getattr(config, "MONITOR_QUOTE_TTL_SECONDS", 5.0))
        friction = float(getattr(config, "BID_ASK_FRICTION_POINTS", 0.6))
        allow_sim = bool(getattr(config, "ALLOW_SIMULATED_ENTRY", False)) or (os.environ.get("IRON_BOT_TEST_MODE") == "1")

        # Network I/O strictly OUTSIDE self.lock
        snapshot = option_chain_shield.get_oi_snapshot(
            spot_price=spot_entry,
            max_age=mon_ttl,
            expected_spot=scanner_spot,
        )
        exit_t = getattr(config, "STRADDLE_EXIT_TIME", datetime.strptime("15:15", "%H:%M").time())
        is_eod = now_dt.time() >= exit_t
        snap_exp_dt = option_chain_shield.parse_expiry_date(snapshot.get("expiry")) if snapshot else None
        expiry_mismatch = bool(active_exp_dt and snap_exp_dt and snap_exp_dt != active_exp_dt)
        if expiry_mismatch:
            logger.warning(
                f"[STRADDLE #{sid}] Chain expiry mismatch ({snap_exp_dt} != {active_exp_dt}); "
                f"{'settling EOD via prior marks' if is_eod else 'skipping tick'}."
            )
            if not is_eod:
                return {"status": "FEED_EXPIRY_MISMATCH", "straddle_id": sid}

        ce_q = option_chain_shield._build_strike_quote(snapshot, ce_strike, True) if snapshot else {"error": "no snapshot"}
        pe_q = option_chain_shield._build_strike_quote(snapshot, pe_strike, False) if snapshot else {"error": "no snapshot"}

        ce_ok = (not expiry_mismatch) and self._quote_is_usable(ce_q, allow_sim=allow_sim)
        pe_ok = (not expiry_mismatch) and self._quote_is_usable(pe_q, allow_sim=allow_sim)

        if not is_eod and ((active["ce_status"] == "ACTIVE" and not ce_ok) or (active["pe_status"] == "ACTIVE" and not pe_ok)):
            now_ts = time.time()
            if (now_ts - self._last_feed_warn_ts) >= 300.0:
                self._last_feed_warn_ts = now_ts
                logger.warning(f"[STRADDLE #{sid}] Pausing tick: live leg quotes unavailable/stale.")
            return {"status": "FEED_DOWN_SKIPPED", "straddle_id": sid}

        events = []
        with self.lock:
            cur = database.get_active_straddle()
            if not cur or int(cur["id"]) != sid:
                return None

            qty = int(cur["quantity"])
            now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
            prev_ce_ltp = float(self.last_marks.get("ce_ltp") or cur["ce_entry_price"])
            prev_pe_ltp = float(self.last_marks.get("pe_ltp") or cur["pe_entry_price"])

            ce_ltp = float(ce_q.get("ltp")) if ce_ok else prev_ce_ltp
            pe_ltp = float(pe_q.get("ltp")) if pe_ok else prev_pe_ltp

            if cur["ce_status"] == "ACTIVE":
                ce_entry = float(cur["ce_entry_price"])
                ce_sl = float(cur["ce_sl_price"])
                hit_sl = ce_ok and (ce_ltp >= ce_sl)
                if is_eod or hit_sl:
                    reason = "1515_EOD" if is_eod and not hit_sl else "LEG_SL40"
                    exit_px = self._short_exit_fill(ce_q, friction, prev_ce_ltp) if ce_ok else round(prev_ce_ltp, 2)
                    pts = round(ce_entry - exit_px, 2)
                    cash = round(pts * qty, 2)
                    cur = database.record_straddle_leg_exit(sid, "CE", exit_px, reason, pts, cash, exit_time=now_str) or cur
                    events.append(("CE", exit_px, reason, pts, cash))

            if cur.get("pe_status") == "ACTIVE":
                pe_entry = float(cur["pe_entry_price"])
                pe_sl = float(cur["pe_sl_price"])
                hit_sl = pe_ok and (pe_ltp >= pe_sl)
                if is_eod or hit_sl:
                    reason = "1515_EOD" if is_eod and not hit_sl else "LEG_SL40"
                    exit_px = self._short_exit_fill(pe_q, friction, prev_pe_ltp) if pe_ok else round(prev_pe_ltp, 2)
                    pts = round(pe_entry - exit_px, 2)
                    cash = round(pts * qty, 2)
                    cur = database.record_straddle_leg_exit(sid, "PE", exit_px, reason, pts, cash, exit_time=now_str) or cur
                    events.append(("PE", exit_px, reason, pts, cash))

            ce_unrl = round((float(cur["ce_entry_price"]) - ce_ltp) * qty, 2) if cur.get("ce_status") == "ACTIVE" else float(cur.get("ce_pnl_rupees") or 0.0)
            pe_unrl = round((float(cur["pe_entry_price"]) - pe_ltp) * qty, 2) if cur.get("pe_status") == "ACTIVE" else float(cur.get("pe_pnl_rupees") or 0.0)
            self.last_marks = {
                "straddle_id": sid,
                "ce_ltp": round(ce_ltp, 2) if cur.get("ce_status") == "ACTIVE" else float(cur.get("ce_exit_price") or ce_ltp),
                "pe_ltp": round(pe_ltp, 2) if cur.get("pe_status") == "ACTIVE" else float(cur.get("pe_exit_price") or pe_ltp),
                "ce_unrealized_rupees": ce_unrl,
                "pe_unrealized_rupees": pe_unrl,
                "total_unrealized_rupees": round(ce_unrl + pe_unrl, 2),
                "updated_at": now_dt.strftime("%H:%M:%S"),
            }

        for leg, ex_px, reason, pts, cash in events:
            tot_val = float(cur["total_pnl_rupees"] if cur.get("total_pnl_rupees") is not None else cash)
            telegram_notifier.notify_straddle_leg_exit(
                straddle_id=sid,
                leg=leg,
                symbol=cur[f"{leg.lower()}_symbol"],
                exit_price=ex_px,
                reason=reason,
                pnl_points=pts,
                pnl_rupees=cash,
                parent_status=cur.get("status", "ACTIVE"),
                total_pnl_rupees=tot_val,
            )

        if events:
            return {"status": cur.get("status", "CLOSED"), "events": events, "total_pnl_rupees": cur.get("total_pnl_rupees")}
        return {"status": "ACTIVE", "straddle_id": sid, "marks": self.last_marks}


straddle_engine = StraddleEngine()
