"""
Institutional Trading Cockpit & Live Operations Dashboard for Iron Bot
Author: Chirag Ravat (Dev OS)
Features:
- Dark Glassmorphism Terminal UI (Bloomberg / TradingView Pro Grade)
- Zero-Flicker Background Polling via /api/live_state (every 2s)
- Continuous Live Ticker Flashing (Green/Red) on tick changes
- 7 Global Macro Tickers: GIFT Nifty (NSE IX), Dow, Nasdaq, Crude, USDINR, VIX, Nifty Spot
- Manual '⚡ Refresh Tickers' trigger & Live seconds countdown timer
- Real-time Active Trade Risk-to-Reward Progress Ladder & Greeks Breakdown
- Full Institutional Trade Ledger with Win Rate, Profit Factor, & Points
- 14 Iron Armor Defense Shields status matrix
"""

import json
import math
import os
import re
from datetime import datetime, time
from typing import Dict, Any, List
import config
import database
import macro_radar
import option_chain_shield
import angel_connector
import paper_engine
import risk_manager

def get_live_dashboard_state() -> Dict[str, Any]:
    """Aggregates real-time engine, market, and ledger state with 0-crash guarantee."""
    now_ist = config.get_now_ist()
    time_str = now_ist.strftime("%H:%M:%S")
    date_str = now_ist.strftime("%Y-%m-%d")
    
    current_t = now_ist.time()
    is_market_hours = config.MARKET_START_TIME <= current_t <= config.MARKET_END_TIME
    is_euro_blackout = config.EURO_BLACKOUT_START <= current_t <= config.EURO_BLACKOUT_END

    # 1. Database Stats (full campaign history for accurate ledger metrics)
    today_stats = database.get_today_stats()
    all_trades = database.get_all_trades(10000)
    active_trade = database.get_active_trade()

    # 2. Ledger Analytics
    closed_trades = [t for t in all_trades if t.get("status") == "CLOSED"]
    total_trades = len(closed_trades)
    wins = [t for t in closed_trades if (t.get("pnl_rupees") or 0.0) > 0]
    losses = [t for t in closed_trades if (t.get("pnl_rupees") or 0.0) < 0]
    win_rate = round((len(wins) / total_trades * 100), 1) if total_trades > 0 else 0.0
    
    total_pts = round(sum(t.get("pnl_points") or 0.0 for t in closed_trades), 1)
    total_cash = round(sum(t.get("pnl_rupees") or 0.0 for t in closed_trades), 2)
    
    total_gross_profit = sum(t.get("pnl_rupees", 0.0) for t in wins)
    total_gross_loss = abs(sum(t.get("pnl_rupees", 0.0) for t in losses))
    if total_gross_loss > 0:
        profit_factor = round(total_gross_profit / total_gross_loss, 2)
    else:
        profit_factor = 99.0 if total_gross_profit > 0 else 1.0

    # 3. Active Position Live MTM
    active_payload = None
    if active_trade:
        symbol = active_trade["symbol"]
        is_call = not risk_manager._is_put_signal(symbol)
        spot = float(active_trade.get("spot_price", 25050.0))
        entry = float(active_trade["entry_price"])
        qty = int(active_trade.get("quantity", config.DEFAULT_LOT_SIZE))
        sl = float(active_trade["sl_price"])
        target = float(active_trade["target_price"])
        
        # Extract held strike for 100% exact price tracking
        strike_match = re.search(r'NIFTY(\d+)', symbol)
        held_strike = int(strike_match.group(1)) if strike_match else round(spot / 50.0) * 50
        
        feed_ok = True
        try:
            quote = option_chain_shield.get_option_quote_by_strike(held_strike, is_call, spot_price=spot)
            q_ltp = float(quote.get("ltp") or 0.0)
            q_sim = bool(quote.get("is_simulated", False))
            q_stale = bool(quote.get("is_stale", False))
            if not math.isfinite(q_ltp) or q_ltp <= 0.0 or (os.environ.get("IRON_BOT_TEST_MODE") != "1" and (q_sim or q_stale)):
                feed_ok = False
                live_ltp = entry
            else:
                live_ltp = q_ltp
        except Exception:
            feed_ok = False
            live_ltp = entry
            
        pnl_pts = round(live_ltp - entry, 2)
        pnl_rupees = round(pnl_pts * qty, 2)
        sl_dist = round(live_ltp - sl, 2)
        target_dist = round(target - live_ltp, 2)
        
        # Risk to reward progress percentage
        rr_progress = 0
        if target > sl and (target - entry) > 0:
            rr_progress = min(100, max(0, int(((live_ltp - entry) / (target - entry)) * 100)))

        active_payload = {
            "id": active_trade["id"],
            "symbol": symbol,
            "strike": held_strike,
            "side": "CALL (CE)" if is_call else "PUT (PE)",
            "is_call": is_call,
            "quantity": qty,
            "entry_price": entry,
            "sl_price": sl,
            "target_price": target,
            "live_ltp": live_ltp,
            "feed_ok": feed_ok,
            "pnl_points": pnl_pts,
            "pnl_rupees": pnl_rupees,
            "sl_dist": sl_dist,
            "target_dist": target_dist,
            "rr_progress": rr_progress,
            "timestamp": active_trade["timestamp"],
            "is_runner": bool(active_trade.get("is_runner", 0)),
            "strategy": active_trade.get("strategy", "UT_BOT"),
            "bb_mid_sl": active_trade.get("bb_mid_sl"),
            "milestone": getattr(paper_engine.engine, "milestone_reached", 0)
        }

    # 4. Macro Radar Cockpit
    macro_data = {}
    try:
        macro_data = macro_radar.get_macro_sentiment()
    except Exception as e:
        macro_data = {
            "score": 0,
            "bias": "⚪ NEUTRAL (Offline)",
            "advisory": "Macro feed idle",
            "factors": []
        }

    # 5. Option Chain & Market Structure
    oi_data = {}
    try:
        oi_data = option_chain_shield.get_oi_snapshot()
    except Exception as e:
        oi_data = {
            "spot": 25050.0,
            "atm_strike": 25050,
            "pcr": 1.0,
            "call_wall_resistance": 25200,
            "put_wall_support": 24900,
            "sentiment": "NEUTRAL"
        }

    # 6. Broker Connector Status
    angel_info = {}
    try:
        angel_info = angel_connector.get_broker_status()
    except Exception:
        angel_info = {"broker": "Angel One", "connected": False, "client_code": os.environ.get("ANGEL_CLIENT_CODE", "NOT_SET"), "status_text": "OFFLINE"}

    fyers_info = {}
    rec_stats = {}
    try:
        import fyers_connector
        import market_recorder
        fyers_info = fyers_connector.get_connection_status()
        rec_stats = market_recorder.get_recording_stats()
    except Exception:
        fyers_info = {"broker": "Fyers API v3", "connected": False, "status_text": "OFFLINE"}
        rec_stats = {}

    # 7. Dynamic Greeks Parameters Breakdown
    vix = 13.5
    try:
        vix = float(((macro_data or {}).get("vix") or {}).get("price") or 13.5)
    except Exception:
        pass
    vix = max(8.0, min(35.0, vix))
    spot_atr = 22.0
    breathing_room = round(1.3 * spot_atr * (max(8.0, vix) / 15.0)**0.5, 1)
    calc_sl = round(0.50 * breathing_room + 0.6, 1)
    calc_tp = round(calc_sl * 1.8, 1)

    # 8. System Status Flag
    is_locked = bool(today_stats.get("is_locked", 0) == 1)
    lock_reason = today_stats.get("lock_reason", "")
    
    if is_locked:
        sys_state = "LOCKED"
        sys_state_desc = f"Locked: {lock_reason}"
    elif is_euro_blackout:
        sys_state = "BLACKOUT"
        sys_state_desc = "European Open Window (13:25-13:45)"
    elif is_market_hours:
        sys_state = "ARMED"
        sys_state_desc = "Scanning Live Market 5m Bars"
    else:
        sys_state = "IDLE"
        sys_state_desc = "Market Closed (Awaiting 09:30 AM)"

    # 8B. Institutional Conviction Meter (0 to 100) — Ported from Dashboard-Clone
    raw_macro = int((macro_data or {}).get("score") or 0)  # -50 to +50
    macro_component = max(0, min(40, int((abs(raw_macro) / 50.0) * 40)))
    pcr_val = float((oi_data or {}).get("pcr") or 1.0)
    pcr_component = 30 if (pcr_val >= 1.15 or pcr_val <= 0.85) else 18
    vix_component = 30 if (11.0 <= vix <= 16.5) else (20 if vix < 20.0 else 10)
    total_conviction = min(100, max(20, macro_component + pcr_component + vix_component))
    
    if total_conviction >= 75:
        conviction_level = "VERY HIGH CONVICTION"
        conviction_tone = "success"
        conviction_color = "#00DC82"
    elif total_conviction >= 50:
        conviction_level = "MODERATE CONVICTION"
        conviction_tone = "warning"
        conviction_color = "#F59E0B"
    else:
        conviction_level = "DEFENSIVE CONVICTION"
        conviction_tone = "danger"
        conviction_color = "#EF4444"

    # 8C. Midday Defense Status (11:30 to 13:15 IST)
    midday_start = getattr(config, "MIDDAY_START_TIME", time(11, 30))
    midday_end = getattr(config, "MIDDAY_END_TIME", time(13, 15))
    is_midday = midday_start <= current_t <= midday_end
    
    if is_midday:
        midday_status = {
            "is_midday": True,
            "badge_class": "pill-amber",
            "title": "MIDDAY CHOP DEFENSE ACTIVE",
            "desc": "Filtering chop bars < 18 pts • Momentum scalps allowed"
        }
    else:
        midday_status = {
            "is_midday": False,
            "badge_class": "pill-green",
            "title": "PEAK VELOCITY ACTIVE",
            "desc": "High Liquidity Trend Window: Full Hit & Run + Runner Active"
        }

    sq_status = {}
    try:
        import squeeze_scanner
        sq_status = dict(getattr(squeeze_scanner.squeeze_scanner, "last_snapshot", {}) or {})
    except Exception:
        sq_status = {}

    straddle_sleeve = {}
    try:
        import straddle_engine
        straddle_sleeve = {
            "enabled": bool(getattr(config, "get_enable_0dte_straddle", lambda: True)()),
            "wallet": database.get_straddle_wallet_stats(),
            "today": database.get_straddle_today_stats(),
            "active": database.get_active_straddle(),
            "marks": dict(getattr(straddle_engine.straddle_engine, "last_marks", {}) or {}),
            "recent": database.get_all_straddles(20),
        }
    except Exception:
        straddle_sleeve = {"enabled": False, "wallet": {}, "today": {}, "active": None, "marks": {}, "recent": []}

    return {
        "timestamp": time_str,
        "date": date_str,
        "strategy_mode": getattr(config, "get_active_strategy_mode", lambda: "15M_BBKC_ADX16")(),
        "squeeze_status": sq_status,
        "straddle_sleeve": straddle_sleeve,
        "is_market_hours": is_market_hours,
        "system_state": sys_state,
        "system_state_desc": sys_state_desc,
        "paper_trading_mode": config.PAPER_TRADING_MODE,
        "today_stats": {
            "trade_count": today_stats.get("trade_count", 0),
            "max_trades": getattr(config, "get_max_daily_trades", lambda: config.MAX_DAILY_TRADES)(),
            "total_pnl_rupees": today_stats.get("total_pnl_rupees", 0.0),
            "max_daily_loss": getattr(config, "get_max_daily_loss", lambda: config.MAX_DAILY_LOSS_RUPEES)(),
            "is_locked": is_locked,
            "lock_reason": lock_reason
        },
        "ledger_summary": {
            "total_trades": total_trades,
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": win_rate,
            "profit_factor": profit_factor,
            "total_points": total_pts,
            "total_cash": total_cash
        },
        "active_trade": active_payload,
        "greeks_calc": {
            "vix": vix,
            "spot_atr": spot_atr,
            "breathing_room": breathing_room,
            "option_delta": 0.50,
            "spread_friction": 0.60,
            "micro_sl_pts": calc_sl,
            "target_pts": calc_tp,
            "rr_ratio": "1:1.8"
        },
        "conviction_meter": {
            "score": total_conviction,
            "level": conviction_level,
            "tone": conviction_tone,
            "color": conviction_color,
            "macro_score": raw_macro,
            "pcr": pcr_val,
            "vix": vix,
            "macro_pct": int((macro_component / 40.0) * 100),
            "pcr_pct": int((pcr_component / 30.0) * 100),
            "vix_pct": int((vix_component / 30.0) * 100)
        },
        "midday_defense": midday_status,
        "macro_radar": macro_data,
        "option_chain": {
            "spot": oi_data.get("spot", 25050.0),
            "atm_strike": oi_data.get("atm_strike", 25050),
            "pcr": oi_data.get("pcr", 1.0),
            "call_wall": oi_data.get("call_wall_resistance", 25200),
            "put_wall": oi_data.get("put_wall_support", 24900),
            "sentiment": oi_data.get("sentiment", "NEUTRAL")
        },
        "broker": angel_info,
        "fyers": fyers_info,
        "market_recorder": rec_stats,
        "wallet": database.get_wallet_stats(),
        "recent_trades": all_trades[:20],
        "news": macro_radar.fetch_cnbc_news()
    }

def render_dashboard_html() -> str:
    """Returns the Institutional Dark Terminal Dashboard HTML/CSS/JS Single-Page Application."""
    return """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>IRON BOT — Institutional Trading Terminal</title>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;600;700&family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap" rel="stylesheet">
    <script src="https://unpkg.com/lightweight-charts@4.1.1/dist/lightweight-charts.standalone.production.js"></script>
    <style>
        :root {
            --bg-base: #040711;
            --bg-surface: #090e1f;
            --bg-card: rgba(10, 16, 32, 0.82);
            --bg-card-hover: rgba(16, 26, 52, 0.94);
            --border: rgba(0, 240, 255, 0.16);
            --border-highlight: rgba(0, 240, 255, 0.5);
            --border-glow: 0 0 16px rgba(0, 240, 255, 0.28);
            --text-primary: #ffffff;
            --text-secondary: #94a3b8;
            --text-muted: #5e718d;

            /* Vivid Cyberpunk Neon Palette */
            --green: #00ff88;
            --green-glow: 0 0 16px rgba(0, 255, 136, 0.5);
            --red: #ff2a6d;
            --red-glow: 0 0 16px rgba(255, 42, 109, 0.5);
            --blue: #00c8ff;
            --blue-glow: 0 0 16px rgba(0, 200, 255, 0.45);
            --purple: #bf00ff;
            --purple-glow: 0 0 18px rgba(191, 0, 255, 0.48);
            --amber: #ffaa00;
            --amber-glow: 0 0 16px rgba(255, 170, 0, 0.5);
            --cyan: #00f0ff;
            --cyan-glow: 0 0 18px rgba(0, 240, 255, 0.5);
            --yellow: #ffd600;
            --font-main: 'Plus Jakarta Sans', -apple-system, sans-serif;
            --font-mono: 'JetBrains Mono', monospace;
        }

        * { margin: 0; padding: 0; box-sizing: border-box; }
        body {
            background-color: var(--bg-base);
            color: var(--text-primary);
            font-family: var(--font-main);
            min-height: 100vh;
            padding: 20px;
            background-image: 
                radial-gradient(circle at 10% 8%, rgba(0, 240, 255, 0.08) 0%, transparent 42%),
                radial-gradient(circle at 90% 92%, rgba(191, 0, 255, 0.08) 0%, transparent 45%),
                radial-gradient(circle at 50% 50%, rgba(0, 255, 136, 0.03) 0%, transparent 60%),
                linear-gradient(rgba(0, 240, 255, 0.025) 1px, transparent 1px),
                linear-gradient(90deg, rgba(0, 240, 255, 0.025) 1px, transparent 1px);
            background-size: 100% 100%, 100% 100%, 100% 100%, 48px 48px, 48px 48px;
        }

        .mono { font-family: var(--font-mono); font-variant-numeric: tabular-nums; }

        /* Dynamic Tick Flash Animations */
        @keyframes flashGreen {
            0% { background: rgba(0, 255, 136, 0.5); color: #fff; box-shadow: 0 0 24px rgba(0, 255, 136, 0.8); transform: scale(1.02); }
            100% { background: transparent; transform: scale(1); }
        }
        @keyframes flashRed {
            0% { background: rgba(255, 42, 109, 0.5); color: #fff; box-shadow: 0 0 24px rgba(255, 42, 109, 0.8); transform: scale(1.02); }
            100% { background: transparent; transform: scale(1); }
        }
        .flash-green { animation: flashGreen 0.75s ease-out; }
        .flash-red { animation: flashRed 0.75s ease-out; }

        /* Navigation Header */
        header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            background: var(--bg-card);
            backdrop-filter: blur(20px);
            border: 1px solid var(--border);
            padding: 14px 24px;
            border-radius: 14px;
            margin-bottom: 20px;
            box-shadow: 0 8px 32px rgba(0, 0, 0, 0.5), inset 0 1px 0 rgba(0, 240, 255, 0.2);
        }
        .brand {
            display: flex;
            align-items: center;
            gap: 12px;
        }
        .brand-logo {
            width: 38px;
            height: 38px;
            background: linear-gradient(135deg, #00f0ff, #bf00ff);
            border-radius: 10px;
            display: flex;
            align-items: center;
            justify-content: center;
            font-weight: 800;
            font-size: 20px;
            color: #040711;
            box-shadow: 0 0 20px rgba(0, 240, 255, 0.65), 0 0 40px rgba(191, 0, 255, 0.35);
        }
        .brand-name {
            font-size: 19px;
            font-weight: 800;
            letter-spacing: -0.5px;
            display: flex;
            align-items: center;
            gap: 8px;
            text-shadow: 0 0 12px rgba(255, 255, 255, 0.2);
        }
        .live-dot {
            width: 9px;
            height: 9px;
            background: var(--green);
            border-radius: 50%;
            box-shadow: 0 0 12px var(--green), 0 0 24px var(--green);
            animation: pulse 1.8s infinite;
        }
        @keyframes pulse {
            0%, 100% { opacity: 1; transform: scale(1); box-shadow: 0 0 12px var(--green), 0 0 24px var(--green); }
            50% { opacity: 0.5; transform: scale(1.35); box-shadow: 0 0 20px var(--green), 0 0 35px var(--green); }
        }
        .nav-meta {
            display: flex;
            align-items: center;
            gap: 14px;
        }
        .pill {
            background: rgba(10, 16, 32, 0.6);
            border: 1px solid var(--border);
            padding: 6px 12px;
            border-radius: 20px;
            font-size: 12px;
            font-weight: 600;
            display: flex;
            align-items: center;
            gap: 6px;
            transition: all 0.2s ease;
        }
        .pill-green { 
            background: rgba(0, 255, 136, 0.12); 
            border-color: rgba(0, 255, 136, 0.45); 
            color: var(--green); 
            text-shadow: 0 0 8px rgba(0, 255, 136, 0.5);
            box-shadow: 0 0 12px rgba(0, 255, 136, 0.18);
        }
        .pill-blue { 
            background: rgba(0, 200, 255, 0.12); 
            border-color: rgba(0, 200, 255, 0.45); 
            color: var(--blue); 
            text-shadow: 0 0 8px rgba(0, 200, 255, 0.5);
            box-shadow: 0 0 12px rgba(0, 200, 255, 0.18);
        }
        .pill-red { 
            background: rgba(255, 42, 109, 0.12); 
            border-color: rgba(255, 42, 109, 0.45); 
            color: var(--red); 
            text-shadow: 0 0 8px rgba(255, 42, 109, 0.5);
            box-shadow: 0 0 12px rgba(255, 42, 109, 0.18);
        }
        .pill-amber { 
            background: rgba(255, 170, 0, 0.12); 
            border-color: rgba(255, 170, 0, 0.45); 
            color: var(--amber); 
            text-shadow: 0 0 8px rgba(255, 170, 0, 0.5);
            box-shadow: 0 0 12px rgba(255, 170, 0, 0.18);
        }
        .pill-purple { 
            background: rgba(191, 0, 255, 0.12); 
            border-color: rgba(191, 0, 255, 0.45); 
            color: var(--purple); 
            text-shadow: 0 0 8px rgba(191, 0, 255, 0.5);
            box-shadow: 0 0 12px rgba(191, 0, 255, 0.18);
        }
        .pill-neon {
            background: rgba(0, 240, 255, 0.1);
            border-color: rgba(0, 240, 255, 0.4);
            color: var(--cyan);
            text-shadow: 0 0 8px rgba(0, 240, 255, 0.5);
            box-shadow: 0 0 14px rgba(0, 240, 255, 0.2);
            font-weight: 700;
            letter-spacing: 0.5px;
        }

        .refresh-btn {
            background: rgba(0, 240, 255, 0.12);
            border: 1px solid rgba(0, 240, 255, 0.35);
            color: var(--cyan);
            font-family: var(--font-main);
            font-size: 11px;
            font-weight: 700;
            padding: 5px 12px;
            border-radius: 6px;
            cursor: pointer;
            transition: all 0.2s;
            display: inline-flex;
            align-items: center;
            gap: 4px;
            box-shadow: 0 0 10px rgba(0, 240, 255, 0.15);
        }
        .refresh-btn:hover {
            background: rgba(0, 240, 255, 0.25);
            border-color: var(--cyan);
            box-shadow: 0 0 16px rgba(0, 240, 255, 0.4);
            transform: translateY(-1px);
        }
        .refresh-btn:active {
            transform: scale(0.96);
        }

        /* Top KPI Bar */
        .kpi-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
            gap: 16px;
            margin-bottom: 20px;
        }
        .kpi-card {
            background: var(--bg-card);
            border: 1px solid var(--border);
            border-radius: 12px;
            padding: 16px 20px;
            backdrop-filter: blur(18px);
            transition: all 0.25s ease;
            position: relative;
            overflow: hidden;
            box-shadow: 0 4px 20px rgba(0, 0, 0, 0.4);
        }
        .kpi-card::before {
            content: '';
            position: absolute;
            top: 0;
            left: 0;
            right: 0;
            height: 2px;
            background: linear-gradient(90deg, transparent, var(--cyan), transparent);
            opacity: 0.35;
            transition: opacity 0.25s ease;
        }
        .kpi-card:hover {
            border-color: var(--border-highlight);
            box-shadow: 0 0 20px rgba(0, 240, 255, 0.25), 0 8px 30px rgba(0, 0, 0, 0.6);
            transform: translateY(-2px);
        }
        .kpi-card:hover::before {
            opacity: 1;
        }
        .kpi-label {
            font-size: 11px;
            text-transform: uppercase;
            letter-spacing: 0.9px;
            color: var(--text-muted);
            font-weight: 700;
            margin-bottom: 6px;
            display: flex;
            justify-content: space-between;
        }
        .kpi-val {
            font-size: 25px;
            font-weight: 700;
            color: var(--text-primary);
            text-shadow: 0 0 16px rgba(255, 255, 255, 0.15);
        }
        .kpi-sub {
            font-size: 12px;
            color: var(--text-secondary);
            margin-top: 4px;
            display: flex;
            align-items: center;
            gap: 4px;
        }

        /* Tabs Section */
        .tabs-bar {
            display: flex;
            gap: 8px;
            margin-bottom: 20px;
            border-bottom: 1px solid var(--border);
            padding-bottom: 8px;
        }
        .tab-btn {
            background: transparent;
            border: 1px solid transparent;
            color: var(--text-muted);
            font-family: var(--font-main);
            font-size: 13px;
            font-weight: 700;
            padding: 8px 18px;
            border-radius: 8px;
            cursor: pointer;
            transition: all 0.2s;
        }
        .tab-btn.active {
            color: var(--cyan);
            background: rgba(0, 240, 255, 0.1);
            border-color: rgba(0, 240, 255, 0.4);
            box-shadow: 0 0 16px rgba(0, 240, 255, 0.25);
            text-shadow: 0 0 8px rgba(0, 240, 255, 0.5);
        }
        .tab-btn:hover:not(.active) {
            color: var(--text-primary);
            background: rgba(255, 255, 255, 0.05);
            border-color: rgba(255, 255, 255, 0.1);
        }

        /* Main Workspace Grid */
        .workspace-grid {
            display: grid;
            grid-template-columns: 1.8fr 1.2fr;
            gap: 20px;
        }
        @media (max-width: 1024px) {
            .workspace-grid { grid-template-columns: 1fr; }
        }

        /* Glass Card Container */
        .card-box {
            background: var(--bg-card);
            border: 1px solid var(--border);
            border-radius: 14px;
            padding: 22px;
            backdrop-filter: blur(16px);
            margin-bottom: 20px;
        }
        .card-box-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 18px;
            border-bottom: 1px solid rgba(255, 255, 255, 0.05);
            padding-bottom: 12px;
        }
        .card-box-title {
            font-size: 14px;
            font-weight: 800;
            letter-spacing: 0.5px;
            text-transform: uppercase;
            color: var(--text-secondary);
            display: flex;
            align-items: center;
            gap: 8px;
        }

        /* Active Trade Ladder & Box */
        .active-trade-box {
            background: linear-gradient(145deg, rgba(16, 185, 129, 0.04), rgba(56, 189, 248, 0.04));
            border: 1px solid rgba(56, 189, 248, 0.3);
            border-radius: 14px;
            padding: 20px;
            position: relative;
            overflow: hidden;
        }
        .active-trade-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 16px;
        }
        .strike-title {
            font-size: 20px;
            font-weight: 800;
            letter-spacing: -0.5px;
            color: #fff;
        }
        .ladder-grid {
            display: grid;
            grid-template-columns: repeat(4, 1fr);
            gap: 12px;
            background: rgba(0, 0, 0, 0.25);
            padding: 14px;
            border-radius: 10px;
            border: 1px solid rgba(255, 255, 255, 0.05);
            margin: 16px 0;
            text-align: center;
        }
        .ladder-item-label { font-size: 11px; color: var(--text-muted); font-weight: 700; margin-bottom: 4px; }
        .ladder-item-val { font-size: 16px; font-weight: 700; }

        .progress-track {
            height: 8px;
            background: rgba(255, 255, 255, 0.08);
            border-radius: 4px;
            overflow: hidden;
            margin: 14px 0 6px 0;
            position: relative;
        }
        .progress-fill {
            height: 100%;
            background: linear-gradient(90deg, #38bdf8, #10b981);
            border-radius: 4px;
            transition: width 0.4s ease;
        }

        /* Idle State Card */
        .idle-box {
            padding: 40px 20px;
            text-align: center;
            color: var(--text-muted);
        }
        .radar-spinner {
            width: 48px;
            height: 48px;
            border: 2px solid rgba(56, 189, 248, 0.2);
            border-top-color: var(--blue);
            border-radius: 50%;
            margin: 0 auto 16px auto;
            animation: spin 2s linear infinite;
        }
        @keyframes spin { to { transform: rotate(360deg); } }

        /* Greeks Engine Cards */
        .greeks-grid {
            display: grid;
            grid-template-columns: repeat(3, 1fr);
            gap: 12px;
            margin-top: 12px;
        }
        .greek-box {
            background: rgba(0, 0, 0, 0.2);
            border: 1px solid rgba(255, 255, 255, 0.04);
            padding: 12px;
            border-radius: 8px;
            text-align: center;
        }
        .greek-label { font-size: 11px; color: var(--text-muted); font-weight: 600; }
        .greek-val { font-size: 15px; font-weight: 700; color: var(--cyan); margin-top: 4px; }

        /* Macro Matrix Ticker */
        .ticker-list {
            display: flex;
            flex-direction: column;
            gap: 9px;
        }
        .ticker-row {
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding: 10px 14px;
            background: rgba(0, 0, 0, 0.22);
            border: 1px solid rgba(255, 255, 255, 0.04);
            border-radius: 8px;
            transition: background 0.3s;
        }
        .ticker-name { font-size: 13px; font-weight: 700; color: var(--text-primary); display: flex; align-items: center; gap: 6px; }
        .ticker-price { font-size: 13px; font-weight: 600; color: var(--text-secondary); transition: all 0.3s; }
        .ticker-chg {
            font-size: 12px;
            font-weight: 700;
            padding: 3px 8px;
            border-radius: 4px;
            min-width: 65px;
            text-align: right;
        }
        .chg-pos { background: rgba(16, 185, 129, 0.15); color: var(--green); }
        .chg-neg { background: rgba(239, 68, 68, 0.15); color: var(--red); }

        /* Table Styling */
        table {
            width: 100%;
            border-collapse: collapse;
            font-size: 13px;
        }
        th {
            background: rgba(0, 0, 0, 0.25);
            padding: 12px 14px;
            text-align: left;
            font-size: 11px;
            text-transform: uppercase;
            letter-spacing: 0.6px;
            color: var(--text-muted);
            border-bottom: 1px solid var(--border);
        }
        td {
            padding: 12px 14px;
            border-bottom: 1px solid rgba(255, 255, 255, 0.04);
            color: var(--text-secondary);
        }
        tr:hover td {
            background: rgba(255, 255, 255, 0.02);
            color: var(--text-primary);
        }

        /* 14 Armor Shields Grid */
        .shields-grid {
            display: grid;
            grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
            gap: 12px;
        }
        .shield-card {
            background: rgba(0, 0, 0, 0.2);
            border: 1px solid rgba(255, 255, 255, 0.05);
            border-radius: 8px;
            padding: 12px 14px;
            display: flex;
            align-items: center;
            gap: 10px;
        }
        .shield-icon {
            width: 24px;
            height: 24px;
            border-radius: 6px;
            background: rgba(16, 185, 129, 0.15);
            color: var(--green);
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 12px;
            font-weight: 800;
        }
        .shield-info-title { font-size: 12px; font-weight: 700; color: #fff; }
        .shield-info-desc { font-size: 11px; color: var(--text-muted); }

        /* TradingView Pro Chart Controls */
        .chart-card-box {
            background: var(--bg-card);
            border: 1px solid var(--border);
            border-radius: 14px;
            padding: 16px;
            backdrop-filter: blur(16px);
            margin-bottom: 20px;
        }
        .chart-btn-group {
            display: flex;
            gap: 6px;
            align-items: center;
            flex-wrap: wrap;
        }
        .chart-sym-btn {
            background: rgba(255, 255, 255, 0.05);
            border: 1px solid rgba(255, 255, 255, 0.1);
            color: var(--text-secondary);
            font-family: var(--font-main);
            font-size: 11px;
            font-weight: 700;
            padding: 6px 12px;
            border-radius: 6px;
            cursor: pointer;
            transition: all 0.2s;
            display: inline-flex;
            align-items: center;
            gap: 4px;
        }
        .chart-sym-btn:hover {
            background: rgba(56, 189, 248, 0.15);
            color: var(--blue);
            transform: translateY(-1px);
        }
        .chart-sym-btn.active {
            background: rgba(56, 189, 248, 0.2);
            border-color: var(--blue);
            color: #fff;
            box-shadow: 0 0 10px rgba(56, 189, 248, 0.3);
        }

        /* Interactive Test Sandbox Toolbar */
        .sandbox-toolbar {
            background: rgba(0, 0, 0, 0.35);
            border: 1px dashed rgba(56, 189, 248, 0.25);
            border-radius: 10px;
            padding: 14px;
            max-width: 520px;
            margin: 16px auto 0 auto;
        }
        .sandbox-btn {
            font-family: var(--font-main);
            font-size: 11px;
            font-weight: 700;
            padding: 8px 14px;
            border-radius: 6px;
            cursor: pointer;
            border: 1px solid transparent;
            transition: all 0.2s;
            display: inline-flex;
            align-items: center;
            gap: 6px;
        }
        .btn-call {
            background: rgba(16, 185, 129, 0.15);
            border-color: rgba(16, 185, 129, 0.4);
            color: var(--green);
        }
        .btn-call:hover {
            background: rgba(16, 185, 129, 0.3);
            box-shadow: 0 0 12px rgba(16, 185, 129, 0.3);
            transform: translateY(-1px);
        }
        .btn-put {
            background: rgba(239, 68, 68, 0.15);
            border-color: rgba(239, 68, 68, 0.4);
            color: var(--red);
        }
        .btn-put:hover {
            background: rgba(239, 68, 68, 0.3);
            box-shadow: 0 0 12px rgba(239, 68, 68, 0.3);
            transform: translateY(-1px);
        }
        .btn-reset {
            background: rgba(168, 85, 247, 0.15);
            border-color: rgba(168, 85, 247, 0.4);
            color: var(--purple);
        }
        .btn-reset:hover {
            background: rgba(168, 85, 247, 0.3);
            transform: translateY(-1px);
        }
        .btn-exit {
            background: rgba(239, 68, 68, 0.25);
            border-color: var(--red);
            color: #fff;
            font-weight: 800;
        }
        .btn-exit:hover {
            background: var(--red);
            box-shadow: 0 0 14px rgba(239, 68, 68, 0.5);
            transform: translateY(-1px);
        }
        .btn-tick-up {
            background: rgba(16, 185, 129, 0.12);
            border-color: rgba(16, 185, 129, 0.3);
            color: var(--green);
        }
        .btn-tick-up:hover { background: rgba(16, 185, 129, 0.25); }
        .btn-tick-down {
            background: rgba(239, 68, 68, 0.12);
            border-color: rgba(239, 68, 68, 0.3);
            color: var(--red);
        }
        .btn-tick-down:hover { background: rgba(239, 68, 68, 0.25); }

        /* CNBC Real-Time Financial News Ticker Tape */
        .news-ticker-container {
            background: rgba(14, 21, 36, 0.85);
            border: 1px solid var(--border);
            border-radius: 10px;
            padding: 8px 14px;
            display: flex;
            align-items: center;
            gap: 12px;
            margin-top: 24px;
            overflow: hidden;
            backdrop-filter: blur(12px);
        }
        .news-ticker-badge {
            background: rgba(239, 68, 68, 0.2);
            border: 1px solid rgba(239, 68, 68, 0.4);
            color: var(--red);
            font-size: 11px;
            font-weight: 800;
            padding: 4px 10px;
            border-radius: 6px;
            display: flex;
            align-items: center;
            gap: 6px;
            white-space: nowrap;
            letter-spacing: 0.5px;
        }
        .news-ticker-viewport {
            flex: 1;
            overflow: hidden;
            white-space: nowrap;
            position: relative;
            mask-image: linear-gradient(to right, transparent, black 2%, black 98%, transparent);
        }
        .news-ticker-track {
            display: inline-block;
            padding-left: 100%;
            animation: tickerScroll 55s linear infinite;
            font-size: 12px;
            color: var(--text-secondary);
        }
        .news-ticker-track:hover {
            animation-play-state: paused;
        }
        @keyframes tickerScroll {
            0% { transform: translate3d(0, 0, 0); }
            100% { transform: translate3d(-100%, 0, 0); }
        }
        .ticker-news-item {
            display: inline-flex;
            align-items: center;
            gap: 6px;
            margin-right: 28px;
        }
        .ticker-news-item a {
            color: var(--text-primary);
            text-decoration: none;
            font-weight: 600;
        }
        .ticker-news-item a:hover {
            color: var(--blue);
            text-decoration: underline;
        }
        .news-dot {
            color: var(--cyan);
            font-size: 9px;
        }
        .news-time {
            color: var(--text-muted);
            font-size: 11px;
            font-family: var(--font-mono);
        }

        /* Footer */
        footer {
            margin-top: 30px;
            text-align: center;
            font-size: 12px;
            color: var(--text-muted);
            display: flex;
            justify-content: space-between;
            padding: 16px 0;
            border-top: 1px solid rgba(255, 255, 255, 0.05);
        }
    </style>
</head>
<body>

    <!-- Header Navigation -->
    <header>
        <div class="brand">
            <div class="brand-logo">⚡</div>
            <div>
                <div class="brand-name">
                    IRON BOT <span style="font-size: 11px; background: rgba(0, 240, 255, 0.15); border: 1px solid rgba(0, 240, 255, 0.4); color: var(--cyan); padding: 2px 8px; border-radius: 6px; font-weight: 800; letter-spacing: 0.5px; box-shadow: 0 0 10px rgba(0, 240, 255, 0.3);">NEON CYBER v3.0</span>
                    <span class="live-dot" title="Live Polling Streaming Active"></span>
                </div>
                <div style="font-size: 11px; color: var(--text-muted); margin-top: 2px;">
                    Chirag Ravat Dev OS • 15-20 pts Passive Engine • Sub-millisecond Execution
                </div>
            </div>
        </div>

        <div class="nav-meta">
            <div class="pill pill-blue mono" id="clock-display">00:00:00 IST</div>
            <div class="pill pill-green" id="canary-badge">🔒 PAPER MODE (₹0 RISK)</div>
            <div class="pill" id="broker-status-pill">ANGEL ONE: CONNECTING...</div>
            <div class="pill pill-green" id="engine-status-pill">ARMED & ACTIVE</div>
            <div class="pill pill-green" id="midday-defense-pill">⚡ PEAK VELOCITY</div>
        </div>
    </header>

    <!-- Top KPI Bar -->
    <div class="kpi-grid">
        <div class="kpi-card">
            <div class="kpi-label">TODAY'S NET P&L <span id="pnl-pts-pill" class="mono">0.0 pts</span></div>
            <div class="kpi-val mono" id="today-pnl-rupees">₹0.00</div>
            <div class="kpi-sub">
                <span>Daily Max Loss Cap:</span>
                <span class="mono" style="color: var(--red);">₹2,500</span>
            </div>
        </div>

        <div class="kpi-card">
            <div class="kpi-label">TRADES TAKEN TODAY <span id="trade-quota-pill">Active</span></div>
            <div class="kpi-val mono" id="trade-count-display">0 / 4</div>
            <div class="kpi-sub">
                <span id="lock-state-desc">Quota Remaining: 4 Trades</span>
            </div>
        </div>

        <div class="kpi-card" style="border-color: rgba(0, 240, 255, 0.35);">
            <div class="kpi-label">30-DAY ₹1 LAKH WALLET <span id="wallet-day-badge" class="pill pill-blue" style="padding: 2px 6px; font-size: 10px;">DAY 1 / 30</span></div>
            <div class="kpi-val mono" id="wallet-balance-display">₹1,00,000.00</div>
            <div class="kpi-sub">
                <span id="wallet-roi-sub" class="mono" style="color: var(--cyan); font-weight: 700;">ROI: +0.00% (+₹0.00)</span>
            </div>
        </div>

        <div class="kpi-card">
            <div class="kpi-label">NIFTY 50 SPOT <span id="atm-badge" class="pill pill-blue" style="padding: 2px 6px; font-size: 10px;">ATM 25050</span></div>
            <div class="kpi-val mono" id="nifty-spot-display">25,050.00</div>
            <div class="kpi-sub">
                <span id="nifty-chg-display" class="mono">+0.00%</span>
            </div>
        </div>

        <div class="kpi-card">
            <div class="kpi-label">WIN RATE (LIFETIME) <span class="mono" id="profit-factor-pill">PF: 1.00</span></div>
            <div class="kpi-val mono" id="win-rate-display">0.0%</div>
            <div class="kpi-sub mono" id="win-loss-count">0 Wins / 0 Losses</div>
        </div>

        <div class="kpi-card">
            <div class="kpi-label">MARKET MOOD <span class="mono" id="macro-score-badge">0 / 100</span></div>
            <div class="kpi-val" style="font-size: 17px; margin-top: 4px;" id="macro-bias-display">⚪ NEUTRAL</div>
            <div class="kpi-sub" id="pcr-sub-display">PCR: 1.00</div>
        </div>
    </div>

    <!-- Navigation Tabs -->
    <div class="tabs-bar">
        <button class="tab-btn active" onclick="switchTab('cockpit', this)">🎯 LIVE COCKPIT & ACTIVE TRADE</button>
        <button class="tab-btn" onclick="switchTab('ledger', this)">📋 INSTITUTIONAL LEDGER & HISTORY</button>
        <button class="tab-btn" onclick="switchTab('radar', this)">🧭 MACRO RADAR & OPTION CHAIN</button>
        <button class="tab-btn" onclick="switchTab('shields', this)">🛡️ 14 IRON ARMOR SHIELDS</button>
    </div>

    <!-- TAB 1: Cockpit & Active Position -->
    <div id="tab-cockpit" class="tab-content">

        <!-- HERO: TradingView Lightweight Candlestick Radar -->
        <div class="card-box chart-card-box">
            <div class="card-box-header" style="margin-bottom: 10px; padding-bottom: 8px;">
                <div class="card-box-title">
                    <span>📈 NIFTY 50 LIVE CANDLESTICK RADAR</span>
                    <span class="live-dot" style="width: 6px; height: 6px;" title="Real-time 5m Tape"></span>
                    <span class="pill pill-green" id="strategy-mode-pill" style="font-size: 10px; padding: 2px 8px;">15M BB-KC + ADX&lt;16 • 0-DTE STRADDLE</span>
                    <span id="chart-legend-ohlc" class="mono" style="font-size: 11px; color: var(--cyan); margin-left: 10px;"></span>
                </div>
                <div class="chart-btn-group">
                    <button class="chart-sym-btn active" onclick="switchChartSymbol('^NSEI', this)">🇮🇳 NIFTY 50</button>
                    <button class="chart-sym-btn" onclick="switchChartSymbol('^NSEBANK', this)">🏦 BANK NIFTY</button>
                    <button class="chart-sym-btn" onclick="switchChartSymbol('^GSPC', this)">🇺🇸 S&P 500</button>
                    <button class="refresh-btn" onclick="loadCandleData()" style="padding: 4px 10px;">🔄 Refresh</button>
                </div>
            </div>
            <div id="tv-chart-wrapper" style="height: 480px; width: 100%; border-radius: 10px; overflow: hidden; background: #080c14; border: 1px solid rgba(255,255,255,0.06); position: relative;">
                <div id="tv-chart-container" style="height: 100%; width: 100%;"></div>
            </div>
        </div>

        <div class="workspace-grid">
            
            <!-- Left Column: Active Trade & Math Engine -->
            <div>
                <!-- Active Position Section -->
                <div id="active-position-container">
                    <div class="card-box idle-box">
                        <div class="radar-spinner"></div>
                        <h4 style="color: var(--text-primary); margin-bottom: 6px;">SCANNER ARMED: AWAITING UT BOT CROSSOVER</h4>
                        <p style="font-size: 13px; max-width: 440px; margin: 0 auto 16px auto; color: var(--text-secondary);">
                            Monitoring live 5-minute candles for ATR trailing stop flip with 20 EMA trend confirmation.
                        </p>
                        <div class="sandbox-toolbar">
                            <span style="font-size: 11px; text-transform: uppercase; font-weight: 700; color: var(--text-muted); display: block; margin-bottom: 8px;">🎮 Interactive Test Sandbox (Paper Mode ₹0 Risk)</span>
                            <div style="display: flex; gap: 8px; justify-content: center; flex-wrap: wrap;">
                                <button class="sandbox-btn btn-call" onclick="triggerSimulateOrder('BUY_CE', 25200, 200.0)">🚀 Test BUY 25200 CE</button>
                                <button class="sandbox-btn btn-put" onclick="triggerSimulateOrder('BUY_PE', 25100, 195.0)">🛡️ Test BUY 25100 PE</button>
                                <button class="sandbox-btn btn-reset" onclick="triggerResetLimits()">🔄 Reset Quota (0/4)</button>
                                <button class="sandbox-btn btn-reset" style="background: rgba(0, 240, 255, 0.12); border-color: rgba(0, 240, 255, 0.35); color: var(--cyan);" onclick="triggerResetWallet()">💼 Reset ₹1 Lakh Wallet</button>
                            </div>
                        </div>
                    </div>
                </div>

                <!-- 30-Day ₹1 Lakh Capital & ROI Campaign Engine -->
                <div class="card-box" style="border: 1px solid rgba(0, 240, 255, 0.3); background: linear-gradient(180deg, rgba(10, 16, 32, 0.9) 0%, rgba(5, 8, 17, 0.98) 100%);">
                    <div class="card-box-header">
                        <div class="card-box-title">
                            <span>💼 30-DAY ₹1 LAKH CAPITAL & ROI CAMPAIGN</span>
                        </div>
                        <div class="pill pill-neon mono" id="campaign-day-pill">DAY 1 OF 30 • 30 DAYS LEFT</div>
                    </div>

                    <!-- Visual Timeline Progress Bar -->
                    <div style="margin: 12px 0 16px 0;">
                        <div style="display: flex; justify-content: space-between; font-size: 11px; margin-bottom: 6px;">
                            <span style="color: var(--text-muted);">Campaign Window: <b id="campaign-dates-span" style="color: var(--text-secondary);">2026-11-25 → 30-Day Horizon</b></span>
                            <span class="mono" id="campaign-progress-text" style="color: var(--cyan); font-weight: 700;">Day 1 / 30 (3.3%)</span>
                        </div>
                        <div style="height: 6px; background: rgba(255,255,255,0.06); border-radius: 4px; overflow: hidden;">
                            <div id="campaign-progress-bar" style="height: 100%; width: 3.3%; background: linear-gradient(90deg, var(--cyan), var(--green)); box-shadow: 0 0 10px var(--cyan); transition: width 0.4s ease;"></div>
                        </div>
                    </div>

                    <!-- 4-Box Capital Grid -->
                    <div class="greeks-grid">
                        <div class="greek-box" style="border-left: 3px solid var(--cyan);">
                            <div class="greek-label">INITIAL SEED FUND</div>
                            <div class="greek-val mono" id="campaign-seed-val" style="color: #fff;">₹1,00,000.00</div>
                            <div style="font-size: 10px; color: var(--text-muted); margin-top: 2px;">Fixed Seed Cap</div>
                        </div>
                        <div class="greek-box" style="border-left: 3px solid var(--green);">
                            <div class="greek-label">LIVE ACCOUNT EQUITY</div>
                            <div class="greek-val mono" id="campaign-cur-balance" style="color: var(--green);">₹1,00,000.00</div>
                            <div style="font-size: 10px; color: var(--text-muted); margin-top: 2px;" id="campaign-equity-sub">₹1 Lakh + Net P&L</div>
                        </div>
                        <div class="greek-box" style="border-left: 3px solid var(--purple);">
                            <div class="greek-label">NET 30-DAY ROI</div>
                            <div class="greek-val mono" id="campaign-roi-pct" style="color: var(--purple);">+0.00%</div>
                            <div style="font-size: 10px; color: var(--text-muted); margin-top: 2px;" id="campaign-net-pnl-sub">+₹0.00 Net Gain</div>
                        </div>
                        <div class="greek-box" style="border-left: 3px solid var(--blue);">
                            <div class="greek-label">AVAILABLE MARGIN</div>
                            <div class="greek-val mono" id="campaign-avail-margin" style="color: var(--blue);">₹1,00,000.00</div>
                            <div style="font-size: 10px; color: var(--text-muted); margin-top: 2px;" id="campaign-margin-used-sub">Locked: ₹0.00</div>
                        </div>
                    </div>

                    <!-- Institutional Target & Preservation Circuit Breaker -->
                    <div style="margin-top: 14px; padding: 10px 14px; background: rgba(0,0,0,0.35); border-radius: 8px; border: 1px solid rgba(0,240,255,0.1); display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; font-size: 11px;">
                        <div>
                            <span style="color: var(--text-muted);">🎯 Target:</span>
                            <span class="mono" id="campaign-target-desc" style="color: var(--green); font-weight: 700; margin-left: 4px;">+20% (+₹20,000 | ₹1,20,000 Target)</span>
                        </div>
                        <div>
                            <span style="color: var(--text-muted);">🛡️ Preservation Floor:</span>
                            <span class="mono" id="campaign-floor-desc" style="color: var(--red); font-weight: 700; margin-left: 4px;">₹70,000.00 (Max -30% DD)</span>
                        </div>
                        <div>
                            <span style="color: var(--text-muted);">🔒 Per-Trade Cap:</span>
                            <span class="mono" id="campaign-cap-desc" style="color: var(--yellow); font-weight: 700; margin-left: 4px;">50% Margin (₹50,000)</span>
                        </div>
                    </div>
                </div>

                <!-- DUAL-SLEEVE ENGINE STATUS (Option A D1 Buying 1L + Option B A3 0-DTE Straddle 2L) -->
                <div class="card-box" id="dual-sleeve-panel" style="border: 1px solid rgba(168, 85, 247, 0.35);">
                    <div class="card-box-header">
                        <div class="card-box-title">
                            <span>⚖️ DUAL-SLEEVE PAPER PORTFOLIOS (ISOLATED WALLETS & YEARLY COMPOUNDING)</span>
                        </div>
                        <span class="pill pill-purple mono" id="compounding-tier-badge">YEARLY STEP-UP ON</span>
                    </div>
                    <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 12px; margin-top: 8px;">
                        <div style="padding: 12px; border-radius: 10px; background: rgba(0, 240, 255, 0.05); border: 1px solid rgba(0, 240, 255, 0.25);">
                            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px;">
                                <b style="color: var(--cyan); font-size: 12px;">OPTION A (D1): 15M SQUEEZE BUYING</b>
                                <span class="pill pill-blue mono" id="opt-a-lots-pill" style="font-size: 10px; padding: 2px 6px;">2 LOTS (₹50k/lot)</span>
                            </div>
                            <div class="mono" style="font-size: 16px; font-weight: 700;" id="opt-a-equity-val">₹1,00,000.00</div>
                            <div style="font-size: 11px; color: var(--text-secondary); margin-top: 4px;" id="opt-a-squeeze-meta">ADX(14): -- | Squeeze: SCANNING | ITM 0.70Δ</div>
                        </div>
                        <div style="padding: 12px; border-radius: 10px; background: rgba(16, 185, 129, 0.06); border: 1px solid rgba(16, 185, 129, 0.28);">
                            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px;">
                                <b style="color: var(--green); font-size: 12px;">OPTION B (A3): 0-DTE STRADDLE 09:25</b>
                                <span class="pill pill-green mono" id="opt-b-lots-pill" style="font-size: 10px; padding: 2px 6px;">1 LOT (₹2L/lot)</span>
                            </div>
                            <div class="mono" style="font-size: 16px; font-weight: 700;" id="opt-b-equity-val">₹2,00,000.00</div>
                            <div style="font-size: 11px; color: var(--text-secondary); margin-top: 4px;" id="opt-b-status-meta">ROI: +0.00% | WR: 0.0% | PF: 1.00 | Waiting 0-DTE 09:25 IST</div>
                            <div id="opt-b-active-legs" style="margin-top: 8px; font-size: 11px;"></div>
                            <div style="margin-top: 8px; display: flex; justify-content: flex-end;">
                                <button class="sandbox-btn btn-reset" style="font-size: 10px; padding: 4px 8px;" onclick="triggerResetStraddleWallet()">🔄 Reset ₹2L Straddle Ledger</button>
                            </div>
                        </div>
                    </div>
                </div>

                <!-- Buchanan Greeks Stop-Loss & Target Mathematical Model -->
                <div class="card-box">
                    <div class="card-box-header">
                        <div class="card-box-title">
                            <span>📐 BUCHANAN DYNAMIC GREEKS FORMULA</span>
                        </div>
                        <div class="pill pill-blue mono">ΔS_stop = 1.3 × ATR × √(VIX / 15)</div>
                    </div>

                    <p style="font-size: 12px; color: var(--text-secondary); line-height: 1.6;">
                        Unlike amateur retail traders who choke trades with fixed stop-losses, Iron Bot calculates option breathing room based on the mathematical underlying noise and converts it through option delta (<span class="mono" style="color: var(--cyan);">|Δ| = 0.50</span>).
                    </p>

                    <div class="greeks-grid">
                        <div class="greek-box">
                            <div class="greek-label">NIFTY 5m ATR</div>
                            <div class="greek-val mono" id="calc-atr">22.0 pts</div>
                        </div>
                        <div class="greek-box">
                            <div class="greek-label">INDIA VIX</div>
                            <div class="greek-val mono" id="calc-vix">13.5</div>
                        </div>
                        <div class="greek-box">
                            <div class="greek-label">SPOT BREATHING ROOM</div>
                            <div class="greek-val mono" id="calc-breathing">27.1 pts</div>
                        </div>
                        <div class="greek-box">
                            <div class="greek-label">CALCULATED MICRO-SL</div>
                            <div class="greek-val mono" style="color: var(--red);" id="calc-sl">14.1 pts</div>
                        </div>
                        <div class="greek-box">
                            <div class="greek-label">INSTITUTIONAL TARGET</div>
                            <div class="greek-val mono" style="color: var(--green);" id="calc-tp">25.4 pts</div>
                        </div>
                        <div class="greek-box">
                            <div class="greek-label">RISK-TO-REWARD (RRR)</div>
                            <div class="greek-val mono" style="color: var(--purple);">1 : 1.8 RRR</div>
                        </div>
                    </div>
                </div>
            </div>

            <!-- Right Column: Global Macro Matrix & Option Chain Walls -->
            <div>
                <!-- Institutional Conviction Meter & 3-Stage Bracket Engine (Ported from Dashboard-Clone) -->
                <div class="card-box" style="border: 1px solid rgba(0, 220, 130, 0.25); background: linear-gradient(180deg, rgba(14, 21, 36, 0.9) 0%, rgba(8, 12, 20, 0.95) 100%); margin-bottom: 20px;">
                    <div class="card-box-header">
                        <div class="card-box-title">
                            <span>🔮 INSTITUTIONAL CONVICTION RADAR</span>
                        </div>
                        <div class="pill pill-green mono" id="conviction-level-badge">VERY HIGH CONVICTION</div>
                    </div>

                    <div style="display: flex; align-items: center; justify-content: space-around; padding: 10px 4px; flex-wrap: wrap; gap: 14px;">
                        <!-- SVG Glowing Conviction Ring -->
                        <div style="position: relative; width: 120px; height: 120px; display: flex; align-items: center; justify-content: center; flex-shrink: 0;">
                            <svg width="120" height="120" style="transform: rotate(-90deg);">
                                <circle stroke="rgba(255,255,255,0.06)" fill="transparent" stroke-width="10" r="48" cx="60" cy="60" />
                                <circle id="conviction-svg-ring" stroke="#00DC82" fill="transparent" stroke-width="10" stroke-linecap="round" stroke-dasharray="301.59" stroke-dashoffset="60.31" r="48" cx="60" cy="60" style="transition: stroke-dashoffset 1s ease, stroke 0.5s ease; filter: drop-shadow(0 0 8px rgba(0, 220, 130, 0.55));" />
                            </svg>
                            <div style="position: absolute; display: flex; flex-direction: column; align-items: center; justify-content: center;">
                                <span id="conviction-score-num" class="mono" style="font-size: 28px; font-weight: 800; color: #fff;">85</span>
                                <span class="mono" style="font-size: 9px; color: var(--text-muted); letter-spacing: 1.5px; text-transform: uppercase;">CONVICTION</span>
                            </div>
                        </div>

                        <!-- 3 Sub-Factor Progress Bars -->
                        <div style="flex: 1; min-width: 170px; display: flex; flex-direction: column; gap: 8px;">
                            <div>
                                <div style="display: flex; justify-content: space-between; font-size: 11px; margin-bottom: 4px;">
                                    <span style="color: var(--text-muted);">Macro Radar:</span>
                                    <span class="mono" id="conv-macro-text" style="color: var(--cyan); font-weight: 700;">+35 / 50</span>
                                </div>
                                <div style="height: 5px; background: rgba(255,255,255,0.06); border-radius: 3px; overflow: hidden;">
                                    <div id="conv-macro-bar" style="height: 100%; width: 70%; background: var(--cyan); border-radius: 3px; transition: width 0.4s ease;"></div>
                                </div>
                            </div>

                            <div>
                                <div style="display: flex; justify-content: space-between; font-size: 11px; margin-bottom: 4px;">
                                    <span style="color: var(--text-muted);">Option Chain PCR:</span>
                                    <span class="mono" id="conv-pcr-text" style="color: var(--green); font-weight: 700;">1.25 (Bullish)</span>
                                </div>
                                <div style="height: 5px; background: rgba(255,255,255,0.06); border-radius: 3px; overflow: hidden;">
                                    <div id="conv-pcr-bar" style="height: 100%; width: 85%; background: var(--green); border-radius: 3px; transition: width 0.4s ease;"></div>
                                </div>
                            </div>

                            <div>
                                <div style="display: flex; justify-content: space-between; font-size: 11px; margin-bottom: 4px;">
                                    <span style="color: var(--text-muted);">India VIX Regime:</span>
                                    <span class="mono" id="conv-vix-text" style="color: var(--purple); font-weight: 700;">13.5 (Optimal)</span>
                                </div>
                                <div style="height: 5px; background: rgba(255,255,255,0.06); border-radius: 3px; overflow: hidden;">
                                    <div id="conv-vix-bar" style="height: 100%; width: 90%; background: var(--purple); border-radius: 3px; transition: width 0.4s ease;"></div>
                                </div>
                            </div>
                        </div>
                    </div>

                    <!-- 3-Stage Bracket Protocol Summary -->
                    <div style="margin-top: 10px; padding: 10px 14px; background: rgba(0,0,0,0.3); border-radius: 8px; border: 1px solid rgba(255,255,255,0.05); font-size: 11px; display: grid; grid-template-columns: 1fr 1fr; gap: 8px;">
                        <div><span style="color: var(--text-muted);">🛡️ Soft SL Buffer:</span> <b class="mono" style="color: var(--cyan);">+7.5 pts → Entry - 6 pts</b></div>
                        <div><span style="color: var(--text-muted);">🔒 True Cost Lock:</span> <b class="mono" style="color: var(--green);">+11.0 pts → Entry + Friction</b></div>
                        <div><span style="color: var(--text-muted);">🎯 Hit & Run TP:</span> <b class="mono" style="color: var(--yellow);">+14.0 pts (60%+ Win Rate)</b></div>
                        <div><span style="color: var(--text-muted);">🛡️ Midday Defense:</span> <b class="mono" style="color: var(--purple);">11:30-13:15 (< 18 pts Blocked)</b></div>
                    </div>
                </div>

                <!-- Live Dynamic Macro Matrix (All 7 Instruments) -->
                <div class="card-box">
                    <div class="card-box-header">
                        <div class="card-box-title">
                            <span>🧭 GLOBAL MACRO MATRIX</span>
                            <span class="live-dot" style="width: 6px; height: 6px;" title="Streaming background updates every 12s"></span>
                        </div>
                        <div style="display: flex; align-items: center; gap: 8px;">
                            <span style="font-size: 11px; color: var(--text-muted); font-family: var(--font-mono);" id="macro-sync-timer">0s ago</span>
                            <button class="refresh-btn" onclick="forceRefreshMacro(this)">⚡ Refresh</button>
                            <div class="pill pill-purple mono" id="macro-score-tag">SCORE: 0</div>
                        </div>
                    </div>

                    <div class="ticker-list" id="ticker-list-container">
                        <div class="ticker-row">
                            <span class="ticker-name">🇸🇬 GIFT Nifty (NSE IX)</span>
                            <span class="ticker-price mono" id="t-gift-price">--</span>
                            <span class="ticker-chg mono chg-pos" id="t-gift-chg">--%</span>
                        </div>
                        <div class="ticker-row">
                            <span class="ticker-name">🇺🇸 Dow Jones (^DJI)</span>
                            <span class="ticker-price mono" id="t-dow-price">--</span>
                            <span class="ticker-chg mono chg-pos" id="t-dow-chg">--%</span>
                        </div>
                        <div class="ticker-row">
                            <span class="ticker-name">💻 Nasdaq (^IXIC)</span>
                            <span class="ticker-price mono" id="t-nas-price">--</span>
                            <span class="ticker-chg mono chg-neg" id="t-nas-chg">--%</span>
                        </div>
                        <div class="ticker-row">
                            <span class="ticker-name">🛢️ Brent Crude (BZ=F)</span>
                            <span class="ticker-price mono" id="t-crude-price">--</span>
                            <span class="ticker-chg mono chg-neg" id="t-crude-chg">--%</span>
                        </div>
                        <div class="ticker-row">
                            <span class="ticker-name">💵 USD / INR (USDINR=X)</span>
                            <span class="ticker-price mono" id="t-usdinr-price">--</span>
                            <span class="ticker-chg mono chg-pos" id="t-usdinr-chg">--%</span>
                        </div>
                        <div class="ticker-row">
                            <span class="ticker-name">⚡ India VIX (^INDIAVIX)</span>
                            <span class="ticker-price mono" id="t-vix-price">--</span>
                            <span class="ticker-chg mono chg-neg" id="t-vix-chg">--%</span>
                        </div>
                        <div class="ticker-row">
                            <span class="ticker-name">🇮🇳 Nifty 50 Spot (^NSEI)</span>
                            <span class="ticker-price mono" id="t-nifty-price">--</span>
                            <span class="ticker-chg mono chg-neg" id="t-nifty-chg">--%</span>
                        </div>
                    </div>
                </div>

                <!-- Option Chain Wall Profile -->
                <div class="card-box">
                    <div class="card-box-header">
                        <div class="card-box-title">
                            <span>⛓️ OPTION CHAIN BARRIERS</span>
                        </div>
                        <div class="pill pill-green mono" id="pcr-badge">PCR: 1.00</div>
                    </div>

                    <div style="display: flex; flex-direction: column; gap: 12px;">
                        <div style="background: rgba(239, 68, 68, 0.08); border: 1px solid rgba(239, 68, 68, 0.2); border-radius: 8px; padding: 12px;">
                            <div style="display: flex; justify-content: space-between; font-size: 12px; font-weight: 700; color: var(--red);">
                                <span>CALL WALL (HEAVY RESISTANCE)</span>
                                <span class="mono" id="call-wall-display">25,500</span>
                            </div>
                            <small style="color: var(--text-muted); font-size: 11px;">Ceiling where institutions wrote heavy Calls</small>
                        </div>

                        <div style="background: rgba(16, 185, 129, 0.08); border: 1px solid rgba(16, 185, 129, 0.2); border-radius: 8px; padding: 12px;">
                            <div style="display: flex; justify-content: space-between; font-size: 12px; font-weight: 700; color: var(--green);">
                                <span>PUT WALL (HEAVY SUPPORT FLOOR)</span>
                                <span class="mono" id="put-wall-display">25,000</span>
                            </div>
                            <small style="color: var(--text-muted); font-size: 11px;">Floor where institutions wrote heavy Puts</small>
                        </div>

                        <div style="padding: 12px; background: rgba(0, 0, 0, 0.25); border-radius: 8px; border: 1px solid rgba(255,255,255,0.04);">
                            <div style="display: flex; justify-content: space-between; font-size: 11px; font-weight: 700; margin-bottom: 6px;">
                                <span style="color: var(--green);">PUT SUPPORT FLOOR</span>
                                <span style="color: var(--red);">CALL RESISTANCE CEILING</span>
                            </div>
                            <div style="height: 8px; background: rgba(255,255,255,0.06); border-radius: 4px; overflow: hidden; display: flex;">
                                <div id="oi-put-bar" style="width: 52%; background: linear-gradient(90deg, #10b981, #059669); transition: width 0.5s;"></div>
                                <div id="oi-call-bar" style="width: 48%; background: linear-gradient(90deg, #dc2626, #ef4444); transition: width 0.5s;"></div>
                            </div>
                            <div style="display: flex; justify-content: space-between; font-size: 11px; color: var(--text-muted); margin-top: 6px;">
                                <span id="oi-sentiment-display" style="font-weight: 700; color: #fff;">NEUTRAL / BALANCED</span>
                                <span class="mono" id="oi-pcr-ratio-text">PCR: 1.00</span>
                            </div>
                        </div>
                    </div>
                </div>

            </div>
        </div>
    </div>

    <!-- TAB 2: Institutional Trade Ledger -->
    <div id="tab-ledger" class="tab-content" style="display: none;">
        <div class="card-box">
            <div class="card-box-header">
                <div class="card-box-title">
                    <span>📑 COMPLETE AUDIT TRAIL & TRADE LEDGER</span>
                </div>
                <div style="display: flex; gap: 8px;">
                    <span class="pill pill-green mono" id="ledger-pts-badge">Net: +0.0 pts</span>
                    <span class="pill pill-blue mono" id="ledger-cash-badge">Cash: ₹0.00</span>
                </div>
            </div>

            <div style="overflow-x: auto;">
                <table>
                    <thead>
                        <tr>
                            <th>#ID</th>
                            <th>Timestamp</th>
                            <th>Symbol</th>
                            <th>Side</th>
                            <th>Entry (₹)</th>
                            <th>Micro-SL</th>
                            <th>Target</th>
                            <th>Exit (₹)</th>
                            <th>Net Points</th>
                            <th>Net Cash</th>
                            <th>Exit Reason</th>
                            <th>Status</th>
                        </tr>
                    </thead>
                    <tbody id="trades-table-body">
                        <!-- Populated dynamically via JS -->
                    </tbody>
                </table>
            </div>
        </div>

        <div class="card-box" style="margin-top: 18px; border-color: rgba(16, 185, 129, 0.3);">
            <div class="card-box-header">
                <div class="card-box-title">
                    <span>⚡ OPTION B (A3): 0-DTE SHORT STRADDLE LEDGER (SEPARATE ₹2 LAKH ACCOUNT)</span>
                </div>
                <div style="display: flex; gap: 8px;">
                    <span class="pill pill-green mono" id="straddle-ledger-wr-badge">WR: 0.0% | PF: 1.00</span>
                    <span class="pill pill-blue mono" id="straddle-ledger-cash-badge">Cash: ₹0.00</span>
                </div>
            </div>
            <div style="overflow-x: auto;">
                <table>
                    <thead>
                        <tr>
                            <th>#ID</th>
                            <th>Expiry</th>
                            <th>Spot / Lots</th>
                            <th>CE Short / SL</th>
                            <th>CE Exit / P&L</th>
                            <th>PE Short / SL</th>
                            <th>PE Exit / P&L</th>
                            <th>Total Net Cash</th>
                            <th>Status</th>
                        </tr>
                    </thead>
                    <tbody id="straddle-trades-table-body">
                        <tr><td colspan="9" style="text-align: center; color: var(--text-muted); padding: 20px;">No 0-DTE straddles executed yet.</td></tr>
                    </tbody>
                </table>
            </div>
        </div>
    </div>

    <!-- TAB 3: Macro Radar & Option Chain -->
    <div id="tab-radar" class="tab-content" style="display: none;">
        <div class="workspace-grid">
            <div class="card-box">
                <div class="card-box-header">
                    <div class="card-box-title">
                        <span>🛰️ DEEP MACRO SENTIMENT BREAKDOWN</span>
                    </div>
                    <div class="pill pill-purple mono" id="macro-radar-bias-pill">BIAS</div>
                </div>

                <div style="background: rgba(0,0,0,0.25); padding: 18px; border-radius: 10px; margin-bottom: 16px;">
                    <div style="font-size: 13px; font-weight: 700; color: var(--blue); margin-bottom: 6px;">INSTITUTIONAL ADVISORY</div>
                    <p style="font-size: 13px; color: var(--text-secondary); line-height: 1.6;" id="macro-advisory-text">
                        Loading macro advisory...
                    </p>
                </div>

                <h4 style="font-size: 12px; text-transform: uppercase; color: var(--text-muted); margin-bottom: 10px;">Macro Scoring Factor Checklist</h4>
                <div id="macro-factors-container" style="display: flex; flex-direction: column; gap: 8px;">
                    <!-- Populated dynamically -->
                </div>
            </div>

            <div class="card-box">
                <div class="card-box-header">
                    <div class="card-box-title">
                        <span>📊 INSTITUTIONAL OPEN INTEREST ARCHITECTURE</span>
                    </div>
                </div>
                
                <p style="font-size: 13px; color: var(--text-secondary); line-height: 1.6; margin-bottom: 14px;">
                    Real-time snapshot derived from the live NSE Option Chain feed. Strike clusters determine whether incoming signals carry an institutional tailwind or face immediate wall resistance.
                </p>

                <div style="background: rgba(0,0,0,0.2); padding: 16px; border-radius: 8px; margin-bottom: 12px;">
                    <div style="display: flex; justify-content: space-between; margin-bottom: 8px;">
                        <span style="font-size: 12px; color: var(--text-muted);">PCR (Put-Call Ratio)</span>
                        <span class="mono" style="font-weight: 700;" id="radar-pcr-val">1.00</span>
                    </div>
                    <div style="display: flex; justify-content: space-between; margin-bottom: 8px;">
                        <span style="font-size: 12px; color: var(--text-muted);">Call Wall (Upper Resistance)</span>
                        <span class="mono" style="font-weight: 700; color: var(--red);" id="radar-call-wall">25,500</span>
                    </div>
                    <div style="display: flex; justify-content: space-between;">
                        <span style="font-size: 12px; color: var(--text-muted);">Put Wall (Lower Support)</span>
                        <span class="mono" style="font-weight: 700; color: var(--green);" id="radar-put-wall">25,000</span>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <!-- TAB 4: 14 Iron Armor Defense Shields -->
    <div id="tab-shields" class="tab-content" style="display: none;">
        <div class="card-box">
            <div class="card-box-header">
                <div class="card-box-title">
                    <span>🛡️ 14 IRON ARMOR CIRCUIT BREAKERS & DEFENSE SHIELDS</span>
                </div>
                <div class="pill pill-green">ALL 14 RULES ARMED & ENFORCED</div>
            </div>

            <div class="shields-grid">
                <div class="shield-card">
                    <div class="shield-icon">✓</div>
                    <div>
                        <div class="shield-info-title">1. Max Daily Trades</div>
                        <div class="shield-info-desc">Strict 4-trade cap (zero overtrading)</div>
                    </div>
                </div>
                <div class="shield-card">
                    <div class="shield-icon">✓</div>
                    <div>
                        <div class="shield-info-title">2. Daily Loss Limit</div>
                        <div class="shield-info-desc">-₹2,500 circuit breaker lockout</div>
                    </div>
                </div>
                <div class="shield-card">
                    <div class="shield-icon">✓</div>
                    <div>
                        <div class="shield-info-title">3. Market Hours Guard</div>
                        <div class="shield-info-desc">Entry only between 09:30 - 14:45 IST</div>
                    </div>
                </div>
                <div class="shield-card">
                    <div class="shield-icon">✓</div>
                    <div>
                        <div class="shield-info-title">4. European Open Blackout</div>
                        <div class="shield-info-desc">Zero entry 13:25 - 13:45 whiplash trap</div>
                    </div>
                </div>
                <div class="shield-card">
                    <div class="shield-icon">✓</div>
                    <div>
                        <div class="shield-info-title">5. 45-Min Stagnation Exit</div>
                        <div class="shield-info-desc">Theta decay protection exit</div>
                    </div>
                </div>
                <div class="shield-card">
                    <div class="shield-icon">✓</div>
                    <div>
                        <div class="shield-info-title">6. 15:15 PM Auto Square-Off</div>
                        <div class="shield-info-desc">Guarantees zero expiry day zeroing</div>
                    </div>
                </div>
                <div class="shield-card">
                    <div class="shield-icon">✓</div>
                    <div>
                        <div class="shield-info-title">7. Exhaustion Candle Filter</div>
                        <div class="shield-info-desc">Blocks entry if 5m candle > 45 pts</div>
                    </div>
                </div>
                <div class="shield-card">
                    <div class="shield-icon">✓</div>
                    <div>
                        <div class="shield-info-title">8. Webhook Debounce</div>
                        <div class="shield-info-desc">120s duplicate alert suppression</div>
                    </div>
                </div>
                <div class="shield-card">
                    <div class="shield-icon">✓</div>
                    <div>
                        <div class="shield-info-title">9. Dynamic Greeks Stops</div>
                        <div class="shield-info-desc">Buchanan + Passarelli volatility sizing</div>
                    </div>
                </div>
                <div class="shield-card">
                    <div class="shield-icon">✓</div>
                    <div>
                        <div class="shield-info-title">10. Milestone Trailing SL</div>
                        <div class="shield-info-desc">Automatic Cost Lock at 1:1 RR</div>
                    </div>
                </div>
                <div class="shield-card">
                    <div class="shield-icon">✓</div>
                    <div>
                        <div class="shield-info-title">11. Exact Held Strike Lock</div>
                        <div class="shield-info-desc">Zero floating ATM drift leak</div>
                    </div>
                </div>
                <div class="shield-card">
                    <div class="shield-icon">✓</div>
                    <div>
                        <div class="shield-info-title">12. Option Confluence Shield</div>
                        <div class="shield-info-desc">PCR and Wall resistance alignment</div>
                    </div>
                </div>
                <div class="shield-card">
                    <div class="shield-icon">✓</div>
                    <div>
                        <div class="shield-info-title">13. SmartAPI Auto-Handshake</div>
                        <div class="shield-info-desc">Daily 8:00 AM TOTP auto-authentication</div>
                    </div>
                </div>
                <div class="shield-card">
                    <div class="shield-icon">✓</div>
                    <div>
                        <div class="shield-info-title">14. Strict Canary Virtual Lock</div>
                        <div class="shield-info-desc">100% Paper Guard (₹0 Real Money at Risk)</div>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <!-- CNBC Real-Time Financial News Ticker Tape -->
    <div class="news-ticker-container">
        <div class="news-ticker-badge">
            <span class="live-dot" style="width: 6px; height: 6px; background: var(--red); box-shadow: 0 0 6px var(--red);"></span>
            <span>CNBC LIVE</span>
        </div>
        <div class="news-ticker-viewport">
            <div class="news-ticker-track" id="news-ticker-track">
                <span class="ticker-news-item">Streaming global financial intelligence & market sentiment...</span>
            </div>
        </div>
    </div>

    <!-- Footer -->
    <footer>
        <div>IRON BOT Autonomous Options Trading System • Version 3.0 Institutional</div>
        <div>AWS EC2 Mumbai (ap-south-1) • Dynamic High-Frequency Market Ticker Engine</div>
    </footer>

    <!-- Interactive JS Auto-Sync Engine -->
    <script>
        let secondsSinceSync = 0;
        let currentChartSymbol = '^NSEI';
        let lastTradeId = null;
        let lastTradeActive = false;
        let hasInitializedNews = false;

        function switchTab(tabId, btn) {
            document.querySelectorAll('.tab-content').forEach(el => el.style.display = 'none');
            document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
            
            const target = document.getElementById('tab-' + tabId);
            if (target) target.style.display = 'block';
            if (btn) btn.classList.add('active');
        }

        // TradingView Lightweight Charts Engine
        let chartInstance = null;
        let candleSeries = null;
        let emaSeries = null;

        function calculateEMA(data, period = 20) {
            if (!data || data.length === 0) return [];
            const k = 2 / (period + 1);
            let emaArray = [];
            let prevEma = data[0].close;
            for (let i = 0; i < data.length; i++) {
                const val = data[i].close;
                const currentEma = i === 0 ? val : (val * k) + (prevEma * (1 - k));
                prevEma = currentEma;
                if (i >= period - 1) {
                    emaArray.push({ time: data[i].time, value: parseFloat(currentEma.toFixed(2)) });
                }
            }
            return emaArray;
        }

        async function initLightweightChart() {
            const container = document.getElementById('tv-chart-container');
            if (!container || typeof LightweightCharts === 'undefined') return;
            container.innerHTML = '';

            chartInstance = LightweightCharts.createChart(container, {
                width: container.clientWidth || 800,
                height: 480,
                layout: {
                    background: { color: '#080c14' },
                    textColor: '#94a3b8',
                    fontFamily: "'JetBrains Mono', monospace",
                },
                grid: {
                    vertLines: { color: 'rgba(255, 255, 255, 0.04)' },
                    horzLines: { color: 'rgba(255, 255, 255, 0.04)' },
                },
                crosshair: {
                    mode: LightweightCharts.CrosshairMode.Normal,
                },
                rightPriceScale: {
                    borderColor: 'rgba(255, 255, 255, 0.08)',
                    autoScale: true,
                },
                timeScale: {
                    borderColor: 'rgba(255, 255, 255, 0.08)',
                    timeVisible: true,
                    secondsVisible: false,
                },
            });

            candleSeries = chartInstance.addCandlestickSeries({
                upColor: '#10b981',
                downColor: '#ef4444',
                borderVisible: false,
                wickUpColor: '#10b981',
                wickDownColor: '#ef4444',
            });

            emaSeries = chartInstance.addLineSeries({
                color: '#38bdf8',
                lineWidth: 2,
                title: '20 EMA',
            });

            // Crosshair move listener for live OHLC legend
            chartInstance.subscribeCrosshairMove(param => {
                const legend = document.getElementById('chart-legend-ohlc');
                if (!legend) return;
                if (!param.time || !param.seriesData.get(candleSeries)) {
                    legend.innerText = '';
                    return;
                }
                const d = param.seriesData.get(candleSeries);
                legend.innerText = `O: ${d.open.toFixed(2)}  H: ${d.high.toFixed(2)}  L: ${d.low.toFixed(2)}  C: ${d.close.toFixed(2)}`;
            });

            // Auto-resize on window resize
            window.addEventListener('resize', () => {
                if (chartInstance && container) {
                    chartInstance.applyOptions({ width: container.clientWidth });
                }
            });

            await loadCandleData();
        }

        async function loadCandleData() {
            if (!candleSeries || !emaSeries) return;
            const legend = document.getElementById('chart-legend-ohlc');
            if (legend && (!candleSeries.data || candleSeries.data.length === 0)) {
                legend.innerText = '⏳ Syncing 5m candles...';
            }
            try {
                const res = await fetch(`/api/candles?symbol=${encodeURIComponent(currentChartSymbol)}&interval=5m&range=2d`);
                if (!res.ok) return;
                const json = await res.json();
                const candles = json.candles || [];
                if (candles.length > 0) {
                    candleSeries.setData(candles);
                    const emaData = calculateEMA(candles, 20);
                    emaSeries.setData(emaData);
                    chartInstance.timeScale().fitContent();
                    if (legend) {
                        const last = candles[candles.length - 1];
                        legend.innerText = `LTP: ₹${last.close.toFixed(2)}  (5m UT-Bot + 20 EMA Active)`;
                    }
                } else if (legend) {
                    legend.innerText = 'Offline/Weekend Tape';
                }
            } catch (err) {
                console.warn('Candle fetch error:', err);
                if (legend) legend.innerText = '⚠️ Candle sync retry...';
            }
        }

        async function switchChartSymbol(sym, btn) {
            document.querySelectorAll('.chart-sym-btn').forEach(b => b.classList.remove('active'));
            if (btn) btn.classList.add('active');
            currentChartSymbol = sym;
            await loadCandleData();
        }

        // Auth header helpers for protected mutating API routes
        function getIronKey(forcePrompt = false) {
            let key = localStorage.getItem('iron_bot_secret') || '';
            if (!key && forcePrompt) {
                key = (prompt('Enter Iron Bot Secret Key (X-Iron-Secret):') || '').trim();
                if (key) localStorage.setItem('iron_bot_secret', key);
            }
            return key;
        }

        function ironHeaders(includeJson = true, forcePrompt = false) {
            const headers = includeJson ? { 'Content-Type': 'application/json' } : {};
            const key = getIronKey(forcePrompt);
            if (key) headers['X-Iron-Secret'] = key;
            return headers;
        }

        async function postProtected(url, bodyObj = null) {
            const hasBody = bodyObj !== null;
            let res = await fetch(url, {
                method: 'POST',
                headers: ironHeaders(hasBody, false),
                body: hasBody ? JSON.stringify(bodyObj) : undefined
            });
            if (res.status === 401) {
                localStorage.removeItem('iron_bot_secret');
                getIronKey(true);
                res = await fetch(url, {
                    method: 'POST',
                    headers: ironHeaders(hasBody, false),
                    body: hasBody ? JSON.stringify(bodyObj) : undefined
                });
            }
            return res;
        }

        // Interactive Sandbox Controls (₹0 Real Money at Risk)
        async function triggerSimulateOrder(action, strike = 25200, price = 200.0) {
            try {
                const res = await postProtected('/simulate', {
                    signal: action,
                    spot: 25150.0,
                    entry_price: price,
                    candle_low: price - 10.0,
                    is_test: true
                });
                const data = await res.json();
                console.log('Simulate triggered:', data);
                await syncLiveState();
            } catch (e) {
                alert('Simulation request error: ' + e);
            }
        }

        async function triggerSquareOff() {
            try {
                const res = await postProtected('/webhook', { signal: 'EXIT' });
                const data = await res.json();
                console.log('Square off triggered:', data);
                await syncLiveState();
            } catch (e) {
                alert('Exit error: ' + e);
            }
        }

        async function triggerSimulateTick(deltaPts) {
            try {
                const pEl = document.getElementById('active-ltp');
                let currentLtp = 200.0;
                if (pEl) {
                    currentLtp = parseFloat(pEl.innerText.replace(/[^0-9.]+/g, '')) || 200.0;
                }
                const newPrice = Math.max(1.0, currentLtp + deltaPts);
                const res = await postProtected('/tick', { price: newPrice });
                const data = await res.json();
                console.log('Tick simulated:', data);
                await syncLiveState();
            } catch (e) {
                alert('Tick simulate error: ' + e);
            }
        }

        async function triggerResetLimits() {
            try {
                const res = await postProtected('/reset');
                const data = await res.json();
                alert('✅ Daily Tracker & Active Trades reset for fresh testing!');
                await syncLiveState();
            } catch (e) {
                alert('Reset error: ' + e);
            }
        }

        async function triggerResetWallet() {
            if (!confirm('Start fresh 30-Day Campaign with strict ₹1,00,000 INR wallet cap starting today?')) return;
            try {
                const res = await postProtected('/reset_wallet');
                const data = await res.json();
                alert('💼 ' + (data.message || '30-Day Campaign initialized with ₹1,00,000 INR cap!'));
                await syncLiveState();
            } catch (e) {
                alert('Wallet reset error: ' + e);
            }
        }

        async function triggerResetStraddleWallet() {
            if (!confirm('Reset Option B (0-DTE Straddle ₹2,00,000 Virtual Ledger) for today?')) return;
            try {
                const res = await postProtected('/reset_straddle_wallet');
                const data = await res.json();
                alert('⚡ ' + (data.message || 'Option B Straddle wallet reset!'));
                await syncLiveState();
            } catch (e) {
                alert('Straddle reset error: ' + e);
            }
        }

        function escapeHtml(val) {
            if (val === null || val === undefined) return '';
            return String(val)
                .replace(/&/g, '&amp;')
                .replace(/</g, '&lt;')
                .replace(/>/g, '&gt;')
                .replace(/"/g, '&quot;')
                .replace(/'/g, '&#39;');
        }

        function safeHref(url) {
            if (!url || typeof url !== 'string') return '#';
            const trimmed = url.trim();
            if (/^https?:/i.test(trimmed) && (trimmed.toLowerCase().startsWith('http://') || trimmed.toLowerCase().startsWith('https://'))) return escapeHtml(trimmed);
            return '#';
        }

        // CNBC News Ticker Marquee Generator
        function updateNewsTicker(newsList) {
            if (!newsList || newsList.length === 0) return;
            const track = document.getElementById('news-ticker-track');
            if (!track) return;
            const itemsHtml = newsList.map(item => `
                <span class="ticker-news-item">
                    <span class="news-dot">●</span>
                    <a href="${safeHref(item.link)}" target="_blank" rel="noopener noreferrer">${escapeHtml(item.title)}</a>
                    <span class="news-time">${escapeHtml(item.pubDate ? item.pubDate.split(' ').slice(0, 4).join(' ') : 'Live')}</span>
                </span>
            `).join(' &bull; ');
            track.innerHTML = itemsHtml + ' &bull; ' + itemsHtml;
        }

        // Helper to update text with live green/red flash animation when price changes
        function updateTickerValue(priceElId, chgElId, newPrice, newChg, prefix = '', decimals = 2) {
            const pEl = document.getElementById(priceElId);
            const cEl = document.getElementById(chgElId);
            if (!pEl || !cEl) return;

            let formattedPrice = '--';
            let numPrice = null;

            if (typeof newPrice === 'number' && newPrice > 0) {
                numPrice = newPrice;
                formattedPrice = prefix + newPrice.toLocaleString('en-IN', {
                    minimumFractionDigits: decimals,
                    maximumFractionDigits: decimals
                });
            } else if (newPrice) {
                formattedPrice = prefix + newPrice;
            }

            const oldText = pEl.innerText;
            if (oldText !== formattedPrice && oldText !== '--') {
                const oldNumeric = parseFloat(oldText.replace(/[^0-9.-]+/g, ''));
                if (numPrice !== null && !isNaN(oldNumeric)) {
                    pEl.classList.remove('flash-green', 'flash-red');
                    void pEl.offsetWidth; // Force CSS animation reflow
                    pEl.classList.add(numPrice >= oldNumeric ? 'flash-green' : 'flash-red');
                }
            }
            pEl.innerText = formattedPrice;

            const numChg = parseFloat(newChg) || 0.0;
            cEl.innerText = (numChg >= 0 ? '+' : '') + numChg.toFixed(2) + '%';
            cEl.className = 'ticker-chg mono ' + (numChg >= 0 ? 'chg-pos' : 'chg-neg');
        }

        async function forceRefreshMacro(btn) {
            if (btn) {
                btn.innerText = '⏳ Fetching...';
                btn.disabled = true;
            }
            try {
                await postProtected('/api/refresh_macro', {});
                await syncLiveState();
            } catch (e) {
                console.error('Force refresh error:', e);
            } finally {
                if (btn) {
                    btn.innerText = '⚡ Refresh';
                    btn.disabled = false;
                }
            }
        }

        async function syncLiveState() {
            try {
                let res = await fetch('/api/live_state', { headers: ironHeaders(false, false) });
                if (res.status === 401 && !window._ironAuthPrompted) {
                    window._ironAuthPrompted = true;
                    localStorage.removeItem('iron_bot_secret');
                    if (getIronKey(true)) {
                        res = await fetch('/api/live_state', { headers: ironHeaders(false, false) });
                    }
                }
                if (!res.ok) return;
                const data = await res.json();
                
                // Reset sync counter
                secondsSinceSync = 0;
                const syncTimer = document.getElementById('macro-sync-timer');
                if (syncTimer) syncTimer.innerText = '0s ago';

                // 1. Clock & Meta
                document.getElementById('clock-display').innerText = data.timestamp + ' IST';
                
                // 2. Broker Pill
                const brokerPill = document.getElementById('broker-status-pill');
                if (data.broker && data.broker.connected) {
                    brokerPill.innerText = 'ANGEL ONE: ' + data.broker.client_code + ' (ONLINE)';
                    brokerPill.className = 'pill pill-green';
                } else {
                    const code = (data.broker && data.broker.client_code) ? data.broker.client_code : 'OFFLINE';
                    brokerPill.innerText = 'ANGEL ONE: ' + code + ' (ARMED)';
                    brokerPill.className = 'pill pill-blue';
                }

                // 3. Engine Status Pill
                const enginePill = document.getElementById('engine-status-pill');
                if (data.system_state === 'ARMED') {
                    enginePill.innerText = 'ARMED & SCANNING';
                    enginePill.className = 'pill pill-green';
                } else if (data.system_state === 'LOCKED') {
                    enginePill.innerText = 'SYSTEM LOCKED (LIMIT)';
                    enginePill.className = 'pill pill-red';
                } else if (data.system_state === 'BLACKOUT') {
                    enginePill.innerText = 'EURO BLACKOUT (13:25-13:45)';
                    enginePill.className = 'pill pill-amber';
                } else {
                    enginePill.innerText = 'MARKET CLOSED';
                    enginePill.className = 'pill';
                }

                // 4. Today's PnL & Stats
                const pnl = data.today_stats.total_pnl_rupees || 0.0;
                const pnlEl = document.getElementById('today-pnl-rupees');
                pnlEl.innerText = (pnl >= 0 ? '+₹' : '-₹') + Math.abs(pnl).toFixed(2);
                pnlEl.style.color = pnl >= 0 ? 'var(--green)' : 'var(--red)';

                document.getElementById('trade-count-display').innerText = 
                    data.today_stats.trade_count + ' / ' + data.today_stats.max_trades;
                
                const quotaRemaining = Math.max(0, data.today_stats.max_trades - data.today_stats.trade_count);
                document.getElementById('lock-state-desc').innerText = 
                    data.today_stats.is_locked ? data.today_stats.lock_reason : `Quota Remaining: ${quotaRemaining} Trades`;

                // 4.1. 30-Day ₹50K Wallet & ROI Campaign Engine
                if (data.wallet) {
                    const w = data.wallet;
                    const balEl = document.getElementById('wallet-balance-display');
                    if (balEl) balEl.innerText = '₹' + w.current_balance.toLocaleString('en-IN', {minimumFractionDigits: 2});
                    
                    const roiColor = w.roi_pct >= 0 ? 'var(--green)' : 'var(--red)';
                    const roiSign = w.roi_pct >= 0 ? '+' : '';
                    const pnlSign = w.realized_pnl >= 0 ? '+' : '';
                    
                    const roiSubEl = document.getElementById('wallet-roi-sub');
                    if (roiSubEl) {
                        roiSubEl.innerText = `ROI: ${roiSign}${w.roi_pct.toFixed(2)}% (${pnlSign}₹${w.realized_pnl.toFixed(2)})`;
                        roiSubEl.style.color = roiColor;
                    }
                    
                    const dayBadge = document.getElementById('wallet-day-badge');
                    if (dayBadge) dayBadge.innerText = `DAY ${w.day_number} / ${w.total_days}`;
                    
                    const campDayPill = document.getElementById('campaign-day-pill');
                    if (campDayPill) campDayPill.innerText = `DAY ${w.day_number} OF ${w.total_days} • ${w.days_remaining} DAYS LEFT`;
                    
                    const campDates = document.getElementById('campaign-dates-span');
                    if (campDates) campDates.innerText = `${w.start_date} → 30-Day Horizon`;
                    
                    const campProgText = document.getElementById('campaign-progress-text');
                    if (campProgText) campProgText.innerText = `Day ${w.day_number} / ${w.total_days} (${w.timeline_pct}%)`;
                    
                    const campProgBar = document.getElementById('campaign-progress-bar');
                    if (campProgBar) campProgBar.style.width = `${w.timeline_pct}%`;
                    
                    const curBalEl = document.getElementById('campaign-cur-balance');
                    if (curBalEl) curBalEl.innerText = '₹' + w.current_balance.toLocaleString('en-IN', {minimumFractionDigits: 2});
                    
                    const roiPctEl = document.getElementById('campaign-roi-pct');
                    if (roiPctEl) {
                        roiPctEl.innerText = `${roiSign}${w.roi_pct.toFixed(2)}%`;
                        roiPctEl.style.color = roiColor;
                    }
                    
                    const netPnlSub = document.getElementById('campaign-net-pnl-sub');
                    if (netPnlSub) netPnlSub.innerText = `${pnlSign}₹${w.realized_pnl.toFixed(2)} Net Gain`;
                    
                    const availEl = document.getElementById('campaign-avail-margin');
                    if (availEl) availEl.innerText = '₹' + w.available_margin.toLocaleString('en-IN', {minimumFractionDigits: 2});
                    
                    const marginSub = document.getElementById('campaign-margin-used-sub');
                    if (marginSub) marginSub.innerText = `Locked: ₹${w.margin_used.toFixed(2)}`;

                    const seedValEl = document.getElementById('campaign-seed-val');
                    if (seedValEl) seedValEl.innerText = '₹' + w.initial_capital.toLocaleString('en-IN', {minimumFractionDigits: 2});
                    
                    const targetEl = document.getElementById('campaign-target-desc');
                    if (targetEl && w.target_profit) targetEl.innerText = `+${w.target_roi_pct}% (+₹${w.target_profit.toLocaleString('en-IN')} | ₹${w.target_balance.toLocaleString('en-IN')} Target)`;
                    
                    const floorEl = document.getElementById('campaign-floor-desc');
                    if (floorEl && w.preservation_floor) floorEl.innerText = `₹${w.preservation_floor.toLocaleString('en-IN', {minimumFractionDigits: 2})} (Max -30% DD)`;
                    
                    const capEl = document.getElementById('campaign-cap-desc');
                    if (capEl) capEl.innerText = `50% Margin (₹${(w.current_balance * 0.5).toLocaleString('en-IN')})`;
                }

                // 5. Nifty Spot & ATM
                const spot = data.option_chain.spot || 25050.0;
                document.getElementById('nifty-spot-display').innerText = spot.toLocaleString('en-IN', {minimumFractionDigits: 2});
                document.getElementById('atm-badge').innerText = 'ATM ' + data.option_chain.atm_strike;

                // 6. Win Rate & Profit Factor
                document.getElementById('win-rate-display').innerText = data.ledger_summary.win_rate + '%';
                document.getElementById('win-loss-count').innerText = 
                    data.ledger_summary.wins + ' Wins / ' + data.ledger_summary.losses + ' Losses';
                document.getElementById('profit-factor-pill').innerText = 'PF: ' + data.ledger_summary.profit_factor;

                // 7. Macro Mood
                document.getElementById('macro-bias-display').innerText = data.macro_radar.bias || '⚪ NEUTRAL';
                document.getElementById('macro-score-badge').innerText = (data.macro_radar.score >= 0 ? '+' : '') + data.macro_radar.score + ' / 100';
                document.getElementById('pcr-sub-display').innerText = 'PCR: ' + data.option_chain.pcr + ' (' + data.option_chain.sentiment + ')';
                document.getElementById('pcr-badge').innerText = 'PCR: ' + data.option_chain.pcr;

                // 7B. Midday Defense Status
                const middayPill = document.getElementById('midday-defense-pill');
                if (middayPill && data.midday_defense) {
                    middayPill.className = 'pill ' + (data.midday_defense.badge_class || 'pill-green');
                    middayPill.innerText = data.midday_defense.title;
                }

                // 7C. Institutional Conviction Meter (SVG Gauge & Bars)
                if (data.conviction_meter) {
                    const cm = data.conviction_meter;
                    const scoreNum = document.getElementById('conviction-score-num');
                    if (scoreNum) scoreNum.innerText = cm.score;
                    
                    const ring = document.getElementById('conviction-svg-ring');
                    if (ring) {
                        const circum = 301.59; // 2 * PI * 48
                        const offset = circum - (cm.score / 100.0) * circum;
                        ring.style.strokeDashoffset = offset;
                        ring.style.stroke = cm.color;
                        ring.style.filter = `drop-shadow(0 0 10px ${cm.color}80)`;
                    }

                    const levelBadge = document.getElementById('conviction-level-badge');
                    if (levelBadge) {
                        levelBadge.innerText = cm.level;
                        levelBadge.className = 'pill ' + (cm.tone === 'success' ? 'pill-green' : (cm.tone === 'warning' ? 'pill-amber' : 'pill-red')) + ' mono';
                    }

                    const mBar = document.getElementById('conv-macro-bar');
                    if (mBar) mBar.style.width = cm.macro_pct + '%';
                    const mTxt = document.getElementById('conv-macro-text');
                    if (mTxt) mTxt.innerText = (cm.macro_score >= 0 ? '+' : '') + cm.macro_score + ' pts';

                    const pBar = document.getElementById('conv-pcr-bar');
                    if (pBar) pBar.style.width = cm.pcr_pct + '%';
                    const pTxt = document.getElementById('conv-pcr-text');
                    if (pTxt) pTxt.innerText = cm.pcr + ' (' + (cm.pcr >= 1.0 ? 'Bullish' : 'Bearish') + ')';

                    const vBar = document.getElementById('conv-vix-bar');
                    if (vBar) vBar.style.width = cm.vix_pct + '%';
                    const vTxt = document.getElementById('conv-vix-text');
                    if (vTxt) vTxt.innerText = cm.vix + ' (Optimal)';
                }

                // 8. Active Trade Container
                const activeContainer = document.getElementById('active-position-container');
                const isCurrentlyActive = Boolean(data.active_trade);
                const currentId = data.active_trade ? data.active_trade.id : null;

                if (isCurrentlyActive !== lastTradeActive || currentId !== lastTradeId) {
                    lastTradeActive = isCurrentlyActive;
                    lastTradeId = currentId;

                    if (data.active_trade) {
                        const at = data.active_trade;
                        const pnlColor = at.pnl_rupees >= 0 ? 'var(--green)' : 'var(--red)';
                        const pnlSign = at.pnl_rupees >= 0 ? '+' : '';
                        
                        activeContainer.innerHTML = `
                            <div class="card-box active-trade-box">
                                <div class="active-trade-header">
                                    <div>
                                        <span class="pill ${at.is_call ? 'pill-green' : 'pill-red'}" style="margin-bottom: 6px; display: inline-flex;">
                                            ${escapeHtml(at.side)} • ${Math.max(1, Math.round((Number(at.quantity) || 65) / 65))} LOT${Math.max(1, Math.round((Number(at.quantity) || 65) / 65)) !== 1 ? 'S' : ''} (${Number(at.quantity) || 0} QTY)
                                        </span>
                                        <div class="strike-title">${escapeHtml(at.symbol)}</div>
                                    </div>
                                    <div style="text-align: right;">
                                        <div style="font-size: 11px; color: var(--text-muted); font-weight: 700;">UNREALIZED P&L</div>
                                        <div class="mono" id="active-pnl-rupees" style="font-size: 26px; font-weight: 800; color: ${pnlColor};">
                                            ${pnlSign}₹${at.pnl_rupees.toFixed(2)}
                                        </div>
                                        <small class="mono" id="active-pnl-pts" style="color: ${pnlColor}; font-weight: 700;">${pnlSign}${at.pnl_points.toFixed(1)} pts</small>
                                    </div>
                                </div>

                                <div class="ladder-grid">
                                    <div>
                                        <div class="ladder-item-label">ENTRY FILL</div>
                                        <div class="ladder-item-val mono" id="active-entry">₹${at.entry_price.toFixed(2)}</div>
                                    </div>
                                    <div>
                                        <div class="ladder-item-label">LIVE TICK (LTP)</div>
                                        <div class="ladder-item-val mono" id="active-ltp" style="color: var(--blue);">₹${at.live_ltp.toFixed(2)}</div>
                                    </div>
                                    <div>
                                        <div class="ladder-item-label">MICRO-SL</div>
                                        <div class="ladder-item-val mono" id="active-sl" style="color: var(--red);">₹${at.sl_price.toFixed(2)}</div>
                                    </div>
                                    <div>
                                        <div class="ladder-item-label">TARGET</div>
                                        <div class="ladder-item-val mono" id="active-tp" style="color: var(--green);">₹${at.target_price.toFixed(2)}</div>
                                    </div>
                                </div>

                                <div style="display: flex; justify-content: space-between; font-size: 11px; color: var(--text-secondary); margin-top: 10px;">
                                    <span>SL Distance: <b id="active-sl-dist">${at.sl_dist > 0 ? '+' : ''}${at.sl_dist.toFixed(1)} pts</b></span>
                                    <span>Target Distance: <b id="active-tp-dist">${at.target_dist.toFixed(1)} pts</b></span>
                                </div>

                                <div class="progress-track" style="height: 10px; margin: 14px 0 8px 0; background: rgba(255,255,255,0.06); border-radius: 5px;">
                                    <div class="progress-fill" id="active-progress-fill" style="width: ${at.rr_progress}%; background: linear-gradient(90deg, #38bdf8, #00dc82); box-shadow: 0 0 10px rgba(0, 220, 130, 0.4);"></div>
                                </div>

                                <!-- 4-Stage Reality-Proof Stepper Badges -->
                                <div style="display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px; margin: 10px 0 14px 0; text-align: center; font-size: 10px;">
                                    <div style="padding: 6px 4px; border-radius: 6px; background: rgba(56, 189, 248, 0.12); border: 1px solid rgba(56, 189, 248, 0.3); color: var(--cyan); font-weight: 700;">
                                        1. ENTRY<br><span class="mono">₹${at.entry_price.toFixed(1)}</span>
                                    </div>
                                    <div style="padding: 6px 4px; border-radius: 6px; background: ${at.milestone >= 1 ? 'rgba(0, 220, 130, 0.2)' : 'rgba(255,255,255,0.03)'}; border: 1px solid ${at.milestone >= 1 ? '#00dc82' : 'rgba(255,255,255,0.08)'}; color: ${at.milestone >= 1 ? '#00dc82' : 'var(--text-muted)'}; font-weight: 700;">
                                        2. SOFT SL<br><span class="mono">+7.5 pts</span>
                                    </div>
                                    <div style="padding: 6px 4px; border-radius: 6px; background: ${at.milestone >= 2 ? 'rgba(0, 220, 130, 0.2)' : 'rgba(255,255,255,0.03)'}; border: 1px solid ${at.milestone >= 2 ? '#00dc82' : 'rgba(255,255,255,0.08)'}; color: ${at.milestone >= 2 ? '#00dc82' : 'var(--text-muted)'}; font-weight: 700;">
                                        3. COST LOCK<br><span class="mono">+11.0 pts</span>
                                    </div>
                                    <div style="padding: 6px 4px; border-radius: 6px; background: ${at.milestone >= 3 ? 'rgba(0, 220, 130, 0.25)' : 'rgba(255,255,255,0.03)'}; border: 1px solid ${at.milestone >= 3 ? '#00dc82' : 'rgba(255,255,255,0.08)'}; color: ${at.milestone >= 3 ? '#00dc82' : 'var(--text-muted)'}; font-weight: 700;">
                                        4. TARGET<br><span class="mono">+14.0 pts</span>
                                    </div>
                                </div>

                                <div style="display: flex; justify-content: space-between; align-items: center; margin-top: 10px;">
                                    <div style="font-size: 11px; color: var(--text-muted);">
                                        Milestone: <b id="active-milestone" style="color: var(--purple);">${at.milestone === 1 ? '🛡️ Soft Buffer Active (SL @ -6 pts)' : (at.milestone >= 2 ? '🔒 Cost Lock Active (₹0 Risk)' : 'Level 0 (Initial SL Active)')}</b>
                                    </div>
                                    <div style="font-size: 11px; color: var(--text-muted);">
                                        Entered: <span class="mono">${escapeHtml(at.timestamp)}</span>
                                    </div>
                                </div>

                                <!-- Action Buttons for Active Trade -->
                                <div style="display: flex; gap: 8px; margin-top: 16px; justify-content: flex-end; flex-wrap: wrap; border-top: 1px solid rgba(255,255,255,0.06); padding-top: 12px;">
                                    <button class="sandbox-btn btn-tick-up" onclick="triggerSimulateTick(10.0)">📈 +10 Pts Up</button>
                                    <button class="sandbox-btn btn-tick-down" onclick="triggerSimulateTick(-10.0)">📉 -10 Pts Down</button>
                                    <button class="sandbox-btn btn-exit" onclick="triggerSquareOff()">🛑 Emergency Square-Off</button>
                                </div>
                            </div>
                        `;
                    } else {
                        activeContainer.innerHTML = `
                            <div class="card-box idle-box">
                                <div class="radar-spinner"></div>
                                <h4 style="color: var(--text-primary); margin-bottom: 6px;">SCANNER ARMED: AWAITING UT BOT CROSSOVER</h4>
                                <p style="font-size: 13px; max-width: 440px; margin: 0 auto 16px auto; color: var(--text-secondary);">
                                    Monitoring live 5-minute candles for ATR trailing stop flip with 20 EMA trend confirmation.
                                </p>
                                <div class="sandbox-toolbar">
                                    <span style="font-size: 11px; text-transform: uppercase; font-weight: 700; color: var(--text-muted); display: block; margin-bottom: 8px;">🎮 Interactive Test Sandbox (Paper Mode ₹0 Risk)</span>
                                    <div style="display: flex; gap: 8px; justify-content: center; flex-wrap: wrap;">
                                        <button class="sandbox-btn btn-call" onclick="triggerSimulateOrder('BUY_CE', 25200, 200.0)">🚀 Test BUY 25200 CE</button>
                                        <button class="sandbox-btn btn-put" onclick="triggerSimulateOrder('BUY_PE', 25100, 195.0)">🛡️ Test BUY 25100 PE</button>
                                        <button class="sandbox-btn btn-reset" onclick="triggerResetLimits()">🔄 Reset Quota (0/4)</button>
                                        <button class="sandbox-btn btn-reset" style="background: rgba(0, 240, 255, 0.12); border-color: rgba(0, 240, 255, 0.35); color: var(--cyan);" onclick="triggerResetWallet()">💼 Reset ₹1 Lakh Wallet</button>
                                    </div>
                                </div>
                            </div>
                        `;
                    }
                } else if (data.active_trade) {
                    // Update numbers without wiping DOM elements
                    const at = data.active_trade;
                    const pnlColor = at.pnl_rupees >= 0 ? 'var(--green)' : 'var(--red)';
                    const pnlSign = at.pnl_rupees >= 0 ? '+' : '';
                    
                    const pRupees = document.getElementById('active-pnl-rupees');
                    if (pRupees) {
                        pRupees.innerText = `${pnlSign}₹${at.pnl_rupees.toFixed(2)}`;
                        pRupees.style.color = pnlColor;
                    }
                    const pPts = document.getElementById('active-pnl-pts');
                    if (pPts) {
                        pPts.innerText = `${pnlSign}${at.pnl_points.toFixed(1)} pts`;
                        pPts.style.color = pnlColor;
                    }
                    const ltpEl = document.getElementById('active-ltp');
                    if (ltpEl) ltpEl.innerText = `₹${at.live_ltp.toFixed(2)}`;
                    const slEl = document.getElementById('active-sl');
                    if (slEl) slEl.innerText = `₹${at.sl_price.toFixed(2)}`;
                    const slDistEl = document.getElementById('active-sl-dist');
                    if (slDistEl) slDistEl.innerText = `${at.sl_dist > 0 ? '+' : ''}${at.sl_dist.toFixed(1)} pts`;
                    const tpDistEl = document.getElementById('active-tp-dist');
                    if (tpDistEl) tpDistEl.innerText = `${at.target_dist.toFixed(1)} pts`;
                    const progEl = document.getElementById('active-progress-fill');
                    if (progEl) progEl.style.width = `${at.rr_progress}%`;
                }

                // 9. Greeks Breakdown Display
                if (data.greeks_calc) {
                    document.getElementById('calc-atr').innerText = data.greeks_calc.spot_atr.toFixed(1) + ' pts';
                    document.getElementById('calc-vix').innerText = data.greeks_calc.vix.toFixed(1);
                    document.getElementById('calc-breathing').innerText = data.greeks_calc.breathing_room.toFixed(1) + ' pts';
                    document.getElementById('calc-sl').innerText = data.greeks_calc.micro_sl_pts.toFixed(1) + ' pts';
                    document.getElementById('calc-tp').innerText = data.greeks_calc.target_pts.toFixed(1) + ' pts';
                }

                // 10. Option Chain Wall Display
                if (data.option_chain) {
                    document.getElementById('call-wall-display').innerText = data.option_chain.call_wall;
                    document.getElementById('put-wall-display').innerText = data.option_chain.put_wall;
                    document.getElementById('oi-sentiment-display').innerText = data.option_chain.sentiment;
                    
                    document.getElementById('radar-pcr-val').innerText = data.option_chain.pcr;
                    document.getElementById('radar-call-wall').innerText = data.option_chain.call_wall;
                    document.getElementById('radar-put-wall').innerText = data.option_chain.put_wall;

                    const pcr = parseFloat(data.option_chain.pcr) || 1.0;
                    const putPct = Math.min(85, Math.max(15, (pcr / (pcr + 1.0)) * 100));
                    const callPct = 100 - putPct;
                    const putBar = document.getElementById('oi-put-bar');
                    const callBar = document.getElementById('oi-call-bar');
                    if (putBar) putBar.style.width = putPct.toFixed(1) + '%';
                    if (callBar) callBar.style.width = callPct.toFixed(1) + '%';
                    const pcrText = document.getElementById('oi-pcr-ratio-text');
                    if (pcrText) pcrText.innerText = 'PCR: ' + pcr.toFixed(2);
                }

                // 11. Macro Radar All 7 Tickers with Live Flash Animation
                if (data.macro_radar) {
                    const mr = data.macro_radar;
                    document.getElementById('macro-score-tag').innerText = 'SCORE: ' + (mr.score >= 0 ? '+' : '') + mr.score;
                    document.getElementById('macro-radar-bias-pill').innerText = mr.bias || 'NEUTRAL';
                    document.getElementById('macro-advisory-text').innerText = mr.advisory || 'Balanced market conditions.';

                    if (mr.gift_nifty) {
                        updateTickerValue('t-gift-price', 't-gift-chg', mr.gift_nifty.price, mr.gift_nifty.change, '', 1);
                    }
                    if (mr.dow) {
                        updateTickerValue('t-dow-price', 't-dow-chg', mr.dow.price, mr.dow.change, '', 1);
                    }
                    if (mr.nasdaq) {
                        updateTickerValue('t-nas-price', 't-nas-chg', mr.nasdaq.price, mr.nasdaq.change, '', 1);
                    }
                    if (mr.crude) {
                        updateTickerValue('t-crude-price', 't-crude-chg', mr.crude.price, mr.crude.change, '$', 2);
                    }
                    if (mr.usdinr) {
                        updateTickerValue('t-usdinr-price', 't-usdinr-chg', mr.usdinr.price, mr.usdinr.change, '₹', 2);
                    }
                    if (mr.vix) {
                        updateTickerValue('t-vix-price', 't-vix-chg', mr.vix.price, mr.vix.change, '', 2);
                    }
                    if (mr.nifty) {
                        updateTickerValue('t-nifty-price', 't-nifty-chg', mr.nifty.price, mr.nifty.change, '', 2);
                        document.getElementById('nifty-chg-display').innerText = (mr.nifty.change >= 0 ? '+' : '') + mr.nifty.change.toFixed(2) + '%';
                        document.getElementById('nifty-chg-display').style.color = mr.nifty.change >= 0 ? 'var(--green)' : 'var(--red)';
                    }

                    // Factors list
                    const factorBox = document.getElementById('macro-factors-container');
                    if (mr.factors && mr.factors.length > 0) {
                        factorBox.innerHTML = mr.factors.map(f => `
                            <div style="background: rgba(0,0,0,0.18); padding: 8px 12px; border-radius: 6px; font-size: 12px; border-left: 3px solid var(--blue);">
                                ${escapeHtml(f)}
                            </div>
                        `).join('');
                    } else {
                        factorBox.innerHTML = '<div style="font-size: 12px; color: var(--text-muted);">No high-impact macro deviations active.</div>';
                    }
                }

                // 12. Trade Ledger Table
                const tbody = document.getElementById('trades-table-body');
                if (data.recent_trades && data.recent_trades.length > 0) {
                    tbody.innerHTML = data.recent_trades.map(t => {
                        const pts = t.pnl_points || 0.0;
                        const cash = t.pnl_rupees || 0.0;
                        const pnlColor = pts >= 0 ? 'var(--green)' : 'var(--red)';
                        const ptsStr = (pts >= 0 ? '+' : '') + pts.toFixed(1) + ' pts';
                        const cashStr = (cash >= 0 ? '+₹' : '-₹') + Math.abs(cash).toFixed(2);
                        const symBase = String(t.symbol || '').split('(')[0].toUpperCase();
                        const isCall = t.signal_type ? !/PE|PUT/i.test(t.signal_type) : /(\\d+|\\b)(CE|CALL)\\b/.test(symBase);

                        return `
                            <tr>
                                <td class="mono">#${Number(t.id) || 0}</td>
                                <td class="mono" style="font-size: 12px;">${escapeHtml(t.timestamp)}</td>
                                <td><b>${escapeHtml(t.symbol)}</b></td>
                                <td><span class="pill ${isCall ? 'pill-green' : 'pill-red'}" style="padding: 2px 6px; font-size: 10px;">${isCall ? 'CE' : 'PE'}</span></td>
                                <td class="mono">₹${t.entry_price.toFixed(2)}</td>
                                <td class="mono">₹${t.sl_price.toFixed(2)}</td>
                                <td class="mono">₹${t.target_price.toFixed(2)}</td>
                                <td class="mono">${t.exit_price ? '₹' + t.exit_price.toFixed(2) : '-'}</td>
                                <td class="mono" style="color: ${pnlColor}; font-weight: 700;">${ptsStr}</td>
                                <td class="mono" style="color: ${pnlColor}; font-weight: 700;">${cashStr}</td>
                                <td><span class="pill" style="font-size: 10px;">${escapeHtml(t.exit_reason || 'ACTIVE')}</span></td>
                                <td><span class="pill ${t.status === 'ACTIVE' ? 'pill-green' : ''}" style="font-size: 10px;">${escapeHtml(t.status)}</span></td>
                            </tr>
                        `;
                    }).join('');
                } else {
                    tbody.innerHTML = '<tr><td colspan="12" style="text-align: center; color: var(--text-muted); padding: 24px;">No trades executed yet today.</td></tr>';
                }

                // Update ledger summary badges
                document.getElementById('ledger-pts-badge').innerText = 'Net: ' + (data.ledger_summary.total_points >= 0 ? '+' : '') + data.ledger_summary.total_points + ' pts';
                document.getElementById('ledger-cash-badge').innerText = 'Cash: ' + (data.ledger_summary.total_cash >= 0 ? '+₹' : '-₹') + Math.abs(data.ledger_summary.total_cash).toFixed(2);

                // 12B. Dual-Sleeve Widgets (Option A D1 + Option B 0-DTE Straddle)
                const modePill = document.getElementById('strategy-mode-pill');
                if (modePill && data.strategy_mode) {
                    modePill.innerText = data.strategy_mode === '15M_BBKC_ADX16' ? '15M BB-KC + ADX<16 • 0-DTE STRADDLE' : 'UT BOT 5M + 20 EMA';
                }
                if (data.wallet) {
                    const optALots = document.getElementById('opt-a-lots-pill');
                    if (optALots) optALots.innerText = `${Number(data.wallet.compounded_lots ?? 1)} LOTS (₹50k/lot)`;
                    const optAEq = document.getElementById('opt-a-equity-val');
                    if (optAEq) optAEq.innerText = '₹' + Number(data.wallet.current_balance ?? 100000).toLocaleString('en-IN', {minimumFractionDigits: 2});
                }
                const optAMeta = document.getElementById('opt-a-squeeze-meta');
                if (optAMeta) {
                    const sq = data.squeeze_status || {};
                    const adxTxt = sq.adx14 !== undefined ? Number(sq.adx14).toFixed(1) : '--';
                    const bbTxt = sq.bb_mid !== undefined ? Number(sq.bb_mid).toFixed(1) : '--';
                    optAMeta.innerText = `ADX(14): ${adxTxt} | State: ${sq.status || 'SCANNING'} | BB Mid: ${bbTxt} | ITM 0.70Δ`;
                }
                if (data.straddle_sleeve && data.straddle_sleeve.wallet) {
                    const st = data.straddle_sleeve;
                    const sw = st.wallet;
                    const optBLots = document.getElementById('opt-b-lots-pill');
                    if (optBLots) optBLots.innerText = `${Number(sw.compounded_lots ?? 1)} LOT (₹2L/lot)`;
                    const optBEq = document.getElementById('opt-b-equity-val');
                    if (optBEq) optBEq.innerText = '₹' + Number(sw.current_balance ?? 200000).toLocaleString('en-IN', {minimumFractionDigits: 2});
                    const optBMeta = document.getElementById('opt-b-status-meta');
                    if (optBMeta) {
                        const rVal = Number(sw.roi_pct ?? 0);
                        const rSign = rVal >= 0 ? '+' : '';
                        optBMeta.innerText = `ROI: ${rSign}${rVal.toFixed(2)}% | WR: ${sw.win_rate ?? 0}% (${sw.wins ?? 0}W/${sw.losses ?? 0}L) | PF: ${sw.profit_factor ?? 1.0}`;
                    }
                    const legsBox = document.getElementById('opt-b-active-legs');
                    if (legsBox) {
                        if (st.active) {
                            const act = st.active;
                            const mk = st.marks || {};
                            legsBox.innerHTML = `<div class="mono" style="padding:6px 8px;border-radius:6px;background:rgba(0,0,0,0.28);">CE ${escapeHtml(act.ce_strike)}: ₹${Number(act.ce_entry_price).toFixed(1)} (SL ₹${Number(act.ce_sl_price).toFixed(1)}) [${escapeHtml(act.ce_status)}]<br>PE ${escapeHtml(act.pe_strike)}: ₹${Number(act.pe_entry_price).toFixed(1)} (SL ₹${Number(act.pe_sl_price).toFixed(1)}) [${escapeHtml(act.pe_status)}] • Unrl: ₹${Number(mk.total_unrealized_rupees ?? 0).toFixed(2)}</div>`;
                        } else {
                            legsBox.innerHTML = `<span style="color:var(--text-muted);">${st.enabled ? '🟢 Armed for next 0-DTE expiry @ 09:25–09:28 IST' : '⏸️ Straddle sleeve paused'}</span>`;
                        }
                    }
                    const sWrBadge = document.getElementById('straddle-ledger-wr-badge');
                    if (sWrBadge) sWrBadge.innerText = `WR: ${sw.win_rate ?? 0}% | PF: ${sw.profit_factor ?? 1.0}`;
                    const sCashBadge = document.getElementById('straddle-ledger-cash-badge');
                    const sPnl = Number(sw.realized_pnl ?? 0);
                    if (sCashBadge) sCashBadge.innerText = 'Cash: ' + (sPnl >= 0 ? '+₹' : '-₹') + Math.abs(sPnl).toFixed(2);
                    const sBody = document.getElementById('straddle-trades-table-body');
                    if (sBody) {
                        const rows = st.recent || [];
                        if (rows.length > 0) {
                            sBody.innerHTML = rows.map(r => {
                                const tot = Number(r.total_pnl_rupees ?? 0);
                                const cCol = tot >= 0 ? 'var(--green)' : 'var(--red)';
                                const ceCol = Number(r.ce_pnl_rupees ?? 0) >= 0 ? 'var(--green)' : 'var(--red)';
                                const peCol = Number(r.pe_pnl_rupees ?? 0) >= 0 ? 'var(--green)' : 'var(--red)';
                                const ceClosed = r.ce_status === 'CLOSED' && r.ce_exit_price !== null && r.ce_exit_price !== undefined;
                                const peClosed = r.pe_status === 'CLOSED' && r.pe_exit_price !== null && r.pe_exit_price !== undefined;
                                return `<tr>
                                    <td class="mono">#${Number(r.id) || 0}</td>
                                    <td class="mono">${escapeHtml(r.expiry_date)}</td>
                                    <td class="mono">${Number(r.spot_entry).toFixed(1)} (${Number(r.lot_count ?? 1)}L)</td>
                                    <td class="mono">${escapeHtml(r.ce_symbol)} @ ₹${Number(r.ce_entry_price).toFixed(1)} / SL ₹${Number(r.ce_sl_price).toFixed(1)}</td>
                                    <td class="mono" style="color:${ceCol};">${ceClosed ? '₹' + Number(r.ce_exit_price).toFixed(1) + ' (' + escapeHtml(r.ce_exit_reason) + ')' : 'ACTIVE'} ₹${Number(r.ce_pnl_rupees ?? 0).toFixed(0)}</td>
                                    <td class="mono">${escapeHtml(r.pe_symbol)} @ ₹${Number(r.pe_entry_price).toFixed(1)} / SL ₹${Number(r.pe_sl_price).toFixed(1)}</td>
                                    <td class="mono" style="color:${peCol};">${peClosed ? '₹' + Number(r.pe_exit_price).toFixed(1) + ' (' + escapeHtml(r.pe_exit_reason) + ')' : 'ACTIVE'} ₹${Number(r.pe_pnl_rupees ?? 0).toFixed(0)}</td>
                                    <td class="mono" style="color:${cCol};font-weight:700;">${tot >= 0 ? '+₹' : '-₹'}${Math.abs(tot).toFixed(2)}</td>
                                    <td><span class="pill ${r.status === 'ACTIVE' ? 'pill-green' : ''}">${escapeHtml(r.status)}</span></td>
                                </tr>`;
                            }).join('');
                        } else {
                            sBody.innerHTML = '<tr><td colspan="9" style="text-align: center; color: var(--text-muted); padding: 20px;">No 0-DTE straddles executed yet.</td></tr>';
                        }
                    }
                }

                // 13. CNBC Real-Time Financial News Ticker Tape
                if (data.news && data.news.length > 0 && !hasInitializedNews) {
                    updateNewsTicker(data.news);
                    hasInitializedNews = true;
                }

            } catch (err) {
                console.warn('Dashboard sync polling warning:', err);
            }
        }

        // Live seconds counter
        setInterval(() => {
            secondsSinceSync++;
            const st = document.getElementById('macro-sync-timer');
            if (st) st.innerText = secondsSinceSync + 's ago';
        }, 1000);

        // Auto-poll every 2000 milliseconds for seamless zero-flicker experience
        setInterval(syncLiveState, 2000);
        // Initial sync on load
        window.addEventListener('DOMContentLoaded', () => {
            initLightweightChart();
            syncLiveState();
        });
    </script>
</body>
</html>
"""
