"""
Risk Manager & 13 Iron Armor Rules Engine
Validates every incoming webhook before any order can be processed.
"""

from datetime import datetime, time
from typing import Tuple, Dict, Any, Optional
import logging
import math
import os
import re
import config
import database

logger = logging.getLogger("IronBot.RiskManager")

_PUT_RE = re.compile(r"(?:^|[^A-Z])(PE|PUT|SHORT)(?:$|[^A-Z])", re.IGNORECASE)
_CALL_RE = re.compile(r"(?:^|[^A-Z])(CE|CALL|LONG|BUY)(?:$|[^A-Z])", re.IGNORECASE)


class PremiumUnavailableError(RuntimeError):
    """Raised when live option premium cannot be resolved reliably."""


def _is_put_signal(raw_signal: str) -> bool:
    return bool(_PUT_RE.search(str(raw_signal or "").upper()))


def _is_call_signal(raw_signal: str) -> bool:
    s = str(raw_signal or "").upper()
    return (not _is_put_signal(s)) and bool(_CALL_RE.search(s))


def get_atm_strike(spot_price: float, is_call: bool) -> int:
    """Rounds Nifty spot to nearest 50-strike ATM."""
    base_strike = round(spot_price / 50.0) * 50
    return int(base_strike)


def resolve_entry_premium(signal_data: Dict[str, Any]) -> Dict[str, Any]:
    """
    Resolves entry premium, ask/bid, delta, strike, expiry from explicit signal price
    or live NSE option chain. Refuses simulated/stale quotes in production unless allowed.
    """
    spot = float(signal_data.get("spot") or 25050.0)
    raw_signal = str(signal_data.get("signal") or signal_data.get("signal_type") or "BUY_CE")
    is_call = not _is_put_signal(raw_signal)
    atm_strike = get_atm_strike(spot, is_call)
    friction = float(getattr(config, "BID_ASK_FRICTION_POINTS", 0.6))

    explicit_price = signal_data.get("entry_price")
    if explicit_price is not None and float(explicit_price) > 0.0:
        ltp = float(explicit_price)
        ask = round(ltp + friction, 2)
        bid = round(max(0.05, ltp - friction), 2)
        return {
            "ltp": ltp,
            "ask": ask,
            "bid": bid,
            "delta": 0.50 if is_call else -0.50,
            "strike": atm_strike,
            "expiry": "",
            "symbol": f"NIFTY{atm_strike}{'CE' if is_call else 'PE'}",
            "source": "signal",
            "is_simulated": False,
            "is_stale": False,
            "age_seconds": 0.0,
        }

    import option_chain_shield
    max_age = float(getattr(config, "MAX_QUOTE_AGE_SECONDS", 20.0))
    cross_spot = float(spot) if math.isfinite(spot) and spot > 0.0 else None
    target_delta = signal_data.get("target_delta")
    if target_delta is not None and hasattr(option_chain_shield, "get_option_quote_by_delta"):
        try:
            min_prem = float(signal_data.get("min_option_premium") or getattr(config, "SQUEEZE_MIN_OPTION_PREMIUM", 25.0))
            max_prem = float(signal_data.get("max_option_premium") or getattr(config, "SQUEEZE_MAX_OPTION_PREMIUM", 800.0))
            quote = option_chain_shield.get_option_quote_by_delta(
                spot,
                is_call,
                target_delta=float(target_delta),
                max_age=max_age,
                expected_spot=cross_spot,
                min_premium=min_prem,
                max_premium=max_prem,
            )
        except TypeError:
            quote = option_chain_shield.get_real_option_quote(spot, is_call, max_age=max_age, expected_spot=cross_spot)
    else:
        try:
            quote = option_chain_shield.get_real_option_quote(spot, is_call, max_age=max_age, expected_spot=cross_spot)
        except TypeError:
            try:
                quote = option_chain_shield.get_real_option_quote(spot, is_call, max_age=max_age)
            except TypeError:
                quote = option_chain_shield.get_real_option_quote(spot, is_call)
    if not quote:
        raise PremiumUnavailableError("Empty response from option_chain_shield")

    allow_sim = (
        os.environ.get("IRON_BOT_TEST_MODE") == "1"
        or bool(signal_data.get("is_test", False))
        or bool(getattr(config, "ALLOW_SIMULATED_ENTRY", False))
    )
    if bool(quote.get("is_simulated", False)) and not allow_sim:
        raise PremiumUnavailableError("Simulated fallback active; live NSE option chain unavailable")

    if bool(quote.get("is_stale", False)) and not allow_sim:
        age_s = float(quote.get("age_seconds", 0.0))
        raise PremiumUnavailableError(f"Live option quote stale ({age_s:.1f}s > {max_age:.0f}s)")

    ltp = float(quote.get("ltp") or 0.0)
    if ltp <= 0.0:
        raise PremiumUnavailableError(f"Non-positive option LTP ({ltp}) for {quote.get('symbol')}")

    ask = float(quote.get("ask") or 0.0)
    if ask <= 0.0:
        ask = round(ltp + friction, 2)
    bid = float(quote.get("bid") or 0.0)
    if bid <= 0.0:
        bid = round(max(0.05, ltp - friction), 2)

    strike = int(quote.get("strike") or atm_strike)
    expiry = str(quote.get("expiry") or "")
    symbol = f"NIFTY{strike}{'CE' if is_call else 'PE'}" + (f" ({expiry})" if expiry else "")
    return {
        "ltp": ltp,
        "ask": ask,
        "bid": bid,
        "delta": float(quote.get("delta") or (0.50 if is_call else -0.50)),
        "strike": strike,
        "expiry": expiry,
        "symbol": symbol,
        "source": "chain",
        "is_simulated": bool(quote.get("is_simulated", False)),
        "is_stale": bool(quote.get("is_stale", False)),
        "age_seconds": float(quote.get("age_seconds", 0.0)),
    }

def validate_signal_armor(
    signal_data: Dict[str, Any],
    allow_active_reversal: bool = False,
    resolved_premium: Optional[Dict[str, Any]] = None,
    out_resolved: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """
    Runs all 13 Iron Armor Rules.
    Returns (True, "APPROVED") or (False, "REJECTION_REASON").
    """
    now = config.get_now_ist()
    current_time = now.time()

    # 0. Boundary Guards: validate signal type & reject NaN/Inf/non-numeric fields
    if not isinstance(signal_data, dict):
        return False, "REJECTED: Signal payload must be a JSON object"

    raw_sig_val = signal_data.get("signal")
    if not isinstance(raw_sig_val, str) or not raw_sig_val.strip():
        return False, "REJECTED: Missing or invalid signal direction"

    for num_field in ("spot", "entry_price", "candle_range", "day_open", "candle_high", "candle_low", "candle_close", "atr"):
        _raw_v = signal_data.get(num_field)
        if _raw_v is not None:
            try:
                if not math.isfinite(float(_raw_v)):
                    return False, f"REJECTED: Non-finite {num_field} in signal"
            except (TypeError, ValueError):
                return False, f"REJECTED: Non-numeric {num_field} in signal"

    _qty_raw = signal_data.get("quantity")
    if _qty_raw is not None:
        try:
            _qty_val = int(_qty_raw)
        except (TypeError, ValueError):
            return False, "REJECTED: Non-integer quantity in signal"
        if _qty_val <= 0:
            return False, "REJECTED: Quantity must be positive"
    
    # 1. System Lock Check
    stats = database.get_today_stats()
    if stats.get("is_locked", 0) == 1:
        return False, f"System is LOCKED for today ({stats.get('lock_reason', 'Limit reached')})"
        
    # 2. Daily Trade Count Limit (Rule 1)
    max_trades = getattr(config, "get_max_daily_trades", lambda: config.MAX_DAILY_TRADES)()
    if (stats.get("trade_count") or 0) >= max_trades:
        database.lock_system_today(f"Max daily trades limit ({max_trades}) reached")
        return False, f"Max daily trade limit ({max_trades}) reached. Zero overtrading!"
        
    # 3. Daily Loss Limit (Rule 2)
    max_loss = getattr(config, "get_max_daily_loss", lambda: config.MAX_DAILY_LOSS_RUPEES)()
    if float(stats.get("total_pnl_rupees") or 0.0) <= -max_loss:
        database.lock_system_today(f"Daily loss limit (-₹{max_loss}) hit")
        return False, f"Daily max loss (-₹{max_loss}) hit. Capital protection active!"

    # 4. Active Trade Check (No overlapping / duplicate trades; allow validated opposite reversals only)
    active = database.get_active_trade()
    released_margin = 0.0
    if active:
        if allow_active_reversal:
            active_is_ce = not _is_put_signal(active["symbol"])
            incoming_is_pe = _is_put_signal(raw_sig_val)
            is_opposite = (active_is_ce and incoming_is_pe) or (not active_is_ce and not incoming_is_pe)
            if not is_opposite:
                return False, f"Already in active trade #{active['id']} on {active['symbol']}. No concurrent entries!"
            try:
                released_margin = round(
                    float(active.get("entry_price") or 0.0) * int(active.get("quantity") or getattr(config, "DEFAULT_LOT_SIZE", 65)),
                    2,
                )
            except (TypeError, ValueError):
                released_margin = 0.0
        else:
            return False, f"Already in active trade #{active['id']} on {active['symbol']}. No concurrent entries!"

    # 5. Market Hours Check (Rule 3)
    # Allows bypass if testing flag provided
    is_test = signal_data.get("is_test", False)
    strategy = str(signal_data.get("strategy") or "UT_BOT").upper()
    is_squeeze_d1 = (strategy == "15M_BBKC_ADX16")

    if not is_test:
        if is_squeeze_d1:
            sq_start = getattr(config, "SQUEEZE_ENTRY_START", time(9, 30))
            sq_end = getattr(config, "SQUEEZE_ENTRY_END", time(14, 15))
            if current_time < sq_start:
                return False, f"Market hours check: Too early ({current_time.strftime('%H:%M')}). Wait till 09:30 AM!"
            if current_time > sq_end:
                return False, f"Market hours check: Too late ({current_time.strftime('%H:%M')}). No D1 entry after 14:15 PM!"
        else:
            if current_time < config.MARKET_START_TIME:
                return False, f"Market hours check: Too early ({current_time.strftime('%H:%M')}). Wait till 09:30 AM!"
                
            if current_time > config.MARKET_END_TIME:
                return False, f"Market hours check: Too late ({current_time.strftime('%H:%M')}). No entry after 14:45 PM!"

            # 6. European Open Blackout Window (Rule 5: 13:25 to 13:45)
            if config.EURO_BLACKOUT_START <= current_time <= config.EURO_BLACKOUT_END:
                return False, "European Market Open Whiplash Window (13:25-13:45). Entry blocked to avoid trap!"

            # 6B. Volatility-Gated Midday Defense Window (Rule 5B: 11:30 to 13:15 IST)
            # Protects against low-liquidity theta decay chop without starving trade count.
            midday_start = getattr(config, "MIDDAY_START_TIME", time(11, 30))
            midday_end = getattr(config, "MIDDAY_END_TIME", time(13, 15))
            min_midday_range = getattr(config, "MIDDAY_MIN_CANDLE_RANGE", 18.0)
            
            if midday_start <= current_time <= midday_end:
                c_range = float(signal_data.get("candle_range") or 0.0)
                if c_range == 0.0 and signal_data.get("candle_high") is not None and signal_data.get("candle_low") is not None:
                    c_range = abs(float(signal_data["candle_high"]) - float(signal_data["candle_low"]))
                
                if c_range < min_midday_range:
                    return False, f"MIDDAY_CHOP_DEFENSE: 5m candle range ({c_range:.1f} pts) < {min_midday_range:.1f} pts threshold. Skipping midday low-liquidity trap (11:30-13:15)!"
                else:
                    logger.info(f"⚡ [MIDDAY MOMENTUM APPROVED] Active candle range ({c_range:.1f} pts >= {min_midday_range:.1f} pts). Allowing rapid midday momentum scalp!")

    # 7. Debounce / Duplicate Webhook Check (Rule 6)
    signal_type = signal_data.get("signal", "").upper()
    if not is_test and database.is_duplicate_alert(signal_type, config.DEBOUNCE_WINDOW_SECONDS):
        return False, f"Duplicate signal detected within {config.DEBOUNCE_WINDOW_SECONDS}s window. Debounce active!"

    # 8. Exhaustion Giant Candle Filter (Rule 10 — Upgraded for Momentum vs Exhaustion)
    candle_range = float(signal_data.get("candle_range") or 0.0)
    max_range = 150.0 if is_squeeze_d1 else getattr(config, "MAX_CANDLE_RANGE_POINTS", 65.0)
    
    if not is_squeeze_d1 and candle_range > max_range:
        # Absolute ceiling: Black swan mega bar (> 85 pts / ~4x ATR) is always skipped
        if candle_range > 85.0:
            return False, f"Mega-bar volatility spike ({candle_range:.1f} pts > 85 pts max cap). Risk too high!"

        # Check if candle is an institutional Marubozu Breakout or true Wick Exhaustion
        if signal_data.get("candle_high") is not None and signal_data.get("candle_close") is not None:
            c_high = float(signal_data["candle_high"])
            c_close = float(signal_data["candle_close"])
            c_low_val = signal_data.get("candle_low")
            c_low = float(c_low_val) if c_low_val is not None else (c_high - candle_range)
            is_ce = not _is_put_signal(signal_type)
            
            if is_ce and candle_range > 0:
                upper_wick = max(0.0, c_high - c_close)
                wick_ratio = upper_wick / candle_range
                if wick_ratio > 0.35:
                    return False, f"Exhaustion candle: Heavy upper wick rejection ({upper_wick:.1f} pts, {wick_ratio*100:.0f}% of range). Do not buy top!"
                else:
                    logger.info(f"⚡ [MOMENTUM BREAKOUT] Large candle ({candle_range:.1f} pts) accepted: Closed in top {(1-wick_ratio)*100:.0f}% of bar (Solid Bullish Body).")
            elif not is_ce and candle_range > 0:
                lower_wick = max(0.0, c_close - c_low)
                wick_ratio = lower_wick / candle_range
                if wick_ratio > 0.35:
                    return False, f"Exhaustion candle: Heavy lower wick bounce ({lower_wick:.1f} pts, {wick_ratio*100:.0f}% of range). Do not buy bottom!"
                else:
                    logger.info(f"⚡ [MOMENTUM BREAKDOWN] Large candle ({candle_range:.1f} pts) accepted: Closed in bottom {(1-wick_ratio)*100:.0f}% of bar (Solid Bearish Body).")
        else:
            # High/Close not provided: safely treat oversized candle as exhaustion
            return False, f"Exhaustion candle detected ({candle_range:.1f} pts > {max_range} pts max). Do not buy top!"
    elif is_squeeze_d1 and candle_range > max_range:
        return False, f"15m Black-Swan bar volatility spike ({candle_range:.1f} pts > {max_range:.0f} pts cap)."

    # 9. Capital & Wallet Margin Protection
    wallet = database.get_wallet_stats()
    wallet_cap = float(wallet.get("initial_capital") or getattr(config, "INITIAL_WALLET_CAPITAL", 100000.0))
    if wallet.get("is_preservation_triggered", False):
        database.lock_system_today(f"Capital preservation floor reached (₹{wallet['current_balance']:,.2f} <= ₹{wallet['preservation_floor']:,.2f})")
        return False, f"Capital Preservation Circuit Breaker: Wallet balance (₹{wallet['current_balance']:,.2f}) hit floor (₹{wallet['preservation_floor']:,.2f}). Trading locked to protect capital!"

    try:
        resolved_prem = resolved_premium if isinstance(resolved_premium, dict) else resolve_entry_premium(signal_data)
    except PremiumUnavailableError as e:
        return False, f"NO_LIVE_PREMIUM: {e}"
    if out_resolved is not None and isinstance(resolved_prem, dict):
        out_resolved.update(resolved_prem)

    est_premium = float(resolved_prem["ask"]) if resolved_prem.get("source") == "chain" else float(resolved_prem["ltp"])
    lot_size = int(getattr(config, "DEFAULT_LOT_SIZE", 65))
    max_margin_allowed = wallet["current_balance"] * getattr(config, "MAX_MARGIN_PER_TRADE_PCT", 0.50)
    effective_avail = float(wallet["available_margin"]) + released_margin

    if is_squeeze_d1:
        comp_lots = int(wallet.get("compounded_lots") or 1)
        if not getattr(config, "SQUEEZE_ENABLE_YEARLY_COMPOUNDING", True):
            comp_lots = 1
        max_affordable_lots = int(min(max_margin_allowed, effective_avail) // max(1.0, est_premium * lot_size))
        chosen_lots = min(comp_lots, max_affordable_lots) if max_affordable_lots >= 1 else comp_lots
        exec_qty = max(1, chosen_lots) * lot_size
    else:
        exec_qty = lot_size

    if out_resolved is not None and isinstance(resolved_prem, dict):
        resolved_prem["exec_quantity"] = exec_qty
        out_resolved["exec_quantity"] = exec_qty

    required_margin = round(est_premium * exec_qty, 2)
    if required_margin > effective_avail:
        return False, f"Insufficient Wallet Capital: Required margin ₹{required_margin:,.2f} > Available margin ₹{effective_avail:,.2f} in ₹{wallet_cap:,.0f} Account!"

    if required_margin > max_margin_allowed:
        return False, f"Position Sizing Cap: Required margin ₹{required_margin:,.2f} exceeds max 50% wallet allocation (₹{max_margin_allowed:,.2f})!"

    # 9B. Option Premium Sweet Spot Bounds (Rule 7)
    ltp_val = float(resolved_prem["ltp"])
    min_prem = float(signal_data.get("min_option_premium") or getattr(config, "SQUEEZE_MIN_OPTION_PREMIUM", 25.0)) if is_squeeze_d1 else float(getattr(config, "MIN_OPTION_PREMIUM", 50.0))
    max_prem = float(signal_data.get("max_option_premium") or getattr(config, "SQUEEZE_MAX_OPTION_PREMIUM", 800.0)) if is_squeeze_d1 else float(getattr(config, "MAX_OPTION_PREMIUM", 450.0))
    if ltp_val < min_prem or ltp_val > max_prem:
        return False, f"Option premium ₹{ltp_val:.2f} out of sweet-spot bounds (₹{min_prem:.0f}–₹{max_prem:.0f}). Entry blocked!"

    # 10. Higher-Timeframe Trend Shield (Rule 16: Never fade extreme trend days — UT Bot 5m scalp only)
    if not is_test and not is_squeeze_d1:
        is_pe = _is_put_signal(signal_type)
        is_ce = not is_pe
        
        # Method A: Direct Day Open validation from intraday 5m chart
        day_open = float(signal_data.get("day_open") or 0.0)
        spot_price = float(signal_data.get("spot") or 0.0)
        htf_pts_limit = getattr(config, "HTF_TREND_SHIELD_POINTS", 60.0)
        
        if day_open > 0 and spot_price > 0:
            intraday_diff = round(spot_price - day_open, 1)
            if intraday_diff <= -htf_pts_limit and is_ce:
                return False, f"HTF Trend Shield: Nifty is down {intraday_diff} pts from Open ({day_open:.1f}). Counter-trend CE buy strictly blocked in heavy downtrend!"
            if intraday_diff >= htf_pts_limit and is_pe:
                return False, f"HTF Trend Shield: Nifty is up +{intraday_diff} pts from Open ({day_open:.1f}). Counter-trend PE buy strictly blocked in heavy uptrend!"

        # Method B: Global Macro / Exchange change %
        try:
            import macro_radar
            macro = macro_radar.get_macro_sentiment()
            nifty_chg = float(macro.get("nifty", {}).get("change", 0.0) or 0.0)
            thresh_pct = getattr(config, "HTF_TREND_SHIELD_PCT", 0.30)
            
            if nifty_chg >= thresh_pct and is_pe:
                return False, f"Extreme Trend Shield: Nifty is up +{nifty_chg:.2f}% (Raging Bull Day). Counter-trend PE entries strictly blocked!"
            if nifty_chg <= -thresh_pct and is_ce:
                return False, f"Extreme Trend Shield: Nifty is down {nifty_chg:.2f}% (Bloodbath Day). Counter-trend CE entries strictly blocked!"
        except Exception as e:
            logger.debug(f"Trend shield check skipped: {e}")

    return True, "APPROVED"

def calculate_dynamic_greek_brackets(entry_premium: float, delta: float = 0.50, spot_atr: float = 22.0) -> Tuple[float, float, str]:
    """
    Buchanan + Passarelli Dynamic Greeks Stop-Loss & Target Engine:
    1. Spot Breathing Room: ΔS_stop = SPOT_NOISE_MULTIPLIER * ATR * sqrt(VIX / 15.0)
    2. Delta Translation: SL_pts = |Delta| * ΔS_stop + half_spread
    3. Target Engine: TARGET_RR_RATIO (1:1.8) Risk-to-Reward Ratio (with Gamma acceleration)
    """
    if not getattr(config, "ENABLE_GREEKS_DYNAMIC_SL", True):
        return get_vix_adaptive_brackets()
        
    try:
        import macro_radar
        macro = macro_radar.get_macro_sentiment()
        vix_obj = (macro or {}).get("vix") or {}
        vix = float(vix_obj.get("price") or 15.0)
    except Exception:
        vix = 15.0

    # Sanitize and clamp inputs against domain errors (negative, zero, NaN, or Inf VIX/ATR/premium)
    try:
        vix_num = float(vix)
        if not math.isfinite(vix_num):
            vix_num = 15.0
    except (TypeError, ValueError):
        vix_num = 15.0
    vix = max(8.0, min(35.0, vix_num))

    try:
        prem_num = float(entry_premium or 100.0)
        if not math.isfinite(prem_num):
            prem_num = 100.0
    except (TypeError, ValueError):
        prem_num = 100.0
    entry_premium = max(10.0, min(10000.0, prem_num))

    try:
        atr_num = float(spot_atr or 22.0)
        if not math.isfinite(atr_num):
            atr_num = 22.0
    except (TypeError, ValueError):
        atr_num = 22.0
    spot_atr = max(5.0, min(500.0, atr_num))

    # 1. Spot Invalidation Distance (1.3x ATR scaled by VIX volatility)
    multiplier = getattr(config, "SPOT_NOISE_MULTIPLIER", 1.3)
    vix_scale = max(0.8, min(1.5, (vix / 15.0) ** 0.5))
    spot_noise_distance = max(18.0, spot_atr * multiplier * vix_scale)
    
    # 2. Option SL Distance via Buchanan Taylor Expansion (Slide 50)
    try:
        delta_float = abs(float(delta))
        abs_delta = max(0.20, min(0.95, delta_float)) if math.isfinite(delta_float) else 0.50
    except (ValueError, TypeError):
        abs_delta = 0.50
    
    # Theoretical option drop = |Delta| * ΔS_stop + Half-Spread Buffer (0.75 pts)
    sl_points_raw = (abs_delta * spot_noise_distance) + (config.BID_ASK_FRICTION_POINTS / 2.0)
    
    # Guardrails: Min floor (6.0 pts) and Max Cap (15% of premium and MAX_SL_POINTS)
    min_sl = getattr(config, "MIN_SL_POINTS", 6.0)
    max_sl_pct = getattr(config, "MAX_SL_PREMIUM_PCT", 0.15)
    max_allowed_sl = max(min_sl + 2.0, entry_premium * max_sl_pct)
    max_sl_pts_cap = getattr(config, "get_max_sl_points", lambda: getattr(config, "MAX_SL_POINTS", 13.0))()
    if max_sl_pts_cap is not None:
        max_allowed_sl = min(max_allowed_sl, float(max_sl_pts_cap))
    
    sl_points = max(min_sl, min(sl_points_raw, max_allowed_sl))
    sl_points = round(sl_points, 1)
    
    # 3. Institutional Risk-Reward Target (Passarelli 1:1.8 RRR)
    rr_ratio = getattr(config, "TARGET_RR_RATIO", 1.8)
    target_points = round(sl_points * rr_ratio, 1)
    
    regime = (
        f"GREEK_DYNAMIC (Δ={abs_delta:.2f}, SpotRoom={spot_noise_distance:.1f}pts, VIX={vix:.1f}) "
        f"-> SL: -{sl_points}pts | TP: +{target_points}pts (1:{rr_ratio:.1f} RR)"
    )
    return sl_points, target_points, regime

def get_vix_adaptive_brackets() -> Tuple[float, float, str]:
    """
    Returns (sl_pts, target_pts, regime_name) based on India VIX.
    """
    if not getattr(config, "ENABLE_VIX_ADAPTIVE", True):
        return config.DEFAULT_MICRO_SL_POINTS, config.DEFAULT_TARGET_POINTS, "FIXED"
        
    try:
        import macro_radar
        macro = macro_radar.get_macro_sentiment()
        vix = float(macro.get("vix", {}).get("price", 15.0))
    except Exception:
        vix = 15.0
        
    if vix < 13.0:
        return 6.0, 16.0, f"LOW_VIX ({vix:.1f}) -> 16 pt TP / 6 pt SL"
    elif vix > 18.0:
        return 9.0, 28.0, f"HIGH_VIX ({vix:.1f}) -> 28 pt TP / 9 pt SL"
    else:
        return 7.0, 22.0, f"NORMAL_VIX ({vix:.1f}) -> 22 pt TP / 7 pt SL"

def check_atomic_entry_limits(signal_type: str, required_margin: float = 0.0) -> Tuple[bool, str]:
    """Fast zero-HTTP DB safety re-check executed strictly inside engine.lock before trade commit."""
    stats = database.get_today_stats()
    if stats.get("is_locked", 0) == 1:
        return False, f"System is LOCKED for today ({stats.get('lock_reason', 'Limit reached')})"

    max_trades = getattr(config, "get_max_daily_trades", lambda: config.MAX_DAILY_TRADES)()
    if (stats.get("trade_count") or 0) >= max_trades:
        database.lock_system_today(f"Max daily trades limit ({max_trades}) reached")
        return False, f"Max daily trade limit ({max_trades}) reached. Zero overtrading!"

    max_loss = getattr(config, "get_max_daily_loss", lambda: config.MAX_DAILY_LOSS_RUPEES)()
    if float(stats.get("total_pnl_rupees") or 0.0) <= -max_loss:
        database.lock_system_today(f"Daily loss limit (-₹{max_loss}) hit")
        return False, f"Daily max loss (-₹{max_loss}) hit. Capital protection active!"

    active = database.get_active_trade()
    if active:
        return False, f"Concurrent active trade #{active['id']} on {active['symbol']} detected"

    if required_margin > 0.0:
        wallet = database.get_wallet_stats()
        wallet_cap = float(wallet.get("initial_capital") or getattr(config, "INITIAL_WALLET_CAPITAL", 100000.0))
        if wallet.get("is_preservation_triggered", False):
            return False, "Capital Preservation Circuit Breaker triggered"
        if required_margin > float(wallet["available_margin"]):
            return False, f"Insufficient Wallet Capital in ₹{wallet_cap:,.0f} Account!"
    return True, "APPROVED"


def calculate_trade_parameters(
    signal_data: Dict[str, Any],
    resolved_premium: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Calculates ATM Strike, Micro-SL, Target, and Quantity."""
    spot = float(signal_data.get("spot", 25050.0))
    raw_signal = signal_data.get("signal", "BUY_CE").upper()
    
    # Accurate Options Direction: word-boundary regex prevents 'OPEN'/'SPOT' false PE matches
    is_call = not _is_put_signal(raw_signal)
    signal_type = "BUY_CE" if is_call else "BUY_PE"

    prem = resolved_premium if isinstance(resolved_premium, dict) and "ltp" in resolved_premium else resolve_entry_premium(signal_data)
    entry_premium = float(prem["ltp"])
    ask_fill = float(prem["ask"])
    delta = float(prem["delta"])
    strike = int(prem["strike"])
    symbol = str(prem["symbol"])
    
    # Dynamic Greek-Engineered SL & Target (Buchanan + Passarelli Model)
    default_atr = float(getattr(config, "DEFAULT_SPOT_ATR", 22.0))
    try:
        raw_atr = signal_data.get("atr")
        spot_atr = float(raw_atr) if raw_atr is not None else default_atr
        if not math.isfinite(spot_atr) or spot_atr <= 0.0:
            spot_atr = default_atr
    except (TypeError, ValueError):
        spot_atr = default_atr

    strategy = str(signal_data.get("strategy") or "UT_BOT").upper()
    is_squeeze_d1 = (strategy == "15M_BBKC_ADX16")

    if is_squeeze_d1:
        sl_min = float(getattr(config, "SQUEEZE_SL_MIN_POINTS", 12.0))
        sl_max = float(getattr(config, "SQUEEZE_SL_MAX_POINTS", 35.0))
        sl_mult = float(getattr(config, "SQUEEZE_SL_ATR_MULT", 0.70))
        sl_points = round(max(sl_min, min(sl_max, sl_mult * spot_atr)), 2)
        stage2_r = float(getattr(config, "SQUEEZE_RATCHET_STAGE2_R", 2.2))
        target_points = round(stage2_r * sl_points, 2)
        lot_size = int(getattr(config, "DEFAULT_LOT_SIZE", 65))

        exec_qty = int(prem.get("exec_quantity") or 0)
        if exec_qty <= 0:
            wallet = database.get_wallet_stats()
            comp_lots = int(wallet.get("compounded_lots") or 1)
            if not getattr(config, "SQUEEZE_ENABLE_YEARLY_COMPOUNDING", True):
                comp_lots = 1
            max_cap = float(wallet.get("current_balance") or 100000.0) * float(getattr(config, "MAX_MARGIN_PER_TRADE_PCT", 0.50))
            max_lots = int(min(max_cap, float(wallet.get("available_margin") or max_cap)) // max(1.0, ask_fill * lot_size))
            chosen_lots = min(comp_lots, max_lots) if max_lots >= 1 else 1
            exec_qty = chosen_lots * lot_size
        chosen_lots = max(1, exec_qty // max(1, lot_size))

        sl_price = max(1.0, round(ask_fill - sl_points, 2))
        target_price = round(ask_fill + target_points, 2)
        return {
            "signal_type": signal_type,
            "symbol": symbol,
            "spot_price": spot,
            "entry_price": ask_fill,
            "ltp_reference": entry_premium,
            "sl_price": sl_price,
            "target_price": target_price,
            "quantity": exec_qty,
            "vix_regime": f"D1 15M Squeeze (ADX {float(signal_data.get('adx') or 0.0):.1f}, {chosen_lots} Lot / {exec_qty} Qty)",
            "is_runner": True,
            "runner_reason": f"15M BB-KC Squeeze Release (ADX < 16, {abs(delta):.2f}Δ, BB-Mid Spot SL {signal_data.get('bb_mid')})",
            "delta": delta,
            "strategy": "15M_BBKC_ADX16",
            "bb_mid_sl": signal_data.get("bb_mid"),
        }

    sl_points, target_points, vix_regime = calculate_dynamic_greek_brackets(
        entry_premium=ask_fill,
        delta=delta,
        spot_atr=spot_atr
    )
    
    # Loosely Coupled Confluence Trend Runner Evaluation
    is_runner = False
    runner_reason = ""
    if getattr(config, "ENABLE_CONFLUENCE_TREND_RUNNER", True):
        try:
            import macro_radar
            import option_chain_shield
            
            macro = macro_radar.get_macro_sentiment()
            macro_score = int(macro.get("score", 0))
            
            snapshot = option_chain_shield.get_oi_snapshot(spot)
            pcr = float(snapshot.get("pcr", 1.0))
            call_wall = int(snapshot.get("call_wall_resistance", strike + 150))
            put_wall = int(snapshot.get("put_wall_support", strike - 150))
            oi_valid = (
                (not bool(snapshot.get("is_simulated", False)) and not bool(snapshot.get("is_stale", False)))
                or (os.environ.get("IRON_BOT_TEST_MODE") == "1")
            )
            
            thresh = getattr(config, "RUNNER_MACRO_THRESHOLD", 15)
            is_pullback = signal_data.get("pullback_reentry", False)
            day_open = float(signal_data.get("day_open") or 0.0)
            intraday_pts = (spot - day_open) if day_open > 0 else 0.0

            # Technical & Derivatives Confluence (only trust OI metrics when snapshot is live/fresh)
            bullish_confluence = (oi_valid and macro_score >= thresh and pcr >= 1.0) or \
                                 (oi_valid and pcr >= 1.10 and spot >= put_wall) or \
                                 (is_pullback and intraday_pts >= 20.0)

            bearish_confluence = (oi_valid and macro_score <= -thresh and pcr <= 1.0) or \
                                 (oi_valid and pcr <= 0.88 and spot <= call_wall) or \
                                 (is_pullback and intraday_pts <= -20.0)

            if is_call and bullish_confluence and macro_score >= -35:
                is_runner = True
                runner_reason = f"🟢 BULLISH CONFLUENCE (PCR: {pcr:.2f}, SpotVsOpen: {intraday_pts:+.1f}pts) -> Trend Runner Mode Activated!"
            elif not is_call and bearish_confluence and macro_score <= 35:
                is_runner = True
                runner_reason = f"🔴 BEARISH CONFLUENCE (PCR: {pcr:.2f}, SpotVsOpen: {intraday_pts:+.1f}pts) -> Trend Runner Mode Activated!"
        except Exception as e:
            logger.warning(f"Error evaluating confluence runner: {e}")
            is_runner = False
            runner_reason = ""
            
    # Positive-expectancy Target Engineering (P1-6): enforce minimum 1:1.8 R:R and >= 20 pt floor
    # Avoids clamping targets below SL distances (which forced >60.4% break-even win rates)
    min_scaled_tp = round(max(1.8 * float(sl_points), 20.0), 1)
    base_tp = round(float(target_points), 1)
    target_points = round(max(base_tp, min_scaled_tp), 1)
    if target_points != base_tp:
        vix_regime = f"{vix_regime} (TP scaled to +{target_points:.1f}pts >= 1.8x SL)"

    sl_price = round(ask_fill - sl_points, 2)
    target_price = round(ask_fill + target_points, 2)
    fallback_tp = round(max(float(getattr(config, "DEFAULT_TARGET_POINTS", 27.0)), min_scaled_tp), 1)

    # Sanity Guardrail: SL must ALWAYS be below entry for BUY positions
    if sl_price >= ask_fill:
        logger.warning(f"⚠️ Inverted SL detected! sl={sl_price} >= entry={ask_fill}. sl_points={sl_points}. Forcing fallback SL.")
        sl_price = round(ask_fill - config.DEFAULT_MICRO_SL_POINTS, 2)
        target_price = round(ask_fill + fallback_tp, 2)

    if target_price <= ask_fill:
        logger.warning(f"⚠️ Inverted Target detected! target={target_price} <= entry={ask_fill}. Forcing fallback Target.")
        target_price = round(ask_fill + fallback_tp, 2)
    
    return {
        "signal_type": "BUY_CE" if is_call else "BUY_PE",
        "symbol": symbol,
        "spot_price": spot,
        "entry_price": ask_fill, # Real fill price accounting for Ask spread
        "ltp_reference": entry_premium,
        "sl_price": sl_price,
        "target_price": target_price,
        "quantity": config.DEFAULT_LOT_SIZE,
        "vix_regime": vix_regime,
        "is_runner": is_runner,
        "runner_reason": runner_reason,
        "delta": delta
    }
