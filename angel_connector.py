"""
Angel One SmartAPI Institutional Broker Gateway for Iron Bot
Automated TOTP session generator, market data feeder, and safety-locked order router.
Enforces Canary Virtual Mode (₹0 risk) while verifying broker connectivity.
"""

from datetime import datetime, time as dt_time, timedelta
import logging
import math
import os
import threading
import time
from typing import Any, Dict, List, Optional
import config
import database

logger = logging.getLogger("IronBot.AngelOne")

_session_lock = threading.RLock()
_smart_connect = None
_session_data = None
_last_login_time = 0.0
_candle_cache: Dict[tuple, tuple] = {}
_candle_cache_lock = threading.Lock()

NIFTY50_NSE_TOKEN = "99926000"
_ANGEL_INTERVAL_MAP = {
    "1": "ONE_MINUTE",
    "1M": "ONE_MINUTE",
    "5": "FIVE_MINUTE",
    "5M": "FIVE_MINUTE",
    "15": "FIFTEEN_MINUTE",
    "15M": "FIFTEEN_MINUTE",
    "D": "ONE_DAY",
    "1D": "ONE_DAY",
}


def _get_credentials() -> Dict[str, str]:
    """Retrieves credentials from environment or config (never hardcoded defaults)."""
    api_key = os.environ.get("ANGEL_API_KEY", getattr(config, "ANGEL_API_KEY", "")).strip()
    client_code = os.environ.get("ANGEL_CLIENT_CODE", getattr(config, "ANGEL_CLIENT_CODE", "")).strip()
    mpin = os.environ.get("ANGEL_MPIN", getattr(config, "ANGEL_MPIN", "")).strip()
    totp_secret = os.environ.get("ANGEL_TOTP_SECRET", getattr(config, "ANGEL_TOTP_SECRET", "")).strip()
    return {
        "api_key": api_key,
        "client_code": client_code,
        "mpin": mpin,
        "totp_secret": totp_secret
    }


def is_configured() -> bool:
    """Returns True when all Angel One SmartAPI TOTP credentials are configured."""
    creds = _get_credentials()
    return all(bool(creds.get(k)) for k in ("api_key", "client_code", "mpin", "totp_secret"))


def reset_session() -> None:
    """Clears cached SmartConnect session so next call performs a fresh TOTP login."""
    global _smart_connect, _session_data, _last_login_time
    with _session_lock:
        _smart_connect = None
        _session_data = None
        _last_login_time = 0.0
    with _candle_cache_lock:
        _candle_cache.clear()


def get_smart_connect(force_refresh: bool = False):
    """Generates or retrieves authenticated SmartConnect instance (thread-safe)."""
    global _smart_connect, _session_data, _last_login_time

    with _session_lock:
        now = time.time()
        if not force_refresh and _smart_connect and _session_data and (now - _last_login_time < 28800):
            return _smart_connect

        try:
            import pyotp
            from SmartApi import SmartConnect
        except ImportError:
            logger.warning("[ANGEL ONE] SmartApi-python or pyotp not installed. Operating in offline paper mode.")
            return None

        creds = _get_credentials()
        if not creds["api_key"] or not creds["client_code"] or not creds["mpin"] or not creds["totp_secret"]:
            logger.warning("[ANGEL ONE] Missing credentials in .env/environment. Cannot generate session.")
            return None

        try:
            secret = creds["totp_secret"]
            pad = len(secret) % 8
            if pad != 0:
                secret += "=" * (8 - pad)

            totp_code = pyotp.TOTP(secret).now()
            smart_api = SmartConnect(api_key=creds["api_key"])

            ec2_ip = getattr(config, "EC2_PUBLIC_IP", "3.104.77.17")
            smart_api.clientPublicIp = ec2_ip
            smart_api.clientLocalIp = ec2_ip

            data = smart_api.generateSession(creds["client_code"], creds["mpin"], totp_code)
            if isinstance(data, dict) and data.get("status"):
                _smart_connect = smart_api
                _session_data = data.get("data", {})
                _last_login_time = now
                logger.info(f"✅ [ANGEL ONE] Successfully logged in as client {creds['client_code']}")
                return _smart_connect
            logger.warning(f"❌ [ANGEL ONE] Login failed: {data.get('message', data) if isinstance(data, dict) else data}")
            return None
        except Exception as e:
            logger.error(f"[ANGEL ONE] Exception during session generation: {e}")
            return None


def get_broker_status() -> Dict[str, Any]:
    """Fetches real-time status of Angel One SmartAPI connection."""
    creds = _get_credentials()
    smart_api = get_smart_connect()
    with _session_lock:
        session_snap = dict(_session_data) if isinstance(_session_data, dict) else None

    if not smart_api or not session_snap:
        return {
            "broker": "Angel One SmartAPI",
            "connected": False,
            "client_code": creds["client_code"] or "NOT_SET",
            "profile_name": "Disconnected",
            "paper_trading_locked": getattr(config, "PAPER_TRADING_MODE", True),
            "status_text": "DISCONNECTED (Session Not Active)"
        }

    try:
        ref_token = session_snap.get("refreshToken")
        profile = smart_api.getProfile(ref_token) if ref_token else {}
        name = (profile.get("data") or {}).get("name", "CHIRAG RAVAT") if isinstance(profile, dict) else "CHIRAG RAVAT"
        return {
            "broker": "Angel One SmartAPI",
            "connected": True,
            "client_code": creds["client_code"],
            "profile_name": name,
            "paper_trading_locked": getattr(config, "PAPER_TRADING_MODE", True),
            "status_text": f"CONNECTED ({name} | {creds['client_code']})"
        }
    except Exception as e:
        return {
            "broker": "Angel One SmartAPI",
            "connected": False,
            "client_code": creds["client_code"] or "NOT_SET",
            "profile_name": "Error",
            "paper_trading_locked": getattr(config, "PAPER_TRADING_MODE", True),
            "status_text": f"ERROR ({e})"
        }


def fetch_ltp(exchange: str, symbol: str, symbol_token: str) -> Optional[float]:
    """Fetches live LTP from Angel One."""
    smart_api = get_smart_connect()
    if not smart_api:
        return None
    try:
        data = smart_api.ltpData(exchange, symbol, symbol_token)
        if data.get("status") and "data" in data and "ltp" in data["data"]:
            return float(data["data"]["ltp"])
    except Exception as e:
        logger.warning(f"[ANGEL ONE] Failed to fetch LTP for {symbol}: {e}")
    return None


def _parse_angel_ts(raw_ts: Any) -> Optional[datetime]:
    """Parses Angel One ISO timestamp string into IST timezone-aware datetime."""
    if not raw_ts:
        return None
    txt = str(raw_ts).strip()
    if not txt:
        return None
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                dt = datetime.strptime(txt, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=config.IST_TIMEZONE)
    return dt.astimezone(config.IST_TIMEZONE)


def _refresh_if_stale(failed_client):
    """Refreshes SmartConnect session atomically only if failed_client is still active."""
    global _smart_connect, _session_data, _last_login_time
    with _session_lock:
        if _smart_connect is not None and _smart_connect is not failed_client:
            return _smart_connect
        _smart_connect = None
        _session_data = None
        _last_login_time = 0.0
        try:
            return get_smart_connect(force_refresh=True)
        except TypeError:
            return get_smart_connect()


def _cache_crossed_bar_boundary(angel_iv: str, fetched_wall: float, cur_wall: float, bars: List[Dict[str, Any]]) -> bool:
    """Returns True if an intraday bar confirmation boundary was crossed since cache write."""
    bar_sec = {"ONE_MINUTE": 60, "FIVE_MINUTE": 300, "FIFTEEN_MINUTE": 900}.get(angel_iv)
    if not bar_sec or not bars:
        return False
    last_ts = int(bars[-1]["time"])
    confirm_at = last_ts + bar_sec - 10
    if fetched_wall < confirm_at <= cur_wall:
        return True
    return int(fetched_wall // bar_sec) != int(cur_wall // bar_sec)


def fetch_historical_candles(
    symbol_token: str = NIFTY50_NSE_TOKEN,
    exchange: str = "NSE",
    resolution: str = "15",
    days: int = 15,
    now_ist: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """
    Fetches historical OHLCV candles from Angel One SmartAPI getCandleData using TOTP auth.
    Returns sorted list of {"time", "open", "high", "low", "close", "volume"} dicts.
    """
    res_key = str(resolution or "15").strip().upper()
    angel_iv = _ANGEL_INTERVAL_MAP.get(res_key)
    if not angel_iv:
        logger.warning(f"[ANGEL ONE] Unsupported candle resolution: {resolution!r}")
        return []

    if os.environ.get("IRON_BOT_TEST_MODE") != "1" and now_ist is None:
        ttl = 12.0 if angel_iv in ("ONE_MINUTE", "FIVE_MINUTE") else (30.0 if angel_iv == "FIFTEEN_MINUTE" else 60.0)
        cache_key = (str(exchange), str(symbol_token), angel_iv, int(days))
        now_m = time.monotonic()
        now_w = time.time()
        with _candle_cache_lock:
            cached = _candle_cache.get(cache_key)
            if cached and (now_m - cached[0]) < ttl and not _cache_crossed_bar_boundary(angel_iv, cached[1], now_w, cached[2]):
                return list(cached[2])

    smart_api = get_smart_connect()
    if not smart_api:
        return []

    cur_ist = now_ist or config.get_now_ist()
    end_dt = cur_ist.date()
    start_dt = end_dt - timedelta(days=max(1, int(days)))
    is_intraday = angel_iv in ("ONE_MINUTE", "FIVE_MINUTE", "FIFTEEN_MINUTE")
    if is_intraday and cur_ist.time() < dt_time(9, 15):
        end_dt = end_dt - timedelta(days=1)
    if start_dt > end_dt:
        return []

    max_chunk_days = 25 if angel_iv == "ONE_MINUTE" else (60 if is_intraday else 365)

    candles_by_ts: Dict[int, Dict[str, Any]] = {}
    cur_start = start_dt
    refreshed_once = False
    chunk_failed = False

    while cur_start <= end_dt:
        cur_end = min(end_dt, cur_start + timedelta(days=max_chunk_days - 1))
        from_str = cur_start.strftime("%Y-%m-%d 09:15") if is_intraday else cur_start.strftime("%Y-%m-%d 00:00")
        if not is_intraday:
            to_str = cur_end.strftime("%Y-%m-%d 23:59")
        elif cur_end == cur_ist.date():
            to_str = cur_ist.strftime("%Y-%m-%d %H:%M")
        else:
            to_str = cur_end.strftime("%Y-%m-%d 15:30")
        req_params = {
            "exchange": exchange,
            "symboltoken": str(symbol_token),
            "interval": angel_iv,
            "fromdate": from_str,
            "todate": to_str,
        }

        resp = None
        for attempt in range(2):
            try:
                resp = smart_api.getCandleData(req_params)
            except Exception as e:
                logger.warning(f"[ANGEL ONE] getCandleData exception ({angel_iv} {from_str}..{to_str}): {e}")
                resp = None
                break

            if isinstance(resp, dict) and resp.get("status"):
                break

            err_code = str((resp or {}).get("errorcode") or "").upper() if isinstance(resp, dict) else ""
            err_msg = str((resp or {}).get("message") or "").lower() if isinstance(resp, dict) else ""
            is_auth_err = (
                err_code in ("AG8001", "AG8002", "AG8003", "AB8050", "AB8051")
                or any(tok in err_msg for tok in ("invalid token", "expired", "unauthorized", "session"))
            )
            if is_auth_err and not refreshed_once and attempt == 0:
                refreshed_once = True
                logger.info("[ANGEL ONE] Session expired during candle fetch; refreshing TOTP session...")
                smart_api = _refresh_if_stale(smart_api)
                if not smart_api:
                    return []
                continue
            logger.warning(f"[ANGEL ONE] getCandleData failed ({angel_iv}): {resp}")
            break

        if not isinstance(resp, dict) or not resp.get("status"):
            chunk_failed = True
            break

        for bar in resp.get("data") or []:
            if not isinstance(bar, (list, tuple)) or len(bar) < 5:
                continue
            dt_ist = _parse_angel_ts(bar[0])
            if dt_ist is None:
                continue
            if is_intraday and (dt_ist.time() < dt_time(9, 15) or dt_ist.time() >= dt_time(15, 30)):
                continue
            try:
                o, h, l, c = float(bar[1]), float(bar[2]), float(bar[3]), float(bar[4])
                v = int(float(bar[5])) if len(bar) > 5 and bar[5] is not None else 0
            except (TypeError, ValueError):
                continue
            if not all(math.isfinite(x) and x > 0.0 for x in (o, h, l, c)) or h < l:
                continue
            ts = int(dt_ist.timestamp())
            candles_by_ts[ts] = {
                "time": ts,
                "open": round(o, 2),
                "high": round(h, 2),
                "low": round(l, 2),
                "close": round(c, 2),
                "volume": max(0, v),
            }

        cur_start = cur_end + timedelta(days=1)

    if chunk_failed:
        return []

    result = [candles_by_ts[k] for k in sorted(candles_by_ts)]
    if result and os.environ.get("IRON_BOT_TEST_MODE") != "1" and now_ist is None:
        cache_key = (str(exchange), str(symbol_token), angel_iv, int(days))
        with _candle_cache_lock:
            _candle_cache[cache_key] = (time.monotonic(), time.time(), list(result))
    return result


def fetch_intraday_candles_5m(days: int = 7) -> List[Dict[str, Any]]:
    """Returns sorted 5-minute NIFTY 50 candles from Angel One SmartAPI."""
    return fetch_historical_candles(symbol_token=NIFTY50_NSE_TOKEN, exchange="NSE", resolution="5", days=days)


def fetch_intraday_candles_15m(days: int = 15) -> List[Dict[str, Any]]:
    """Returns sorted 15-minute NIFTY 50 candles from Angel One SmartAPI."""
    return fetch_historical_candles(symbol_token=NIFTY50_NSE_TOKEN, exchange="NSE", resolution="15", days=days)


def route_order_to_broker(trade_params: Dict[str, Any]) -> Dict[str, Any]:
    """
    Broker Order Router with Institutional Safety Lock.
    When PAPER_TRADING_MODE = True, guarantees ₹0 is placed at broker.
    """
    if getattr(config, "PAPER_TRADING_MODE", True):
        logger.info(
            f"[ANGEL SAFETY LOCK] Order intercepted for {trade_params.get('symbol')} "
            f"qty={trade_params.get('quantity')}. Mode=PAPER. No real order placed."
        )
        return {
            "status": "INTERCEPTED",
            "mode": "PAPER_TRADING",
            "symbol": trade_params.get("symbol"),
            "quantity": trade_params.get("quantity"),
            "order_id": "VIRTUAL_ORDER",
            "broker_pushed": False,
            "message": "Paper Trading active. Order safely executed on virtual ledger."
        }

    if not getattr(config, "ALLOW_LIVE_ORDERS", False):
        logger.error("[ANGEL ONE] LIVE ORDER BLOCKED: exit/SL routing not implemented (set IRON_BOT_ALLOW_LIVE_ORDERS=1 only after full exit routing).")
        return {"status": "BLOCKED", "message": "Live routing disabled by safety switch"}

    # Live Mode Execution (Guarded by double confirmation)
    smart_api = get_smart_connect()
    if not smart_api:
        logger.error("[ANGEL ONE] Cannot route live order: SmartAPI not connected!")
        return {"status": "ERROR", "message": "Broker not connected"}

    try:
        order_params = {
            "variety": "NORMAL",
            "tradingsymbol": trade_params["symbol"],
            "symboltoken": trade_params.get("symbol_token", ""),
            "transactiontype": "BUY" if "BUY" in trade_params["signal_type"] else "SELL",
            "exchange": "NFO",
            "ordertype": "MARKET",
            "producttype": "INTRADAY",
            "duration": "DAY",
            "quantity": str(trade_params["quantity"])
        }
        res = smart_api.placeOrder(order_params)
        logger.info(f"🚀 [ANGEL ONE] Live order dispatched: {res}")
        return {"status": "SUBMITTED", "broker_response": res}
    except Exception as e:
        logger.error(f"[ANGEL ONE] Order placement exception: {e}")
        return {"status": "ERROR", "message": str(e)}


def place_sl_order(trade_params: Dict[str, Any]) -> Dict[str, Any]:
    """Places broker-side SL-M protective stop order (intercepted cleanly in PAPER mode)."""
    if getattr(config, "PAPER_TRADING_MODE", True):
        return {
            "status": "INTERCEPTED",
            "mode": "PAPER_TRADING",
            "symbol": trade_params.get("symbol"),
            "trigger_price": trade_params.get("sl_price"),
            "broker_pushed": False,
        }
    if not getattr(config, "ALLOW_LIVE_ORDERS", False):
        return {"status": "BLOCKED", "message": "Live SL routing disabled by safety switch"}

    smart_api = get_smart_connect()
    if not smart_api:
        return {"status": "ERROR", "message": "Broker not connected"}

    try:
        sl_px = float(trade_params["sl_price"])
        order_params = {
            "variety": "STOPLOSS",
            "tradingsymbol": trade_params["symbol"],
            "symboltoken": trade_params.get("symbol_token", ""),
            "transactiontype": "SELL",
            "exchange": "NFO",
            "ordertype": "STOPLOSS_MARKET",
            "producttype": "INTRADAY",
            "duration": "DAY",
            "triggerprice": str(round(sl_px, 2)),
            "quantity": str(trade_params["quantity"]),
        }
        res = smart_api.placeOrder(order_params)
        logger.info(f"🛡️ [ANGEL ONE] Live SL-M order placed: {res}")
        return {"status": "SUBMITTED", "broker_response": res}
    except Exception as e:
        logger.error(f"[ANGEL ONE] SL-M placement exception: {e}")
        return {"status": "ERROR", "message": str(e)}


def route_exit_to_broker(trade_params: Dict[str, Any], exit_reason: str = "EXIT") -> Dict[str, Any]:
    """Dispatches live market SELL exit order to Angel One (intercepted cleanly in PAPER mode)."""
    if getattr(config, "PAPER_TRADING_MODE", True):
        logger.info(
            f"[ANGEL SAFETY LOCK] Exit intercepted for {trade_params.get('symbol')} ({exit_reason}). Mode=PAPER."
        )
        return {
            "status": "INTERCEPTED",
            "mode": "PAPER_TRADING",
            "symbol": trade_params.get("symbol"),
            "reason": exit_reason,
            "broker_pushed": False,
        }
    if not getattr(config, "ALLOW_LIVE_ORDERS", False):
        return {"status": "BLOCKED", "message": "Live exit routing disabled by safety switch"}

    smart_api = get_smart_connect()
    if not smart_api:
        return {"status": "ERROR", "message": "Broker not connected"}

    try:
        order_params = {
            "variety": "NORMAL",
            "tradingsymbol": trade_params["symbol"],
            "symboltoken": trade_params.get("symbol_token", ""),
            "transactiontype": "SELL",
            "exchange": "NFO",
            "ordertype": "MARKET",
            "producttype": "INTRADAY",
            "duration": "DAY",
            "quantity": str(trade_params["quantity"]),
        }
        res = smart_api.placeOrder(order_params)
        logger.info(f"🏁 [ANGEL ONE] Live exit order dispatched ({exit_reason}): {res}")
        return {"status": "SUBMITTED", "broker_response": res}
    except Exception as e:
        logger.error(f"[ANGEL ONE] Live exit exception ({exit_reason}): {e}")
        return {"status": "ERROR", "message": str(e)}


def run_8am_handshake(force: bool = False) -> Dict[str, Any]:
    """
    Daily 8:00 AM IST Pre-Market Automated Handshake for Angel One SmartAPI.
    Generates TOTP session, checks daily limits, reads macro sentiment, and dispatches status briefing to Telegram.
    """
    logger.info("[ANGEL 8AM] Running pre-market broker handshake check...")
    status = get_broker_status()
    stats = database.get_today_stats()

    trade_count = stats.get("trade_count", 0)
    max_trades = getattr(config, "get_max_daily_trades", lambda: getattr(config, "MAX_DAILY_TRADES", 4))()
    max_loss = getattr(config, "get_max_daily_loss", lambda: getattr(config, "MAX_DAILY_LOSS_RUPEES", 2500))()

    macro_info = "Neutral"
    vix_val = "15.0"
    try:
        import macro_radar
        m = macro_radar.get_macro_sentiment()
        macro_info = f"{m.get('bias', 'Neutral')} ({m.get('score', 0):+d}/100)"
        vix_val = f"{m.get('vix', {}).get('price', 15.0):.1f}"
    except Exception:
        pass

    if status.get("connected"):
        name = status.get("profile_name", "CHIRAG RAVAT")
        client = status.get("client_code", "")
        msg = (
            "🌅 *8:00 AM PRE-MARKET BRIEFING: GREEN*\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 *Broker:* Angel One SmartAPI (🟢 CONNECTED)\n"
            f"🔑 *Account:* `{name}` (`{client}`)\n"
            f"🛡️ *Execution:* Canary Virtual Mode (₹0 Real Risk)\n"
            f"📊 *Daily Quota:* `{trade_count}/{max_trades} Trades` | Max Loss: `₹{max_loss}`\n"
            f"📈 *India VIX:* `{vix_val}` | *Macro:* `{macro_info}`\n"
            "🎯 *Trading Window:* 09:30 AM – 02:45 PM IST\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "✅ *System is fully armed and awaiting 09:30 AM market opening!*"
        )
        import telegram_notifier
        telegram_notifier.send_telegram_alert(msg)
        logger.info("[ANGEL 8AM] Pre-market briefing successfully dispatched to Telegram.")
        return {"status": "SUCCESS", "connected": True}
    else:
        msg = (
            "🚨 *8:00 AM PRE-MARKET WARNING: BROKER DISCONNECTED*\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "❌ Angel One SmartAPI failed to connect via TOTP!\n"
            "Please check API Key and MPIN settings in .env.\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "⚠️ Operating in offline paper mode."
        )
        import telegram_notifier
        telegram_notifier.send_telegram_alert(msg)
        return {"status": "DISCONNECTED", "connected": False}
