"""
Telegram Notification Engine for Iron Bot
Sends instant alerts to Chirag's phone when trades trigger, trail, or close.
"""

import os
import queue
import threading
import urllib.request
import urllib.parse
import json
import logging
import ssl
from typing import Optional
import config
from config import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID

logger = logging.getLogger("IronBot.Telegram")

_ssl_ctx = ssl.create_default_context()
if os.environ.get("IRON_BOT_INSECURE_SSL") == "1":
    _ssl_ctx.check_hostname = False
    _ssl_ctx.verify_mode = ssl.CERT_NONE

_ALERT_QUEUE: "queue.Queue[tuple[str, str, str]]" = queue.Queue(maxsize=256)
_worker_lock = threading.Lock()
_worker_started = False


def _get_telegram_creds():
    """Dynamically resolves Telegram credentials so post-import .env updates take effect."""
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or getattr(config, "TELEGRAM_BOT_TOKEN", "") or TELEGRAM_BOT_TOKEN).strip()
    chat_id = (os.environ.get("TELEGRAM_CHAT_ID") or getattr(config, "TELEGRAM_CHAT_ID", "") or TELEGRAM_CHAT_ID).strip()
    return token, chat_id


def _dispatch_telegram_http(message: str, token: str, chat_id: str) -> bool:
    """Performs blocking HTTP POST to Telegram Bot API on the dedicated background worker."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    for parse_mode in ("Markdown", None):
        payload = {"chat_id": chat_id, "text": message}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, context=_ssl_ctx, timeout=10) as response:
                result = response.read().decode("utf-8")
                print(f"[TELEGRAM SUCCESS] Status: {response.status} | Result: {result}", flush=True)
                return response.status == 200
        except urllib.error.HTTPError as e:
            try:
                err_body = e.read().decode("utf-8", errors="ignore")
            finally:
                e.close()
            if parse_mode and e.code == 400 and "can't parse entities" in err_body.lower():
                logger.warning("Telegram Markdown parse failed (HTTP 400); retrying as plain text.")
                continue
            print(f"[TELEGRAM HTTP ERROR] Code: {e.code} | Reason: {err_body}", flush=True)
            logger.error(f"Telegram HTTP Error {e.code}: {err_body}")
            return False
        except Exception as e:
            print(f"[TELEGRAM GENERAL ERROR] {e}", flush=True)
            logger.error(f"Failed to send Telegram message: {e}")
            return False
    return False


def _telegram_worker_loop():
    while True:
        item = _ALERT_QUEUE.get()
        try:
            message, token, chat_id = item
            _dispatch_telegram_http(message, token, chat_id)
        except Exception as e:
            logger.error(f"Telegram worker dispatch error: {e}")
        finally:
            _ALERT_QUEUE.task_done()


def _ensure_worker_started():
    global _worker_started
    if _worker_started:
        return
    with _worker_lock:
        if not _worker_started:
            t = threading.Thread(target=_telegram_worker_loop, name="TelegramWorker", daemon=True)
            t.start()
            _worker_started = True


def flush_queue(timeout: float = 5.0) -> bool:
    """Waits briefly for queued notifications to finish draining (useful for shutdown/tests)."""
    import time as _time
    deadline = _time.monotonic() + max(0.0, timeout)
    while _ALERT_QUEUE.unfinished_tasks > 0 and _time.monotonic() < deadline:
        _time.sleep(0.01)
    return _ALERT_QUEUE.unfinished_tasks == 0


def send_telegram_alert(message: str) -> bool:
    """Non-blocking alert enqueue so Telegram network latency never stalls engine locks."""
    print(f"\n📢 [IRON BOT ALERT]\n{message}\n" + "-"*45, flush=True)
    
    if os.environ.get("IRON_BOT_TEST_MODE") == "1":
        return True

    token, chat_id = _get_telegram_creds()
    if not token or not chat_id:
        print(f"[TELEGRAM ERROR] Missing credentials. Token: {'SET' if token else 'MISSING'}, ChatID: {'SET' if chat_id else 'MISSING'}", flush=True)
        return False

    _ensure_worker_started()
    try:
        _ALERT_QUEUE.put_nowait((message, token, chat_id))
        return True
    except queue.Full:
        logger.warning("Telegram alert queue full; dropping oldest/overflow notification to avoid blocking engine lock.")
        return False

def notify_entry(symbol: str, signal_type: str, entry_price: float, sl_price: float, target_price: float, quantity: int, oi_advisory: str = "", is_runner: bool = False):
    risk_pts = round(entry_price - sl_price if "BUY" in signal_type or "CE" in signal_type else sl_price - entry_price, 1)
    risk_rupees = round(risk_pts * quantity, 2)
    
    safe_advisory = oi_advisory.replace("_", " ")
    advisory_line = f"🧭 *Market Structure:* {safe_advisory}\n" if oi_advisory else ""
    target_line = f"🚀 *Target:* 🌊 *UNLIMITED TREND RUNNER* (Ratchet Trailing)\n" if is_runner else f"🚀 *Target:* ₹{target_price:.2f} (+{target_price - entry_price:.1f} pts)\n"

    try:
        import database
        import config
        stats = database.get_today_stats()
        trades_done = stats.get("trade_count", 1)
        max_trades = getattr(config, "get_max_daily_trades", lambda: getattr(config, "MAX_DAILY_TRADES", 4))()
        status_line = f"🔒 *Status:* Trade {trades_done}/{max_trades} Active. Discipline locks ON!"
    except Exception:
        status_line = "🔒 *Status:* Trade Active. Discipline locks ON!"

    try:
        import config
        _lot_sz = max(1, int(getattr(config, "DEFAULT_LOT_SIZE", 65)))
    except Exception:
        _lot_sz = 65
    lots = max(1, round(int(quantity) / _lot_sz))
    lot_label = f"{lots} Lot{'s' if lots != 1 else ''}"

    msg = (
        f"🤖 *IRON BOT: NEW TRADE TRIGGERED*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📌 *Signal:* `{signal_type}`\n"
        f"🎯 *Strike:* `{symbol}` ({lot_label}: {quantity} Qty)\n"
        f"💵 *Entry Price:* ₹{entry_price:.2f}\n"
        f"🛑 *Micro-SL:* ₹{sl_price:.2f} (Risk: {risk_pts} pts | ₹{risk_rupees})\n"
        f"{target_line}"
        f"{advisory_line}"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"{status_line}"
    )
    send_telegram_alert(msg)

def notify_trailing_update(symbol: str, milestone: str, new_sl: float, locked_profit: float):
    msg = (
        f"🛡️ *IRON BOT: RISK SHIELD ACTIVATED*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 *Strike:* `{symbol}`\n"
        f"📈 *Milestone:* {milestone}\n"
        f"🔒 *New Trailing SL:* ₹{new_sl:.2f}\n"
        f"💰 *Guaranteed Lock:* ₹{locked_profit:.2f}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"✨ *Trade is now 100% Risk-Free!*"
    )
    send_telegram_alert(msg)

def notify_exit(symbol: str, exit_price: float, reason: str, pnl_points: float, pnl_rupees: float):
    emoji = "🟢" if pnl_rupees >= 0 else "🔴"
    try:
        import database
        import config
        stats = database.get_today_stats()
        trades_done = stats.get("trade_count", 0)
        max_trades = getattr(config, "get_max_daily_trades", lambda: getattr(config, "MAX_DAILY_TRADES", 4))()
        is_locked = stats.get("is_locked", 0)
        if is_locked or trades_done >= max_trades:
            state_line = f"🔒 *System State:* DAILY LIMIT REACHED ({trades_done}/{max_trades}). Hibernating till tomorrow!"
        else:
            state_line = f"🔄 *System State:* ACTIVE ({trades_done}/{max_trades} Trades Used). Awaiting next signal!"
    except Exception:
        state_line = "🔒 *System State:* Trade closed."

    msg = (
        f"{emoji} *IRON BOT: TRADE CLOSED*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 *Strike:* `{symbol}`\n"
        f"🚪 *Exit Price:* ₹{exit_price:.2f}\n"
        f"📋 *Reason:* `{reason}`\n"
        f"📊 *Net P&L Points:* `{pnl_points:+.1f} pts`\n"
        f"💰 *Net Cash:* `{pnl_rupees:+.2f} INR`\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"{state_line}"
    )
    send_telegram_alert(msg)

def notify_rejection(reason: str, signal_data: dict):
    msg = (
        f"⛔ *IRON BOT: TRADE REJECTED BY ARMOR*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"⚠️ *Blocked Reason:* {reason}\n"
        f"📡 *Signal:* `{signal_data.get('signal', 'N/A')}` @ Spot {signal_data.get('spot', 'N/A')}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🛡️ *Rule Enforced:* Protecting capital from trap/overtrading!"
    )
    send_telegram_alert(msg)


def notify_straddle_entry(
    atm_strike: int,
    ce_entry: float,
    ce_sl: float,
    pe_entry: float,
    pe_sl: float,
    lots: int,
    qty: int,
    expiry_str: str,
):
    total_prem = round(ce_entry + pe_entry, 2)
    msg = (
        f"⚡ *OPTION B (0-DTE STRADDLE): ENTERED*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📅 *Expiry:* `{expiry_str}` | *Size:* {lots} Lot ({qty} Qty)\n"
        f"🎯 *Short ATM:* `{atm_strike}` (Total Credit: ₹{total_prem:.2f})\n"
        f"📈 *CE Short:* ₹{ce_entry:.2f} | *SL (+40%):* ₹{ce_sl:.2f}\n"
        f"📉 *PE Short:* ₹{pe_entry:.2f} | *SL (+40%):* ₹{pe_sl:.2f}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🛡️ *Legs Monitored Independently till 15:15 IST*"
    )
    send_telegram_alert(msg)


def notify_straddle_leg_exit(
    straddle_id: int,
    leg: str,
    symbol: str,
    exit_price: float,
    reason: str,
    pnl_points: float,
    pnl_rupees: float,
    parent_status: str,
    total_pnl_rupees: float,
):
    emoji = "🟢" if pnl_rupees >= 0 else "🔴"
    status_line = (
        f"🏁 *Straddle #{straddle_id} CLOSED | Total Net:* `₹{total_pnl_rupees:+.2f}`"
        if parent_status == "CLOSED"
        else f"⚡ *Surviving leg still ACTIVE on Straddle #{straddle_id}*"
    )
    msg = (
        f"{emoji} *OPTION B (0-DTE STRADDLE): {leg} LEG CLOSED*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 *Strike:* `{symbol}` @ ₹{exit_price:.2f}\n"
        f"📋 *Reason:* `{reason}`\n"
        f"📊 *Leg P&L:* `{pnl_points:+.1f} pts` (`₹{pnl_rupees:+.2f}`)\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"{status_line}"
    )
    send_telegram_alert(msg)
