"""
Iron Bot Configuration & 13 Iron Armor Rules
Specially designed for Chirag Ravat
Mission: Steady Passive Income (15-20 pts) with Zero Overtrading
"""

import os
from datetime import datetime, time
from zoneinfo import ZoneInfo
from typing import Optional


def _load_dotenv(dotenv_path: Optional[str] = None) -> None:
    """Load key=value pairs from .env without overriding existing process env."""
    if dotenv_path is None:
        if os.environ.get("IRON_BOT_TEST_MODE") == "1":
            return
        dotenv_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.isfile(dotenv_path):
        return
    try:
        with open(dotenv_path, "r", encoding="utf-8") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[len("export "):].strip()
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                    val = val[1:-1]
                if key:
                    os.environ.setdefault(key, val)
    except OSError:
        pass


_load_dotenv()

# Timezone standard: Indian Standard Time (Asia/Kolkata)
# Guaranteed IST consistency on local Mac and Render Cloud (UTC containers)
IST_TIMEZONE = ZoneInfo("Asia/Kolkata")

def get_now_ist() -> datetime:
    """Returns current datetime in Indian Standard Time (Asia/Kolkata)."""
    return datetime.now(IST_TIMEZONE)

def get_today_ist() -> str:
    """Returns current date in YYYY-MM-DD in IST."""
    return get_now_ist().strftime("%Y-%m-%d")

def get_now_str_ist() -> str:
    """Returns current timestamp string in YYYY-MM-DD HH:MM:SS in IST."""
    return get_now_ist().strftime("%Y-%m-%d %H:%M:%S")

# =====================================================================
# 1. CORE OPERATIONAL MODES & CAPITAL WALLET
# =====================================================================
PAPER_TRADING_MODE = True       # 100% Virtual Ledger (₹0 Real Money at Risk)
PORT = int(os.environ.get("PORT", 5001)) # Webhook Server Port (Render passes PORT env)
HOST = "0.0.0.0"

# 30-Day Campaign & Capital Cap (Strict No-Infinite-Money Rule)
INITIAL_WALLET_CAPITAL = 100000.0        # Strict ₹1,00,000 INR Starting Seed Fund (1 Lakh)
CAMPAIGN_START_DATE = "2026-11-25"       # Fresh 30-Day Horizon Start Date
CAMPAIGN_DURATION_DAYS = 30              # 30-Day Evaluation Campaign Window
MAX_MARGIN_PER_TRADE_PCT = 0.50          # Max 50% wallet margin allocation per trade (₹50,000)
CAPITAL_PRESERVATION_FLOOR = round(INITIAL_WALLET_CAPITAL * 0.70, 2)  # -30% max drawdown floor
TARGET_ROI_PCT = 20.0                    # Institutional Target: +20.0% Net ROI in 30 days

# =====================================================================
# 2. THE 13 IRON ARMOR RULES (DISCIPLINE LOCKS)
# =====================================================================
# Rule 1 & 2: Daily Trade & Loss Limits
MAX_DAILY_TRADES = 4            # Default 4 trades per day (Discipline baseline)
MAX_DAILY_LOSS_RUPEES = 2500    # Maximum daily risk limit (Hard shutdown)
DEFAULT_LOT_SIZE = 65           # 1 Lot Nifty (or 25/50 depending on contract)

def get_max_daily_trades(target_date: Optional[str] = None) -> int:
    """
    Returns dynamic daily trade quota.
    Supports date-specific overrides in DB (e.g., today only).
    If no override exists for target_date, falls back to MAX_DAILY_TRADES (4).
    """
    try:
        import database
        if not target_date:
            target_date = get_today_ist()
        override_date = database.get_config("max_trades_override_date")
        if override_date == target_date:
            val = database.get_config("max_trades_override_value")
            if val is not None:
                return int(val)
    except Exception:
        pass
    return MAX_DAILY_TRADES

def get_max_daily_loss(target_date: Optional[str] = None) -> float:
    """
    Returns dynamic daily loss limit.
    Supports date-specific overrides in DB (e.g., today only).
    If no override exists for target_date, falls back to MAX_DAILY_LOSS_RUPEES (2500.0).
    """
    try:
        import database
        if not target_date:
            target_date = get_today_ist()
        override_date = database.get_config("max_loss_override_date")
        if override_date == target_date:
            val = database.get_config("max_loss_override_value")
            if val is not None:
                return float(val)
    except Exception:
        pass
    return float(MAX_DAILY_LOSS_RUPEES)

# Rule 3 & 4: Time Windows
MARKET_START_TIME = time(9, 30) # No trade before 9:30 AM (avoid opening noise)
MARKET_END_TIME = time(14, 45)   # No new entries after 2:45 PM
AUTO_SQUARE_OFF_TIME = time(15, 15) # Mandatory exit at 3:15 PM

# Rule 5: European Open Blackout (1:25 PM to 1:45 PM IST)
EURO_BLACKOUT_START = time(13, 25)
EURO_BLACKOUT_END = time(13, 45)

# Rule 5B: Volatility-Gated Midday Defense Window (11:30 AM to 1:15 PM IST)
# Protects against low-liquidity theta decay chop without starving trade count.
MIDDAY_START_TIME = time(11, 30)
MIDDAY_END_TIME = time(13, 15)
MIDDAY_MIN_CANDLE_RANGE = 18.0       # Minimum 5m candle range in spot (pts) to allow midday trades
MIDDAY_SCALP_TARGET_POINTS = 20.0    # Positive-expectancy scalp target floor (respects 1:1.8 R:R)

# Rule 6: Duplicate Webhook Protection (Idempotency)
DEBOUNCE_WINDOW_SECONDS = 60    # Reject duplicate alerts within 60s

# Rule 7: Option Premium Sweet Spot & Real Market Strike Selection
MIN_OPTION_PREMIUM = 50.0       # Ignore cheap decaying far-OTM lottery options (< ₹50)
MAX_OPTION_PREMIUM = 450.0      # Realistic ceiling for Weekly ATM/Slight ITM options (₹150 to ₹350)
DEFAULT_ASSUMED_PREMIUM = None  # Strictly disallow dummy prices. Must fetch real live exchange quote!

# Rule 8: Micro-Stop-Loss & Targets (Buchanan + Passarelli Dynamic Greeks Engine)
ENABLE_GREEKS_DYNAMIC_SL = True     # Dynamic SL derived from Delta, ATR, and Volatility
DEFAULT_SPOT_ATR = 22.0             # Default 5-minute candle ATR for Nifty 50
SPOT_NOISE_MULTIPLIER = 1.3         # 1.3x ATR breathing room to eliminate noise shakeouts
TARGET_RR_RATIO = 1.8               # 1:1.8 Risk-to-Reward Ratio (Institutional Target)
MAX_SL_PREMIUM_PCT = 0.15           # Max 15% of premium risked on any trade
MIN_SL_POINTS = 6.0                 # Minimum floor SL points
MAX_SL_POINTS = None                # Optional ceiling for per-trade Micro-SL; None allows Greek Buchanan model (up to 25 pts)
DEFAULT_MICRO_SL_POINTS = 14.0      # Fallback baseline SL
DEFAULT_TARGET_POINTS = 27.0        # Positive-expectancy Greek 1:1.8 Target (+27 pts)
ENABLE_VIX_ADAPTIVE = True          # Scales SL/TP based on India VIX regime

def get_max_sl_points() -> Optional[float]:
    """Returns dynamic per-trade stop loss point ceiling (supports DB override)."""
    try:
        import database
        val = database.get_config("max_sl_points_override")
        if val is not None:
            return float(val)
    except Exception:
        pass
    val = globals().get("MAX_SL_POINTS", None)
    return float(val) if val is not None else None

# Rule 9: Reality-Proof 3-Stage Bracket Engine (Solves Breakeven Choke Flaw)
# Stage 1: Soft Risk Buffer (Leaves 6.0 pts breathing room for 2-tick pullback wicks, slashes risk 60%)
SOFT_SL_TRIGGER_POINTS = 7.5        # At +7.5 pts gain: Move SL to Entry - 6.0 pts
SOFT_SL_BUFFER_POINTS = 6.0         # Breathing room buffer below entry
# Stage 2: True Cost Lock (Risk-Free Ride once trade develops momentum)
COST_LOCK_TRIGGER_POINTS = 11.0     # At +11.0 pts gain: Move SL to Entry + BID_ASK_FRICTION_POINTS
# Legacy milestones preserved for backward compatibility
MILESTONE_1_TRIGGER = 11.0          # Cost lock threshold
MILESTONE_2_TRIGGER = 18.0          # Profit lock threshold (+6 pts)
MILESTONE_3_TRIGGER = 26.0          # Trend runner threshold (+14 pts)

# Rule 9B: Trend Pullback Re-entry & Momentum Tracking
TREND_PULLBACK_EMA_PERIOD = 20      # 20 EMA bounce re-entry filter

# Rule 10: Exhaustion Candle Filter (Avoid Buying the Top of a Giant Candle)
MAX_CANDLE_RANGE_POINTS = 65.0  # Scaled for Nifty 25,600+ (~3.0x ATR). If range > 65 pts, inspect wick exhaustion

# Rule 11: Theta Decay & Time Stagnation Protection (Gap #2)
STAGNATION_TIMEOUT_MINUTES = 45 # Exit if position stagnant after 45 minutes
STAGNATION_MIN_GAIN_POINTS = 5.0 # Minimum gain required to avoid stagnation exit

# Rule 12: Real Market Execution Friction & Bid-Ask Slippage (Gap #4)
BID_ASK_FRICTION_POINTS = 0.6   # Real spread between Ask buy & Bid exit

# Rule 13: Active Background Position Monitor Daemon (Gap #1)
MONITOR_POLL_INTERVAL_SECONDS = 3 # Background polling frequency

# Rule 14: Confluence Trend Runner (Unlimited Upside on Monster Days)
ENABLE_CONFLUENCE_TREND_RUNNER = True # Unlock Ratchet Trailing on Strong Confluence
RUNNER_MACRO_THRESHOLD = 15           # Required Macro Radar score (+15 for CE, -15 for PE)
RUNNER_TRAIL_OFFSET_POINTS = 10.0     # Points to trail behind peak price on runners (tightened from 15.0)
ENABLE_UNIVERSAL_TRAILING = False     # Baseline: allows test suite TARGET_HIT; enabled dynamically in prod
HTF_TREND_SHIELD_POINTS = 60.0        # Strict block on counter-trend trades if Nifty moved >60 pts from Open
HTF_TREND_SHIELD_PCT = 0.30           # Strict block on counter-trend trades if Nifty changed >0.30%

def get_enable_universal_trailing() -> bool:
    """Returns dynamic universal trailing setting (supports DB override)."""
    try:
        import database
        val = database.get_config("enable_universal_trailing")
        if val is not None:
            return val.lower() in ("1", "true", "yes")
    except Exception:
        pass
    return bool(globals().get("ENABLE_UNIVERSAL_TRAILING", False))

# =====================================================================
# 3. MACRO RADAR & OPTION CHAIN CONFLUENCE (LOOSELY COUPLED)
# =====================================================================
ENABLE_MACRO_RADAR = True        # Fetches pre-market global cues & VIX
ENABLE_OI_SHIELD = True          # Tracks PCR, Call/Put Walls & Max Pain
ENFORCE_OI_HARD_FILTER = False   # False = Advisory only (Safe). True = Rejects headwind trades.

# =====================================================================
# 4. TELEGRAM NOTIFICATIONS
# =====================================================================
# Credentials loaded strictly from environment / .env (no hardcoded secrets)
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# =====================================================================
# 5. DHANHQ BROKER INTEGRATION & RUNTIME SECURITY FLAGS
# =====================================================================
DHAN_CLIENT_ID = os.environ.get("DHAN_CLIENT_ID", "")
DHAN_ACCESS_TOKEN = os.environ.get("DHAN_ACCESS_TOKEN", "")
ENABLE_DHAN_BROKER = os.environ.get("ENABLE_DHAN_BROKER", "1") == "1"

# Fyers API v3 (Official Market Data & Option Chain Feed — Read-Only Paper Mode)
FYERS_APP_ID = os.environ.get("FYERS_APP_ID", "")
FYERS_SECRET_KEY = os.environ.get("FYERS_SECRET_KEY", "")
FYERS_REDIRECT_URI = os.environ.get("FYERS_REDIRECT_URI", "https://trade.fyers.in/api-login/redirect-uri/index.html")
FYERS_ACCESS_TOKEN = os.environ.get("FYERS_ACCESS_TOKEN", "")
ENABLE_FYERS_DATA = os.environ.get("ENABLE_FYERS_DATA", "1") == "1"
ENABLE_ANGEL_DATA = os.environ.get("ENABLE_ANGEL_DATA", "1") == "1"

EC2_PUBLIC_IP = os.environ.get("EC2_PUBLIC_IP", "3.104.77.17")
WEBHOOK_SECRET = os.environ.get("IRON_BOT_SECRET", "")
ALLOW_LIVE_ORDERS = os.environ.get("IRON_BOT_ALLOW_LIVE_ORDERS", "0") == "1"
_RAW_ACTIVE_BROKER = os.environ.get("ACTIVE_BROKER", "NONE").strip().upper()
ACTIVE_BROKER = _RAW_ACTIVE_BROKER if _RAW_ACTIVE_BROKER in ("NONE", "ANGEL", "DHAN", "FYERS") else "NONE"
MAX_SLIPPAGE_POINTS = 15.0

# Quote freshness & monitor safety thresholds
MAX_QUOTE_AGE_SECONDS = float(os.environ.get("MAX_QUOTE_AGE_SECONDS", "20.0"))
MONITOR_QUOTE_TTL_SECONDS = float(os.environ.get("MONITOR_QUOTE_TTL_SECONDS", "5.0"))
GLITCH_MAX_CONSECUTIVE = int(os.environ.get("GLITCH_MAX_CONSECUTIVE", "3"))
ALLOW_SIMULATED_ENTRY = os.environ.get("ALLOW_SIMULATED_ENTRY", "0") == "1"

# =====================================================================
# 6. DUAL-SLEEVE STRATEGY CONFIGURATION & YEARLY COMPOUNDING
# =====================================================================
# Option A (D1 — Directional Buying on 1L Wallet): 15M BB-KC Squeeze Release + MACD + ADX < 16 + ITM 0.70 Delta
ACTIVE_STRATEGY_MODE = os.environ.get("ACTIVE_STRATEGY_MODE", "15M_BBKC_ADX16").strip().upper()
SQUEEZE_TIMEFRAME = "15"
SQUEEZE_ADX_MAX = 16.0
SQUEEZE_TARGET_DELTA = 0.70
SQUEEZE_MAX_OPTION_PREMIUM = 800.0
SQUEEZE_MIN_OPTION_PREMIUM = 25.0
SQUEEZE_SL_ATR_MULT = 0.70
SQUEEZE_SL_MIN_POINTS = 12.0
SQUEEZE_SL_MAX_POINTS = 35.0
SQUEEZE_RATCHET_STAGE1_R = 1.4
SQUEEZE_RATCHET_STAGE1_LOCK_R = 0.4
SQUEEZE_RATCHET_STAGE2_R = 2.2
SQUEEZE_RATCHET_TRAIL_R = 0.7
SQUEEZE_ALLOCATION_PER_LOT = 50000.0
SQUEEZE_ENABLE_YEARLY_COMPOUNDING = True
SQUEEZE_ENTRY_START = time(9, 30)
SQUEEZE_ENTRY_END = time(14, 15)

# Option B (A3 — 0-DTE Expiry-Day Auto-Straddle on Separate 2L Virtual Ledger)
ENABLE_0DTE_STRADDLE_SLEEVE = os.environ.get("ENABLE_0DTE_STRADDLE_SLEEVE", "1") == "1"
STRADDLE_INITIAL_CAPITAL = 200000.0
STRADDLE_ALLOCATION_PER_LOT = 200000.0
STRADDLE_ENABLE_YEARLY_COMPOUNDING = True
STRADDLE_ENTRY_START = time(9, 25)
STRADDLE_ENTRY_END = time(9, 28)
STRADDLE_LEG_SL_PCT = 0.40
STRADDLE_EXIT_TIME = time(15, 15)


def get_active_strategy_mode() -> str:
    """Returns active Option A directional strategy ('15M_BBKC_ADX16' or 'UT_BOT')."""
    try:
        import database
        val = database.get_config("active_strategy_mode")
        if val:
            mode = val.strip().upper()
            if mode in ("15M_BBKC_ADX16", "UT_BOT"):
                return mode
    except Exception:
        pass
    mode = str(globals().get("ACTIVE_STRATEGY_MODE", "15M_BBKC_ADX16")).strip().upper()
    return mode if mode in ("15M_BBKC_ADX16", "UT_BOT") else "15M_BBKC_ADX16"


def get_enable_0dte_straddle() -> bool:
    """Returns whether Option B 0-DTE straddle sleeve is active (supports DB override)."""
    try:
        import database
        val = database.get_config("enable_0dte_straddle_sleeve")
        if val is not None:
            return val.strip().lower() in ("1", "true", "yes")
    except Exception:
        pass
    return bool(globals().get("ENABLE_0DTE_STRADDLE_SLEEVE", True))

