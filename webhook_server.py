"""
Iron Bot Webhook Gateway & Live Dashboard Server
Zero-dependency HTTP server running on Python standard library.
Handles Webhooks from GoCharting, validates 13 Iron Armor Rules, and executes via Paper Engine.
"""

from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
import hmac
import html as html_lib
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
import re
import threading
import time
import urllib.parse
from datetime import datetime
from typing import Any, Dict, Optional
import config
import database
import risk_manager
import paper_engine
import telegram_notifier
import macro_radar
import option_chain_shield
import dhan_connector
import angel_connector
import fyers_connector
import market_recorder

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        RotatingFileHandler(
            os.path.join(os.path.dirname(__file__), "iron_bot.log"),
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        ),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger("IronBot.Server")

MAX_BODY_BYTES = 65536
_SENSITIVE_KEYS = frozenset({
    "secret", "webhook_secret", "token", "access_token",
    "password", "api_key", "mpin", "totp_secret", "authorization"
})
_SECRET_QUERY_RE = re.compile(r'([?&](?:secret|key|token)=)[^&\s"]+', re.IGNORECASE)
_FORM_SECRET_RE = re.compile(
    r'(^|&)(secret|webhook_secret|token|access_token|password|api_key|mpin|totp_secret|authorization)=([^&\s]+)',
    re.IGNORECASE,
)
_JSON_SECRET_RE = re.compile(
    r'(["\'](?:secret|webhook_secret|token|access_token|password|api_key|mpin|totp_secret|authorization)["\']\s*:\s*["\'])([^"\']+)(["\'])',
    re.IGNORECASE,
)
_EXIT_RE = re.compile(
    r"(?:^|[^A-Z])(?:EXIT|CLOSE_POSITION|SQUARE_OFF|FORCE_EXIT|CLOSE\s+(?:ALL|POSITION|TRADE|CE|PE|BUY|SELL)|^CLOSE$)(?:$|[^A-Z])",
    re.IGNORECASE,
)


def _redact_string(val: str) -> str:
    """Masks sensitive parameters inside raw query/form/JSON text payloads."""
    masked = _SECRET_QUERY_RE.sub(r"\1***REDACTED***", val)
    masked = _FORM_SECRET_RE.sub(r"\1\2=***REDACTED***", masked)
    masked = _JSON_SECRET_RE.sub(r"\1***REDACTED***\3", masked)
    return masked


def _redact_payload(obj: Any) -> Any:
    """Recursively masks sensitive keys and string payloads so secrets never land in iron_bot.log or audit_logs."""
    if isinstance(obj, dict):
        return {
            k: ("***REDACTED***" if str(k).lower() in _SENSITIVE_KEYS else _redact_payload(v))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_redact_payload(v) for v in obj]
    if isinstance(obj, str):
        return _redact_string(obj)
    return obj
_glitch_state: Dict[str, Any] = {"trade_id": None, "count": 0}
_feed_down_alert_state: Dict[str, float] = {"ts": 0.0}
_monitor_heartbeat: Dict[str, float] = {"ts": 0.0}


def get_health() -> Dict[str, Any]:
    """Returns component health summary (DB connectivity, monitor heartbeat, option feed, auth status)."""
    db_ok = False
    active_count = 0
    try:
        with database.db_session() as conn:
            cur = conn.cursor()
            cur.execute("SELECT 1")
            cur.execute("SELECT COUNT(*) FROM trades WHERE status = 'ACTIVE'")
            row = cur.fetchone()
            active_count = int(row[0]) if row else 0
            db_ok = True
    except Exception as e:
        logger.warning(f"Health check DB error: {e}")

    now_ts = time.time()
    last_beat = float(_monitor_heartbeat.get("ts") or 0.0)
    beat_age = round(now_ts - last_beat, 1) if last_beat > 0 else None
    poll_interval = float(getattr(config, "MONITOR_POLL_INTERVAL_SECONDS", 3))
    monitor_alive = bool(last_beat > 0 and beat_age is not None and beat_age < max(30.0, poll_interval * 5))

    cached_snap = getattr(option_chain_shield, "_cached_data", None)
    last_fetch = float(getattr(option_chain_shield, "_last_fetch_time", 0.0) or 0.0)
    feed_age = round(now_ts - last_fetch, 1) if last_fetch > 0 else None
    feed_ok = bool(
        cached_snap
        and not cached_snap.get("is_simulated", False)
        and feed_age is not None
        and feed_age <= float(getattr(config, "MAX_QUOTE_AGE_SECONDS", 20.0))
    )
    secret_configured = bool(getattr(config, "WEBHOOK_SECRET", "") or os.environ.get("IRON_BOT_SECRET", ""))
    rec_stats = {}
    try:
        rec_stats = market_recorder.get_recording_stats()
    except Exception:
        rec_stats = {}
    scanner_source = "yahoo"
    try:
        import native_scanner
        scanner_source = getattr(native_scanner.scanner, "data_source", "yahoo")
    except Exception:
        pass

    active_straddle = False
    try:
        active_straddle = database.get_active_straddle() is not None
    except Exception:
        active_straddle = False

    return {
        "status": "OK" if db_ok else "DEGRADED",
        "db_ok": db_ok,
        "active_trades": active_count,
        "active_straddle": active_straddle,
        "strategy_mode": getattr(config, "get_active_strategy_mode", lambda: "15M_BBKC_ADX16")(),
        "straddle_enabled": getattr(config, "get_enable_0dte_straddle", lambda: True)(),
        "monitor_alive": monitor_alive,
        "monitor_beat_age_s": beat_age,
        "feed_ok": feed_ok,
        "feed_age_s": feed_age,
        "feed_source": cached_snap.get("source") if isinstance(cached_snap, dict) else None,
        "scanner_source": scanner_source,
        "fyers_configured": fyers_connector.is_configured(),
        "angel_configured": angel_connector.is_configured(),
        "market_recorder": {
            "candles_1m": rec_stats.get("candles_1m", 0),
            "candles_5m": rec_stats.get("candles_5m", 0),
            "candles_1d": rec_stats.get("candles_1d", 0),
            "option_snapshots": rec_stats.get("option_snapshots", 0),
        },
        "auth_configured": secret_configured,
        "paper_mode": bool(getattr(config, "PAPER_TRADING_MODE", True)),
        "allow_live_orders": bool(getattr(config, "ALLOW_LIVE_ORDERS", False)),
        "test_mode": os.environ.get("IRON_BOT_TEST_MODE") == "1",
        "timestamp": config.get_now_str_ist(),
    }


def monitor_tick(active: Optional[Dict[str, Any]] = None, now_ist: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """
    Executes one position monitor tick:
    - Updates monitor heartbeat
    - Enforces 15:15 IST mandatory square-off
    - Validates live option quote freshness (pauses on simulated/stale feed and rate-limits alert)
    - Uses live option spot price for +/-25 pt movement check and requires 3-tick persistence before suppressing jumps
    """
    _monitor_heartbeat["ts"] = time.time()
    now_ist = now_ist or config.get_now_ist()
    active = active if active is not None else database.get_active_trade()
    if not active:
        _glitch_state["trade_id"] = None
        _glitch_state["count"] = 0
        return None

    # B1. Mandatory 15:15 IST Square-Off Guardrail
    if now_ist.time() >= config.AUTO_SQUARE_OFF_TIME:
        logger.info(f"Mandatory 15:15 PM Square-off triggered for trade #{active['id']}.")
        return paper_engine.engine.force_exit(reason="15:15_PM_AUTO_SQUARE_OFF")

    symbol = active["symbol"]
    is_call = not risk_manager._is_put_signal(symbol)
    entry_spot = float(active.get("spot_price") or 25050.0)

    strike_match = re.search(r"NIFTY(\d+)", symbol)
    held_strike = int(strike_match.group(1)) if strike_match else round(entry_spot / 50.0) * 50

    mon_ttl = float(getattr(config, "MONITOR_QUOTE_TTL_SECONDS", 5.0))
    scanner_spot: Optional[float] = None
    try:
        import native_scanner
        ls = float(getattr(native_scanner.scanner, "last_spot", 0.0) or 0.0)
        lts = float(getattr(native_scanner.scanner, "last_spot_ts", 0.0) or 0.0)
        if ls > 0.0 and (time.time() - lts) < 90.0:
            scanner_spot = ls
    except Exception:
        scanner_spot = None

    try:
        quote = option_chain_shield.get_option_quote_by_strike(
            held_strike, is_call, spot_price=entry_spot, max_age=mon_ttl, expected_spot=scanner_spot
        )
    except TypeError:
        try:
            quote = option_chain_shield.get_option_quote_by_strike(held_strike, is_call, spot_price=entry_spot, max_age=mon_ttl)
        except TypeError:
            quote = option_chain_shield.get_option_quote_by_strike(held_strike, is_call, spot_price=entry_spot)

    try:
        live_ltp = float(quote.get("ltp") or 0.0)
    except (TypeError, ValueError):
        live_ltp = 0.0
    is_test_mode = os.environ.get("IRON_BOT_TEST_MODE") == "1"
    is_sim = bool(quote.get("is_simulated", False))
    is_stale = bool(quote.get("is_stale", False))
    has_error = bool(quote.get("error"))

    if has_error or not math.isfinite(live_ltp) or live_ltp <= 0.0 or (not is_test_mode and (is_sim or is_stale)):
        reason_tag = quote.get("error") or ("simulated fallback" if is_sim else ("stale quote" if is_stale else "non-positive/invalid LTP"))
        logger.warning(f"Position monitor pausing tick for {symbol}: NSE feed unavailable ({reason_tag}).")
        now_ts = time.time()
        if (now_ts - float(_feed_down_alert_state.get("ts") or 0.0)) >= 300.0:
            _feed_down_alert_state["ts"] = now_ts
            telegram_notifier.send_telegram_alert(
                f"⚠️ *LIVE FEED UNAVAILABLE:* Option quote invalid ({reason_tag}) while holding `{symbol}`. Position monitor waiting for fresh tick."
            )
        return {"status": "FEED_DOWN_SKIPPED", "reason": reason_tag}

    try:
        live_spot = float(quote.get("spot") or entry_spot)
        if not math.isfinite(live_spot) or live_spot <= 0.0:
            live_spot = entry_spot
    except (TypeError, ValueError):
        live_spot = entry_spot
    entry_p = float(active.get("entry_price") or live_ltp)
    spot_mv = abs(live_spot - entry_spot)

    trade_id = active.get("id")
    if _glitch_state["trade_id"] != trade_id:
        _glitch_state["trade_id"] = trade_id
        _glitch_state["count"] = 0

    max_glitch = int(getattr(config, "GLITCH_MAX_CONSECUTIVE", 3))
    if abs(live_ltp - entry_p) > 25.0 and spot_mv < 25.0:
        _glitch_state["count"] += 1
        if _glitch_state["count"] < max_glitch:
            logger.warning(
                f"⚠️ Glitch tick {_glitch_state['count']}/{max_glitch} deferred: "
                f"live_ltp={live_ltp} vs entry={entry_p} (diff={live_ltp - entry_p:.1f} pts) while spot moved {spot_mv:.1f} pts."
            )
            return {"status": "GLITCH_DEFERRED", "count": _glitch_state["count"], "ltp": live_ltp}
        logger.warning(
            f"Persistent move confirmed after {_glitch_state['count']} ticks at ₹{live_ltp} (spot_mv={spot_mv:.1f}); forwarding tick."
        )
    else:
        _glitch_state["count"] = 0

    try:
        res = paper_engine.engine.update_tick(live_ltp, now_ist=now_ist, current_spot=live_spot)
    except TypeError:
        res = paper_engine.engine.update_tick(live_ltp, now_ist=now_ist)
    if res and res.get("status") == "CLOSED":
        logger.info(f"Position #{trade_id} closed automatically: {res.get('reason')} at ₹{live_ltp}")
    return res


class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    request_queue_size = 64


class WebhookHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.timeout = float(getattr(config, "HTTP_SOCKET_TIMEOUT_SECONDS", 10.0))
        super().setup()

    def log_message(self, format: str, *args):
        msg = format % args if args else format
        msg = _SECRET_QUERY_RE.sub(r"\1***", str(msg))
        logger.info("%s - %s", self.address_string(), msg)
    def _send_json(self, status_code: int, data: dict):
        response = json.dumps(data, indent=2).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def _send_html(self, status_code: int, html_str: str):
        response = html_str.encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def _clean_path(self) -> str:
        return self.path.split("?", 1)[0]

    def _query_params(self) -> Dict[str, list]:
        if "?" not in self.path:
            return {}
        return urllib.parse.parse_qs(self.path.split("?", 1)[1])

    def _guard(self, is_webhook: bool = False, body_payload: Optional[Dict[str, Any]] = None) -> bool:
        """Enforces fail-closed constant-time shared secret verification."""
        secret = str(getattr(config, "WEBHOOK_SECRET", "") or os.environ.get("IRON_BOT_SECRET", "")).strip()
        if not secret:
            self._send_json(503, {"error": "Service misconfigured: IRON_BOT_SECRET is required"})
            return False

        provided = (
            self.headers.get("X-Iron-Secret")
            or self.headers.get("X-Webhook-Secret")
            or ""
        ).strip()

        if not provided:
            auth_hdr = (self.headers.get("Authorization") or "").strip()
            if auth_hdr.lower().startswith("bearer "):
                provided = auth_hdr[7:].strip()

        if not provided and isinstance(body_payload, dict):
            provided = str(body_payload.get("secret") or body_payload.get("webhook_secret") or "").strip()

        if not provided:
            qs = self._query_params()
            if "secret" in qs and qs["secret"]:
                provided = str(qs["secret"][0]).strip()
            elif "key" in qs and qs["key"]:
                provided = str(qs["key"][0]).strip()

        if not provided or not hmac.compare_digest(provided, secret):
            self._send_json(401, {"error": "Unauthorized: invalid or missing X-Iron-Secret"})
            return False
        return True

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()

    def do_GET(self):
        path = self._clean_path()
        if path == "/" or path == "/status":
            self.handle_status()
        elif path == "/health":
            health = get_health()
            self._send_json(200 if health.get("db_ok") else 503, health)
        elif path == "/api/live_state":
            if not self._guard():
                return
            import dashboard
            state = dashboard.get_live_dashboard_state()
            self._send_json(200, state)
        elif path == "/api/refresh_macro":
            if not self._guard():
                return
            data = macro_radar.get_macro_sentiment(force=True)
            self._send_json(200, data)
        elif path == "/api/candles":
            params = self._query_params()
            symbol = params.get("symbol", ["^NSEI"])[0]
            range_param = params.get("range", ["2d"])[0]
            interval = params.get("interval", ["5m"])[0]
            candles = macro_radar.fetch_candles(symbol, interval, range_param)
            self._send_json(200, {"symbol": symbol, "candles": candles})
        elif path == "/trades":
            if not self._guard():
                return
            trades = database.get_all_trades(50)
            self._send_json(200, {"trades": trades})
        elif path in ("/test_telegram", "/api/test_telegram"):
            if not self._guard():
                return
            ok = telegram_notifier.send_telegram_alert("🚀 *IRON BOT:* Live Telegram Connection Verified on AWS Cloud (Sydney)!")
            self._send_json(200, {"telegram_sent": ok})
        elif path == "/macro":
            if not self._guard():
                return
            data = macro_radar.get_macro_sentiment()
            macro_radar.send_morning_briefing()
            self._send_json(200, data)
        elif path == "/option_chain":
            if not self._guard():
                return
            data = option_chain_shield.get_oi_snapshot()
            self._send_json(200, data)
        elif path == "/dhan":
            if not self._guard():
                return
            data = dhan_connector.get_connection_status()
            self._send_json(200, data)
        elif path == "/fyers":
            if not self._guard():
                return
            data = fyers_connector.get_connection_status()
            data["market_recorder"] = market_recorder.get_recording_stats()
            self._send_json(200, data)
        elif path == "/handshake":
            if not self._guard():
                return
            dhan_res = dhan_connector.run_8am_handshake(force=True)
            angel_res = angel_connector.run_8am_handshake(force=True)
            fyers_res = fyers_connector.run_8am_handshake(force=True)
            combined = dict(dhan_res) if isinstance(dhan_res, dict) else {}
            combined["dhan"] = dhan_res
            combined["angel"] = angel_res
            combined["fyers"] = fyers_res
            self._send_json(200, combined)
        elif path == "/update_token":
            if not self._guard():
                return
            self.handle_update_token_page()
        else:
            self._send_json(404, {"error": "Endpoint not found"})

    def do_POST(self):
        raw_len = self.headers.get("Content-Length", "0")
        try:
            content_length = int(raw_len)
        except (ValueError, TypeError):
            self._send_json(400, {"error": "Invalid Content-Length header"})
            return

        if content_length < 0:
            self._send_json(400, {"error": "Negative Content-Length"})
            return
        if content_length > MAX_BODY_BYTES:
            self._send_json(413, {"error": f"Payload too large (max {MAX_BODY_BYTES} bytes)"})
            return

        post_data = self.rfile.read(content_length) if content_length > 0 else b""
        raw_str = post_data.decode("utf-8", errors="ignore")

        try:
            payload = json.loads(raw_str) if post_data else {}
            if not isinstance(payload, dict):
                payload = {"value": payload}
        except Exception:
            if post_data and "=" in raw_str and not raw_str.lstrip().startswith("{"):
                parsed_form = urllib.parse.parse_qs(raw_str)
                payload = {k: (v[0] if len(v) == 1 else v) for k, v in parsed_form.items()}
                payload["raw_text"] = raw_str
            else:
                payload = {"raw_text": raw_str}

        path = self._clean_path()
        if path == "/webhook":
            if not self._guard(is_webhook=True, body_payload=payload):
                return
            self.handle_webhook(payload, internal=False)
        elif path == "/simulate":
            if not self._guard(body_payload=payload):
                return
            self.handle_simulate(payload)
        elif path == "/tick":
            if not self._guard(body_payload=payload):
                return
            self.handle_tick(payload)
        elif path == "/reset":
            if not self._guard(body_payload=payload):
                return
            self.handle_reset()
        elif path == "/reset_wallet":
            if not self._guard(body_payload=payload):
                return
            self.handle_reset_wallet()
        elif path == "/reset_straddle_wallet":
            if not self._guard(body_payload=payload):
                return
            self.handle_reset_straddle_wallet()
        elif path in ("/test_telegram", "/api/test_telegram"):
            if not self._guard(body_payload=payload):
                return
            ok = telegram_notifier.send_telegram_alert("🚀 *IRON BOT:* Live Telegram Connection Verified on AWS Cloud (Sydney)!")
            self._send_json(200, {"telegram_sent": ok})
        elif path in ("/api/refresh_macro", "/api/macro_refresh"):
            if not self._guard(body_payload=payload):
                return
            macro_radar.get_macro_sentiment(force=True)
            self._send_json(200, {"status": "SUCCESS", "message": "Macro radar cache refreshed"})
        elif path == "/update_token":
            if not self._guard(body_payload=payload):
                return
            self.handle_update_token_post(post_data)
        else:
            self._send_json(404, {"error": "Endpoint not found"})

    def handle_webhook(self, payload: dict, internal: bool = False):
        redacted = _redact_payload(payload)
        logger.info(f"Incoming Webhook Alert: {redacted}")

        action_sig = str(payload.get("signal") or payload.get("action") or "").strip().upper()
        fallback_sig = str(payload.get("message") or payload.get("raw_text") or "").strip().upper()
        raw_sig = action_sig or fallback_sig

        # Check EXIT ONLY via word-boundary command regex on signal/action field (prevents "above close 25040" false exits)
        is_exit_cmd = bool(_EXIT_RE.search(raw_sig))
        if is_exit_cmd:
            with paper_engine.engine.lock:
                active = database.get_active_trade()
                if not active:
                    self._send_json(200, {"status": "NO_ACTIVE_TRADE", "message": "No active position to exit"})
                    return
                # Never reuse alert entry_price as exit_price; only validate explicit exit_price against live bid ±3 pts
                raw_exit = payload.get("exit_price")
                exit_px: Optional[float] = None
                if raw_exit is not None:
                    try:
                        val = float(raw_exit)
                        if math.isfinite(val) and 0.0 < val <= 5000.0:
                            exit_px = val
                    except (ValueError, TypeError):
                        exit_px = None
                raw_spot_hint = payload.get("spot") or payload.get("close") or payload.get("price")
                spot_hint: Optional[float] = None
                if raw_spot_hint is not None:
                    try:
                        sh = float(raw_spot_hint)
                        if math.isfinite(sh) and sh > 0.0:
                            spot_hint = sh
                    except (ValueError, TypeError):
                        spot_hint = None

                if exit_px is not None:
                    try:
                        sym = str(active.get("symbol") or "")
                        is_call = not risk_manager._is_put_signal(sym)
                        st_match = re.search(r"NIFTY(\d+)", sym)
                        ref_spot = spot_hint or float(active.get("spot_price") or 25050.0)
                        held_st = int(st_match.group(1)) if st_match else round(ref_spot / 50.0) * 50
                        q = option_chain_shield.get_option_quote_by_strike(held_st, is_call, spot_price=ref_spot)
                        q_bid = float(q.get("bid") or q.get("ltp") or 0.0)
                        q_ok = q_bid > 0.0 and (os.environ.get("IRON_BOT_TEST_MODE") == "1" or not (q.get("is_simulated") or q.get("is_stale")))
                        band = float(getattr(config, "MAX_MANUAL_EXIT_BAND_POINTS", 3.0))
                        if q_ok and abs(exit_px - q_bid) > band:
                            logger.warning(f"Manual exit_price ₹{exit_px} outside ±{band}pt live bid band (₹{q_bid}); resolving market quote.")
                            exit_px = None
                    except Exception:
                        pass

                res = paper_engine.engine.force_exit(
                    exit_px,
                    "MANUAL_EXIT_COMMAND",
                    current_spot=spot_hint,
                    apply_friction=(exit_px is not None),
                )
                self._send_json(200, {"status": "EXIT_EXECUTED", "details": res})
                return

        # Accurate Direction Parsing via word-boundary regex (reject unknown/garbage signals)
        if risk_manager._is_put_signal(raw_sig):
            signal_type = "BUY_PE"
        elif risk_manager._is_call_signal(raw_sig):
            signal_type = "BUY_CE"
        else:
            logger.warning(f"Rejected unrecognized webhook signal: {raw_sig!r}")
            self._send_json(400, {"status": "REJECTED", "reason": f"Unrecognized signal action: {raw_sig or 'EMPTY'}"})
            return

        # Validate explicit numeric fields cleanly (reject garbage strings/NaN/Inf instead of silent crash/fallback)
        raw_spot = None
        for k in ("spot", "close", "price"):
            if k in payload and payload[k] is not None:
                raw_spot = payload[k]
                break
        if raw_spot is None:
            spot_price = 25050.0
        else:
            try:
                spot_price = float(raw_spot)
                if not math.isfinite(spot_price):
                    raise ValueError("non-finite spot")
            except (ValueError, TypeError):
                self._send_json(400, {"status": "REJECTED", "reason": "Invalid or non-finite spot price"})
                return

        raw_entry = payload.get("entry_price")
        if raw_entry is None:
            entry_price = None
        else:
            try:
                entry_price = float(raw_entry)
                if not math.isfinite(entry_price):
                    raise ValueError("non-finite entry_price")
            except (ValueError, TypeError):
                self._send_json(400, {"status": "REJECTED", "reason": "Invalid or non-finite entry_price"})
                return

        raw_cr = payload.get("candle_range")
        if raw_cr is None or raw_cr == "":
            # Derive candle_range from high/low if provided; avoid fabricating fake 15.0 when omitted
            c_h = payload.get("candle_high")
            c_l = payload.get("candle_low")
            if c_h is not None and c_l is not None:
                try:
                    candle_range_val = abs(float(c_h) - float(c_l))
                    if not math.isfinite(candle_range_val):
                        candle_range_val = None
                except (ValueError, TypeError):
                    candle_range_val = None
            else:
                candle_range_val = None
        else:
            try:
                candle_range_val = float(raw_cr)
                if not math.isfinite(candle_range_val):
                    raise ValueError("non-finite candle_range")
            except (ValueError, TypeError):
                self._send_json(400, {"status": "REJECTED", "reason": "Invalid or non-finite candle_range"})
                return

        signal_data: Dict[str, Any] = {
            "signal": signal_type,
            "spot": spot_price,
            "entry_price": entry_price,
            "day_open": payload.get("day_open"),
            "candle_high": payload.get("candle_high"),
            "candle_low": payload.get("candle_low"),
            "candle_close": payload.get("candle_close"),
            "candle_range": candle_range_val,
            "atr": payload.get("atr"),
            "pullback_reentry": bool(payload.get("pullback_reentry", False)),
            "is_test": bool(payload.get("is_test", False)) if internal else False,
        }

        # Log arrival with secrets redacted without triggering self-debounce
        database.log_event(f"SIGNAL_RAW_{signal_type}", json.dumps(redacted))

        # 1. Fast pre-check outside lock so same-direction duplicates reject immediately without HTTP I/O
        active_pre = database.get_active_trade()
        is_opposite_pre = False
        if active_pre:
            if str(active_pre.get("strategy") or "").upper() == "15M_BBKC_ADX16":
                reason = f"Already holding D1 trade #{active_pre['id']} on {active_pre['symbol']}. Reversal disabled during D1 BB_MID/Ratchet lifecycle (use EXIT to square off)."
                logger.warning(f"Trade Blocked by Armor: {reason}")
                telegram_notifier.notify_rejection(reason, signal_data)
                self._send_json(400, {"status": "REJECTED", "reason": reason})
                return
            active_is_ce = not risk_manager._is_put_signal(active_pre["symbol"])
            incoming_is_pe = risk_manager._is_put_signal(signal_type)
            is_opposite_pre = (active_is_ce and incoming_is_pe) or (not active_is_ce and not incoming_is_pe)
            if not is_opposite_pre:
                reason = f"Already in active trade #{active_pre['id']} on {active_pre['symbol']}. No concurrent entries!"
                logger.warning(f"Trade Blocked by Armor: {reason}")
                telegram_notifier.notify_rejection(reason, signal_data)
                self._send_json(400, {"status": "REJECTED", "reason": reason})
                return

        # 2. Run ALL Iron Armor checks & HTTP fetches strictly OUTSIDE paper_engine.engine.lock!
        resolved_cache: Dict[str, Any] = {}
        try:
            is_approved, reason = risk_manager.validate_signal_armor(
                signal_data,
                allow_active_reversal=is_opposite_pre,
                out_resolved=resolved_cache,
            )
        except TypeError:
            is_approved, reason = risk_manager.validate_signal_armor(signal_data)
        if not is_approved:
            logger.warning(f"Trade Blocked by Armor (active trade untouched): {reason}")
            telegram_notifier.notify_rejection(reason, signal_data)
            self._send_json(400, {"status": "REJECTED", "reason": reason})
            return

        try:
            try:
                trade_params = risk_manager.calculate_trade_parameters(
                    signal_data,
                    resolved_premium=(resolved_cache or None),
                )
            except TypeError:
                trade_params = risk_manager.calculate_trade_parameters(signal_data)
        except risk_manager.PremiumUnavailableError as e:
            reason = f"NO_LIVE_PREMIUM: {e}"
            logger.warning(f"Trade Blocked (Feed Unavailable): {reason}")
            telegram_notifier.notify_rejection(reason, signal_data)
            self._send_json(400, {"status": "REJECTED", "reason": reason})
            return

        oi_advisory = ""
        if getattr(config, "ENABLE_OI_SHIELD", True):
            try:
                is_call = not risk_manager._is_put_signal(trade_params["signal_type"])
                strike = risk_manager.get_atm_strike(trade_params["spot_price"], is_call)
                oi_eval = option_chain_shield.evaluate_signal_confluence(
                    trade_params["signal_type"],
                    trade_params["spot_price"],
                    strike
                )
                oi_advisory = oi_eval.get("advisory", "")

                if getattr(config, "ENFORCE_OI_HARD_FILTER", False) and not oi_eval.get("has_confluence", True):
                    reason = f"Option Chain Wall Block: {oi_advisory}"
                    logger.warning(reason)
                    telegram_notifier.notify_rejection(reason, signal_data)
                    self._send_json(400, {"status": "REJECTED", "reason": reason})
                    return
            except Exception as e:
                logger.warning(f"Option shield advisory bypassed safely: {e}")
                oi_advisory = ""

        # Pre-resolve opposite exit price outside engine.lock before atomic reversal
        rev_exit_price: Optional[float] = None
        if active_pre and is_opposite_pre:
            try:
                rev_exit_price = paper_engine.engine._resolve_option_exit_price(active_pre, fallback_spot=spot_price)
            except Exception:
                rev_exit_price = None

        # 3. Acquire paper_engine.engine.lock EXCLUSIVELY for atomic state mutation (zero network I/O!)
        with paper_engine.engine.lock:
            active = database.get_active_trade()
            if active:
                if str(active.get("strategy") or "").upper() == "15M_BBKC_ADX16":
                    self._send_json(409, {"status": "REJECTED", "reason": "Concurrent active D1 trade blocked"})
                    return
                active_is_ce = not risk_manager._is_put_signal(active["symbol"])
                incoming_is_pe = risk_manager._is_put_signal(signal_type)
                is_opposite = (active_is_ce and incoming_is_pe) or (not active_is_ce and not incoming_is_pe)
                if is_opposite:
                    if rev_exit_price is None:
                        self._send_json(409, {"status": "REJECTED", "reason": "Concurrent active trade appeared without resolved exit quote"})
                        return
                    logger.info(
                        f"Opposite signal {signal_type} validated while holding #{active['id']} {active['symbol']}. Closing old position for reversal!"
                    )
                    paper_engine.engine.force_exit(exit_price=rev_exit_price, reason="INDICATOR_OPPOSITE_SIGNAL", current_spot=spot_price)
                else:
                    self._send_json(409, {"status": "REJECTED", "reason": "Concurrent active trade blocked"})
                    return

            if hasattr(risk_manager, "check_atomic_entry_limits"):
                req_margin = round(float(trade_params["entry_price"]) * int(trade_params["quantity"]), 2)
                ok_atomic, why_atomic = risk_manager.check_atomic_entry_limits(signal_type, required_margin=req_margin)
                if not ok_atomic:
                    self._send_json(400, {"status": "REJECTED", "reason": why_atomic})
                    return

            database.log_event(f"SIGNAL_ACCEPTED_{signal_type}", json.dumps(redacted))
            trade_id = paper_engine.engine.process_entry(trade_params, oi_advisory=oi_advisory)
            if trade_id <= 0:
                self._send_json(409, {"status": "REJECTED", "reason": "Concurrent active trade blocked"})
                return

        self._send_json(200, {
            "status": "APPROVED_AND_EXECUTED",
            "trade_id": trade_id,
            "trade_params": trade_params,
            "paper_mode": config.PAPER_TRADING_MODE
        })

    def handle_tick(self, payload: dict):
        """Simulate real-time tick to test target or SL movement."""
        try:
            price = float(payload.get("price", 58.0))
        except (ValueError, TypeError):
            self._send_json(400, {"error": "Invalid tick price"})
            return
        if not math.isfinite(price) or price <= 0.0:
            self._send_json(400, {"error": "Tick price must be finite and > 0"})
            return
        res = paper_engine.engine.update_tick(price)
        self._send_json(200, {"tick_result": res})

    def handle_simulate(self, payload: dict):
        """Simulate an end-to-end signal trigger for testing."""
        signal = payload.get("signal", "BUY_CE")
        try:
            spot = float(payload.get("spot", 23820.0))
            entry_price = float(payload.get("entry_price", 58.0))
            candle_low = float(payload.get("candle_low", 52.0))
        except (ValueError, TypeError):
            self._send_json(400, {"error": "Invalid numeric simulation parameters"})
            return
        if not all(math.isfinite(v) for v in (spot, entry_price, candle_low)):
            self._send_json(400, {"error": "Simulation parameters must be finite numbers"})
            return

        sim_payload = {
            "signal": signal,
            "spot": spot,
            "entry_price": entry_price,
            "candle_low": candle_low,
            "is_test": True
        }
        self.handle_webhook(sim_payload, internal=True)

    def handle_reset(self):
        """Resets today's tracker for fresh testing."""
        today_str = config.get_today_ist()
        with paper_engine.engine.lock:
            with database.db_session() as conn:
                cursor = conn.cursor()
                cursor.execute("DELETE FROM daily_tracker WHERE trade_date = ?", (today_str,))
                cursor.execute("UPDATE trades SET status = 'CLOSED' WHERE status = 'ACTIVE'")
            paper_engine.engine.sync_state()
        self._send_json(200, {"status": "RESET_SUCCESSFUL", "message": "Daily limits & active trades cleared for testing"})

    def handle_reset_wallet(self):
        """Initializes or resets the wallet equity campaign starting today under engine.lock."""
        today_str = config.get_today_ist()
        with paper_engine.engine.lock:
            with database.db_session() as conn:
                cursor = conn.cursor()
                cursor.execute("DELETE FROM trades WHERE trade_date = ?", (today_str,))
                cursor.execute("DELETE FROM daily_tracker WHERE trade_date = ?", (today_str,))
            database.init_campaign_wallet(initial_capital=config.INITIAL_WALLET_CAPITAL, start_date=today_str)
            paper_engine.engine.sync_state()
        logger.info(f"30-Day Campaign initialized with ₹{config.INITIAL_WALLET_CAPITAL:,.2f} INR wallet cap on {today_str}")
        self._send_json(200, {
            "status": "WALLET_RESET_SUCCESSFUL",
            "message": f"30-Day Campaign initialized with strict ₹{config.INITIAL_WALLET_CAPITAL:,.2f} INR wallet cap starting {today_str}!"
        })

    def handle_reset_straddle_wallet(self):
        """Resets Option B (0-DTE Short Straddle) separate ₹2L virtual ledger cleanly."""
        import straddle_engine
        with straddle_engine.straddle_engine.lock:
            cap = float(getattr(config, "STRADDLE_INITIAL_CAPITAL", 200000.0))
            database.reset_straddle_wallet(initial_capital=cap)
            straddle_engine.straddle_engine.last_marks = {}
        self._send_json(200, {
            "status": "STRADDLE_WALLET_RESET_SUCCESSFUL",
            "message": f"Option B 0-DTE Straddle wallet reset to ₹{cap:,.2f} INR!"
        })

    def handle_status(self):
        try:
            import dashboard
            html = dashboard.render_dashboard_html()
            self._send_html(200, html)
        except Exception as e:
            logger.error(f"Dashboard render exception: {e}")
            self._send_json(500, {"error": "Dashboard render failed", "detail": str(e)})

    def handle_update_token_page(self, notice: str = ""):
        status = dhan_connector.get_connection_status()
        fyers_status = fyers_connector.get_connection_status()
        safe_notice = html_lib.escape(str(notice)) if notice else ""
        notice_html = f"<div style='background: #27ae60; color: white; padding: 12px; border-radius: 8px; margin-bottom: 20px; font-weight: bold;'>{safe_notice}</div>" if safe_notice else ""
        safe_client_id = html_lib.escape(str(status.get("client_id", "")))
        safe_validity = html_lib.escape(str(status.get("token_validity", "")))
        safe_fyers_id = html_lib.escape(str(fyers_status.get("fy_id") or fyers_status.get("app_id") or "NOT_SET"))
        safe_fyers_state = html_lib.escape(str(fyers_status.get("status_text", "")))
        fyers_auth_url = html_lib.escape(fyers_connector.get_auth_url() or "#")
        
        html = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <title>DhanHQ Token Renewal — Iron Bot</title>
            <meta name="viewport" content="width=device-width, initial-scale=1">
            <style>
                body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #0f172a; color: #f8fafc; padding: 20px; margin: 0; }}
                .container {{ max-width: 600px; margin: auto; background: #1e293b; padding: 25px; border-radius: 12px; border: 1px solid #334155; }}
                h2 {{ margin-top: 0; color: #38bdf8; }}
                .status-box {{ background: #0f172a; padding: 15px; border-radius: 8px; margin-bottom: 20px; font-size: 14px; border-left: 4px solid #38bdf8; line-height: 1.8; }}
                textarea {{ width: 100%; box-sizing: border-box; height: 110px; background: #0f172a; color: #f8fafc; border: 1px solid #475569; border-radius: 6px; padding: 10px; font-family: monospace; font-size: 12px; }}
                button {{ width: 100%; padding: 14px; background: #2563eb; color: white; border: none; border-radius: 6px; font-size: 16px; font-weight: bold; cursor: pointer; margin-top: 15px; }}
                button:hover {{ background: #1d4ed8; }}
                .instructions {{ font-size: 13px; color: #94a3b8; margin-top: 20px; line-height: 1.6; }}
                a {{ color: #38bdf8; text-decoration: none; }}
            </style>
        </head>
        <body>
            <div class="container">
                <h2>⚡ DhanHQ 24h Token Renewal</h2>
                {notice_html}
                <div class="status-box">
                    <div><b>Client ID:</b> {safe_client_id}</div>
                    <div><b>Token Validity:</b> {safe_validity}</div>
                    <div><b>Status:</b> {'🟢 CONNECTED' if status.get('connected') else '🔴 EXPIRED'}</div>
                    <div><b>Canary Execution:</b> 🛡️ 100% Virtual Mode Locked</div>
                </div>

                <form action="/update_token" method="POST">
                    <label style="font-size: 14px; font-weight: bold; display: block; margin-bottom: 8px;">Admin Secret (X-Iron-Secret):</label>
                    <input type="password" name="secret" placeholder="Enter IRON_BOT_SECRET" style="width:100%;box-sizing:border-box;background:#0f172a;color:#f8fafc;border:1px solid #475569;border-radius:6px;padding:10px;margin-bottom:12px;" />
                    <label style="font-size: 14px; font-weight: bold; display: block; margin-bottom: 8px;">Paste New Access Token:</label>
                    <textarea name="token" placeholder="eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzUxMiJ9..." required></textarea>
                    <button type="submit">Update Token & Verify Handshake</button>
                </form>

                <div class="instructions">
                    <b>Quick Steps (15 Seconds):</b><br>
                    1. Open <a href="https://web.dhan.co" target="_blank">web.dhan.co</a> on your phone/laptop.<br>
                    2. Go to <b>My Profile</b> ➔ <b>Access DhanHQ APIs</b>.<br>
                    3. Click <b>Generate new Access Token</b> and copy it.<br>
                    4. Paste above and click <b>Update Token</b>.<br>
                    <i>Instant live update in memory & DB — zero Render restart needed!</i>
                </div>

                <hr style="border-color: #334155; margin: 25px 0;">
                <h2>📊 Fyers Data Feed Token (6:30 AM Daily)</h2>
                <div class="status-box">
                    <div><b>Fyers ID / App:</b> {safe_fyers_id}</div>
                    <div><b>Status:</b> {safe_fyers_state}</div>
                    <div><b>Mode:</b> 🛡️ Read-Only Market Data (Zero Live Orders)</div>
                </div>
                <form action="/update_token" method="POST">
                    <input type="hidden" name="broker" value="fyers" />
                    <label style="font-size: 14px; font-weight: bold; display: block; margin-bottom: 8px;">Admin Secret (X-Iron-Secret):</label>
                    <input type="password" name="secret" placeholder="Enter IRON_BOT_SECRET" style="width:100%;box-sizing:border-box;background:#0f172a;color:#f8fafc;border:1px solid #475569;border-radius:6px;padding:10px;margin-bottom:12px;" />
                    <label style="font-size: 14px; font-weight: bold; display: block; margin-bottom: 8px;">Paste Fyers Redirect URL or Auth Code:</label>
                    <textarea name="token" placeholder="https://trade.fyers.in/api-login/redirect-uri/index.html?...&auth_code=..." required></textarea>
                    <button type="submit">Update Fyers Data Token</button>
                </form>
                <div class="instructions">
                    <b>Fyers 1-Click Login:</b> <a href="{fyers_auth_url}" target="_blank">Open Fyers Login Page →</a> (login karke poora redirect URL upar paste karo).
                </div>
                <div style="margin-top: 15px; text-align: center;">
                    <a href="/status">← Back to Dashboard</a>
                </div>
            </div>
        </body>
        </html>
        """
        self._send_html(200, html)

    def handle_update_token_post(self, post_data: bytes):
        import urllib.parse
        raw_str = post_data.decode("utf-8", errors="ignore")
        
        new_token = ""
        broker = ""
        try:
            parsed_json = json.loads(raw_str)
            new_token = str(parsed_json.get("token", ""))
            broker = str(parsed_json.get("broker", "")).strip().lower()
        except Exception:
            parsed_form = urllib.parse.parse_qs(raw_str)
            tokens = parsed_form.get("token", [])
            if tokens:
                new_token = tokens[0]
            brokers = parsed_form.get("broker", [])
            if brokers:
                broker = str(brokers[0]).strip().lower()

        if broker == "fyers" or "auth_code=" in new_token:
            res = fyers_connector.update_access_token(new_token)
            if res.get("success"):
                notice = f"✅ Fyers Token Updated ({res.get('fy_id')})! Valid until: {res.get('validity')}"
                self.handle_update_token_page(notice=notice)
            else:
                self._send_json(400, res)
            return

        res = dhan_connector.update_access_token(new_token)
        if res.get("success"):
            notice = f"✅ Token Successfully Updated! Valid until: {res.get('validity')}"
            self.handle_update_token_page(notice=notice)
        else:
            self._send_json(400, res)

def _run_8am_tasks_if_due(now_ist: datetime, last_8am_date: Optional[str]) -> Optional[str]:
    """Executes pre-market 8:00 AM IST checks on trading weekdays only (Mon-Fri)."""
    today_str = now_ist.strftime("%Y-%m-%d")
    if now_ist.hour != 8 or now_ist.weekday() >= 5 or last_8am_date == today_str:
        return last_8am_date

    logger.info("[DAEMON] Triggering weekday 8:00 AM IST Pre-Market Handshake & Macro Briefing...")
    try:
        fyers_connector.run_8am_handshake()
    except Exception as e:
        logger.error(f"Fyers handshake error: {e}")
    try:
        angel_connector.run_8am_handshake()
    except Exception as e:
        logger.error(f"Angel handshake error: {e}")
    try:
        macro_radar.send_morning_briefing()
    except Exception as e:
        logger.error(f"Macro radar briefing error: {e}")
    try:
        database.prune_old_audit_logs(keep_days=30)
        market_recorder.prune_old_market_data()
    except Exception as e:
        logger.warning(f"Pre-market DB retention cleanup warning: {e}")
    return today_str


def start_position_monitor_thread():
    """
    Background daemon:
    1. Monitors active trade every 3s (Gap #1 Protection) via monitor_tick().
    2. Runs Daily Weekday 8:00 AM IST Automated Pre-Market Handshake + EOD DB retention pruning.
    """
    def monitor_loop():
        import time as time_lib
        logger.info("⚡ Background Daemon activated (Position Monitor + Weekday 8:00 AM Handshake).")
        last_8am_date: Optional[str] = None
        last_eod_prune_date: Optional[str] = None
        while True:
            try:
                now_ist = config.get_now_ist()
                last_8am_date = _run_8am_tasks_if_due(now_ist, last_8am_date)
                today_str = now_ist.strftime("%Y-%m-%d")
                if now_ist.weekday() < 5 and (now_ist.hour, now_ist.minute) >= (15, 35) and last_eod_prune_date != today_str:
                    try:
                        database.prune_old_audit_logs(keep_days=30)
                        market_recorder.prune_old_market_data()
                    except Exception as prune_err:
                        logger.warning(f"EOD DB retention pruning warning: {prune_err}")
                    last_eod_prune_date = today_str

                monitor_tick(now_ist=now_ist)
                try:
                    import straddle_engine
                    import native_scanner
                    ls_val = float(getattr(native_scanner.scanner, "last_spot", 0.0) or 0.0)
                    ls_ts = float(getattr(native_scanner.scanner, "last_spot_ts", 0.0) or 0.0)
                    sc_spot = ls_val if (ls_val > 0.0 and (time.time() - ls_ts) < 90.0) else None
                    straddle_engine.straddle_engine.monitor_straddle_tick(now_ist=now_ist, scanner_spot=sc_spot)
                except Exception as strad_err:
                    logger.warning(f"Option B Straddle monitor tick exception (recovered safely): {strad_err}")
            except Exception as e:
                logger.warning(f"Background Daemon loop exception (recovered safely): {e}")
            finally:
                time_lib.sleep(getattr(config, "MONITOR_POLL_INTERVAL_SECONDS", 3))

    t = threading.Thread(target=monitor_loop, daemon=True)
    t.start()

def start_server():
    start_position_monitor_thread()
    
    # Start Continuous Global Macro Radar Worker (30s background polling)
    try:
        import macro_radar
        macro_radar.start_macro_background_worker(interval_seconds=30)
        logger.info("⚡ Continuous Global Macro Radar worker started successfully (30s refresh)!")
    except Exception as e:
        logger.warning(f"Macro worker startup exception: {e}")

    # Start Autonomous Native Market Scanner (Zero-Dependency In-House Engine)
    try:
        import native_scanner
        native_scanner.scanner.start_scanner_thread()
        logger.info("⚡ Native UT Bot Autonomous Scanner started successfully!")
    except Exception as e:
        logger.warning(f"Native scanner startup exception: {e}")

    server = ThreadingHTTPServer((config.HOST, config.PORT), WebhookHandler)
    logger.info(f"Iron Bot Webhook Gateway running at http://localhost:{config.PORT}")
    logger.info(f"Dashboard available at http://localhost:{config.PORT}/status")
    logger.info(f"Paper Trading Mode: {config.PAPER_TRADING_MODE} (100% Safe)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Iron Bot Server shutting down cleanly.")
        server.server_close()

if __name__ == "__main__":
    start_server()
