"""
Fyers API v3 Market Data & Account Connector for Iron Bot
100% Python Standard Library (zero external dependencies).
Read-only market data & token management — NEVER places live exchange orders.
"""

import hashlib
import json
import logging
import math
import os
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, time as dt_time, timedelta
from typing import Any, Dict, List, Optional, Tuple

import config
import database

logger = logging.getLogger("IronBot.Fyers")

FYERS_API_BASE = "https://api-t1.fyers.in/api/v3"
FYERS_DATA_BASE = "https://api-t1.fyers.in/data"
DEFAULT_REDIRECT_URI = "https://trade.fyers.in/api-login/redirect-uri/index.html"

_CHAIN_STATE_LOCK = threading.Lock()
_CHAIN_STALL_TRACKER: Dict[str, Any] = {"fingerprint": None, "last_change_ts": 0.0, "same_count": 0}
_FAILED_TOKEN_LOCK = threading.Lock()
_FAILED_TOKEN_RETRY_AT: Dict[str, float] = {}
TOKEN_AUTH_COOLDOWN_SECONDS = 300.0


def _token_fingerprint(token: Optional[str]) -> str:
    raw = (token or "").strip()
    if not raw:
        return ""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _is_token_in_cooldown(token: Optional[str], now_mono: Optional[float] = None) -> bool:
    if os.environ.get("IRON_BOT_TEST_MODE") == "1":
        return False
    fp = _token_fingerprint(token)
    if not fp:
        return False
    cur = time.monotonic() if now_mono is None else float(now_mono)
    with _FAILED_TOKEN_LOCK:
        until = _FAILED_TOKEN_RETRY_AT.get(fp, 0.0)
        if until > cur:
            return True
        if fp in _FAILED_TOKEN_RETRY_AT:
            _FAILED_TOKEN_RETRY_AT.pop(fp, None)
    return False


def _mark_token_failed(token: Optional[str], cooldown_sec: float = TOKEN_AUTH_COOLDOWN_SECONDS, now_mono: Optional[float] = None) -> None:
    fp = _token_fingerprint(token)
    if not fp:
        return
    cur = time.monotonic() if now_mono is None else float(now_mono)
    with _FAILED_TOKEN_LOCK:
        _FAILED_TOKEN_RETRY_AT[fp] = cur + max(1.0, float(cooldown_sec))


def _clear_token_failure(token: Optional[str] = None) -> None:
    with _FAILED_TOKEN_LOCK:
        if token is None:
            _FAILED_TOKEN_RETRY_AT.clear()
        else:
            fp = _token_fingerprint(token)
            if fp:
                _FAILED_TOKEN_RETRY_AT.pop(fp, None)


def reset_chain_stall_tracker() -> None:
    """Resets sequential option-chain stall detection and auth cooldown state (used by unit tests and fresh reconnects)."""
    with _CHAIN_STATE_LOCK:
        _CHAIN_STALL_TRACKER["fingerprint"] = None
        _CHAIN_STALL_TRACKER["last_change_ts"] = 0.0
        _CHAIN_STALL_TRACKER["same_count"] = 0
    _clear_token_failure(None)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def _bs_price_and_vega(
    spot: float,
    strike: float,
    t_years: float,
    sigma: float,
    is_call: bool,
    r: float = 0.065,
) -> Tuple[float, float, float]:
    """Returns (theoretical_price, delta, vega) using Black-Scholes European option equations."""
    sqrt_t = math.sqrt(max(1e-6, t_years))
    d1 = (math.log(spot / strike) + (r + 0.5 * sigma * sigma) * t_years) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    disc = math.exp(-r * t_years)
    n_d1 = _norm_cdf(d1)
    if is_call:
        price = spot * n_d1 - strike * disc * _norm_cdf(d2)
        delta = n_d1
    else:
        price = strike * disc * _norm_cdf(-d2) - spot * _norm_cdf(-d1)
        delta = n_d1 - 1.0
    vega = spot * _norm_pdf(d1) * sqrt_t
    return price, delta, vega


def _parse_expiry_dte_years(expiry_str: str) -> float:
    """Computes positive year-fraction DTE to NSE 15:30 IST expiry close (fallback 3 days)."""
    now_ist = config.get_now_ist()
    min_t = 1.0 / (365.0 * 24.0)
    if not expiry_str or str(expiry_str).strip().lower() == "weekly":
        return 3.0 / 365.0
    clean = str(expiry_str).strip()
    for fmt in ("%d-%m-%Y", "%d-%b-%Y", "%Y-%m-%d"):
        try:
            exp_date = datetime.strptime(clean, fmt).date()
            exp_dt = datetime(exp_date.year, exp_date.month, exp_date.day, 15, 30, 0, tzinfo=config.IST_TIMEZONE)
            seconds = (exp_dt - now_ist).total_seconds()
            return max(min_t, seconds / (365.0 * 86400.0))
        except ValueError:
            continue
    return 3.0 / 365.0


def compute_bs_delta_and_iv(
    spot: float,
    strike: float,
    dte_years: float,
    option_price: float,
    is_call: bool,
    default_iv_pct: float = 15.0,
    r: float = 0.065,
) -> Tuple[float, float]:
    """
    Solves Black-Scholes Implied Volatility (%) and computes Delta purely in Python stdlib.
    Falls back cleanly to default_iv_pct when option price <= intrinsic value or near expiry.
    """
    fallback_sigma = max(0.05, min(1.50, float(default_iv_pct) / 100.0 if default_iv_pct > 0 else 0.15))
    if spot <= 0.0 or strike <= 0.0 or dte_years <= 0.0:
        return (0.50 if is_call else -0.50), round(fallback_sigma * 100.0, 2)

    intrinsic = max(0.0, spot - strike) if is_call else max(0.0, strike - spot)
    sigma = fallback_sigma
    if math.isfinite(option_price) and option_price > intrinsic + 0.05:
        lo, hi = 0.04, 1.50
        p_lo, _, _ = _bs_price_and_vega(spot, strike, dte_years, lo, is_call, r)
        p_hi, _, _ = _bs_price_and_vega(spot, strike, dte_years, hi, is_call, r)
        if p_lo <= option_price <= p_hi:
            s = fallback_sigma
            for _ in range(18):
                px, _, vega = _bs_price_and_vega(spot, strike, dte_years, s, is_call, r)
                diff = px - option_price
                if abs(diff) < 1e-3:
                    sigma = s
                    break
                if diff > 0:
                    hi = min(hi, s)
                else:
                    lo = max(lo, s)
                if vega > 1e-4:
                    cand = s - diff / vega
                    s = cand if (lo < cand < hi) else 0.5 * (lo + hi)
                else:
                    s = 0.5 * (lo + hi)
            else:
                sigma = 0.5 * (lo + hi)

    _, delta, _ = _bs_price_and_vega(spot, strike, dte_years, sigma, is_call, r)
    if is_call:
        delta = max(0.01, min(0.99, delta))
    else:
        delta = max(-0.99, min(-0.01, delta))
    return round(delta, 4), round(sigma * 100.0, 2)

_ssl_ctx = ssl.create_default_context()
if os.environ.get("IRON_BOT_INSECURE_SSL") == "1":
    _ssl_ctx.check_hostname = False
    _ssl_ctx.verify_mode = ssl.CERT_NONE


def _get_setting(key: str, default: str = "") -> str:
    """Reads non-empty value from os.environ FIRST (so .env reloads win), then system_config DB, then config."""
    env_val = os.environ.get(key)
    if env_val and env_val.strip():
        return env_val.strip()
    try:
        db_val = database.get_config(key)
        if db_val and str(db_val).strip():
            return str(db_val).strip()
    except Exception:
        pass
    cfg_val = getattr(config, key, default)
    return str(cfg_val).strip() if cfg_val else default


def get_app_id() -> str:
    return _get_setting("FYERS_APP_ID")


def get_secret_key() -> str:
    return _get_setting("FYERS_SECRET_KEY")


def get_redirect_uri() -> str:
    return _get_setting("FYERS_REDIRECT_URI", DEFAULT_REDIRECT_URI) or DEFAULT_REDIRECT_URI


def get_current_token() -> str:
    return _get_setting("FYERS_ACCESS_TOKEN")


def is_configured() -> bool:
    """True when both FYERS_APP_ID and FYERS_ACCESS_TOKEN are present."""
    return len(get_app_id()) >= 5 and len(get_current_token()) > 20


def get_auth_url(state: str = "ironbot") -> str:
    """Builds the official Fyers OAuth login URL matching configured App ID and Redirect URI."""
    app_id = get_app_id()
    if not app_id:
        return ""
    qs = urllib.parse.urlencode({
        "client_id": app_id,
        "redirect_uri": get_redirect_uri(),
        "response_type": "code",
        "state": state,
    })
    return f"{FYERS_API_BASE}/generate-authcode?{qs}"


def _auth_header(access_token: Optional[str] = None) -> Dict[str, str]:
    app_id = get_app_id()
    token = access_token.strip() if access_token is not None else get_current_token()
    return {
        "Authorization": f"{app_id}:{token}",
        "User-Agent": "IronBot/1.0",
        "Content-Type": "application/json",
    }


def _http_json(
    url: str,
    payload: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 6.0,
) -> Tuple[int, Optional[Dict[str, Any]], str]:
    """Executes an HTTPS JSON request using stdlib urllib with bounded timeout."""
    hdrs = dict(headers or {"User-Agent": "IronBot/1.0", "Content-Type": "application/json"})
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    method = "POST" if payload is not None else "GET"
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, context=_ssl_ctx, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return int(resp.status), json.loads(raw), ""
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = None
        return int(e.code), parsed, raw[:300]
    except Exception as e:
        return 0, None, str(e)[:200]


def extract_auth_code(raw_input: str) -> str:
    """Extracts auth_code from either a bare JWT string or full Fyers redirect URL."""
    cleaned = (raw_input or "").strip()
    if not cleaned:
        return ""
    if "auth_code=" in cleaned:
        parsed = urllib.parse.urlparse(cleaned)
        qs = urllib.parse.parse_qs(parsed.query)
        codes = qs.get("auth_code") or []
        if codes and codes[0].strip():
            return codes[0].strip()
    return cleaned


def _looks_like_auth_code(token_str: str) -> bool:
    """Inspects JWT payload safely (unverified decode) to distinguish auth_code from access_token."""
    import base64
    parts = token_str.split(".")
    if len(parts) != 3:
        return False
    try:
        padded = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        return claims.get("sub") == "auth_code"
    except Exception:
        return False


def get_profile(access_token: Optional[str] = None) -> Optional[Dict[str, Any]]:
    app_id = get_app_id()
    token = access_token.strip() if access_token is not None else get_current_token()
    if not app_id or not token:
        return None
    status, data, err = _http_json(
        f"{FYERS_API_BASE}/profile",
        headers=_auth_header(token),
        timeout=5.0,
    )
    if status == 200 and isinstance(data, dict) and data.get("s") == "ok":
        return data.get("data") or data
    logger.warning(f"[FYERS] Profile check failed (status={status}): {data or err}")
    return None


def get_fund_limits(access_token: Optional[str] = None) -> Optional[List[Dict[str, Any]]]:
    app_id = get_app_id()
    token = access_token.strip() if access_token is not None else get_current_token()
    if not app_id or not token:
        return None
    status, data, err = _http_json(
        f"{FYERS_API_BASE}/funds",
        headers=_auth_header(token),
        timeout=5.0,
    )
    if status == 200 and isinstance(data, dict) and data.get("s") == "ok":
        return data.get("fund_limit") or []
    logger.warning(f"[FYERS] Funds check failed (status={status}): {data or err}")
    return None


def exchange_auth_code(raw_auth_input: str) -> Dict[str, Any]:
    """Exchanges a one-time Fyers auth_code for an access_token and saves it to DB/env."""
    app_id = get_app_id()
    secret = get_secret_key()
    auth_code = extract_auth_code(raw_auth_input)
    if not app_id or not secret:
        return {"success": False, "error": "Missing FYERS_APP_ID or FYERS_SECRET_KEY"}
    if not auth_code:
        return {"success": False, "error": "Empty auth_code"}

    app_hash = hashlib.sha256(f"{app_id}:{secret}".encode("utf-8")).hexdigest()
    status, data, err = _http_json(
        f"{FYERS_API_BASE}/validate-authcode",
        payload={
            "grant_type": "authorization_code",
            "appIdHash": app_hash,
            "code": auth_code,
        },
        timeout=8.0,
    )
    if status != 200 or not isinstance(data, dict) or data.get("s") != "ok" or not data.get("access_token"):
        msg = (data.get("message") if isinstance(data, dict) else None) or err or f"HTTP {status}"
        return {"success": False, "error": f"Fyers auth_code exchange failed: {msg}"}

    access_token = str(data["access_token"]).strip()
    return update_access_token(access_token, allow_auth_code=False)


def update_access_token(raw_token: str, allow_auth_code: bool = True) -> Dict[str, Any]:
    """Validates and persists a fresh Fyers access_token (or exchanges an auth_code URL/JWT)."""
    cleaned = extract_auth_code(raw_token)
    if not cleaned or len(cleaned) < 20:
        return {"success": False, "error": "Invalid Fyers token format"}

    if allow_auth_code and _looks_like_auth_code(cleaned):
        return exchange_auth_code(cleaned)

    profile = get_profile(access_token=cleaned)
    if not profile:
        return {"success": False, "error": "Fyers rejected token during /profile verification"}

    try:
        database.set_config("FYERS_ACCESS_TOKEN", cleaned)
    except Exception as e:
        logger.warning(f"[FYERS] Failed to persist token in system_config: {e}")
    os.environ["FYERS_ACCESS_TOKEN"] = cleaned
    _clear_token_failure(None)
    fy_id = profile.get("fy_id", "UNKNOWN")
    name = profile.get("name", "Trader")
    logger.info(f"[FYERS] Access token verified & updated for {fy_id} ({name})")
    return {
        "success": True,
        "fy_id": fy_id,
        "name": name,
        "validity": "Daily until 06:30 AM IST",
    }


def get_connection_status() -> Dict[str, Any]:
    """Returns safe, secret-free Fyers API v3 health & data-feed status."""
    app_id = get_app_id()
    token = get_current_token()
    if not app_id or not token:
        return {
            "broker": "Fyers API v3",
            "configured": False,
            "connected": False,
            "execution_mode": "DATA_ONLY_PAPER_LOCKED",
            "status_text": "CREDENTIALS_MISSING",
            "auth_url": get_auth_url(),
        }

    profile = get_profile(token)
    if not profile:
        return {
            "broker": "Fyers API v3",
            "configured": True,
            "connected": False,
            "app_id": app_id,
            "execution_mode": "DATA_ONLY_PAPER_LOCKED",
            "status_text": "TOKEN_EXPIRED_NEEDS_LOGIN",
            "auth_url": get_auth_url(),
        }

    return {
        "broker": "Fyers API v3",
        "configured": True,
        "connected": True,
        "app_id": app_id,
        "fy_id": profile.get("fy_id"),
        "name": profile.get("name"),
        "execution_mode": "DATA_ONLY_PAPER_LOCKED",
        "status_text": f"CONNECTED ({profile.get('fy_id')} | Data Feed Ready)",
    }


def run_8am_handshake(force: bool = False) -> Dict[str, Any]:
    """
    Daily 8:00 AM IST Pre-Market Fyers token check.
    Fyers access tokens expire at 06:30 AM IST daily; warns on Telegram with /update_token link if invalid.
    """
    import telegram_notifier

    logger.info("[FYERS 8AM] Checking daily Fyers API v3 data feed token...")
    status = get_connection_status()
    if status.get("connected"):
        return {
            "status": "SUCCESS",
            "connected": True,
            "fy_id": status.get("fy_id"),
            "name": status.get("name"),
        }

    renew_url = f"http://{getattr(config, 'EC2_PUBLIC_IP', '3.104.77.17')}/update_token"
    reason_txt = str(status.get("status_text", "TOKEN_EXPIRED_NEEDS_LOGIN")).replace("`", "'")
    safe_url = renew_url.replace("`", "'")
    msg = (
        "🚨 *8:00 AM FYERS DATA FEED WARNING*\n\n"
        f"❌ Fyers token invalid or expired (daily 06:30 AM IST reset) — status: `{reason_txt}`\n"
        "⚠️ Renew before 09:15 AM IST or Iron Bot falls back to Angel One TOTP feed.\n\n"
        f"👉 *Renew Fyers / Dhan Token:* `{safe_url}`"
    )
    telegram_notifier.send_telegram_alert(msg)
    return {
        "status": "DISCONNECTED",
        "connected": False,
        "reason": reason_txt,
        "renew_url": renew_url,
    }


def fetch_historical_candles(
    symbol: str = "NSE:NIFTY50-INDEX",
    resolution: str = "5",
    range_from: Optional[str] = None,
    range_to: Optional[str] = None,
    days: int = 5,
    timeout: float = 8.0,
) -> List[Dict[str, Any]]:
    """
    Fetches OHLCV candles from Fyers /data/history with automatic chunking.
    Intraday resolutions are chunked <= 95 days; Daily/Weekly/Monthly <= 365 days.
    """
    if not is_configured():
        return []
    cur_token = get_current_token()
    if _is_token_in_cooldown(cur_token):
        return []

    now_ist = config.get_now_ist()
    end_dt = datetime.strptime(range_to, "%Y-%m-%d").date() if range_to else now_ist.date()
    if range_from:
        start_dt = datetime.strptime(range_from, "%Y-%m-%d").date()
    else:
        start_dt = end_dt - timedelta(days=max(1, int(days)))
    if start_dt > end_dt:
        return []

    is_daily_or_higher = str(resolution).upper() in ("D", "1D", "W", "1W", "M", "1M")
    max_chunk_days = 365 if is_daily_or_higher else 95

    hdrs = _auth_header(cur_token)
    candles_by_ts: Dict[int, Dict[str, Any]] = {}
    cur_start = start_dt
    chunks = 0

    while cur_start <= end_dt:
        cur_end = min(end_dt, cur_start + timedelta(days=max_chunk_days - 1))
        qs = urllib.parse.urlencode({
            "symbol": symbol,
            "resolution": str(resolution),
            "date_format": "1",
            "range_from": cur_start.strftime("%Y-%m-%d"),
            "range_to": cur_end.strftime("%Y-%m-%d"),
            "cont_flag": "1",
        })
        url = f"{FYERS_DATA_BASE}/history?{qs}"
        retry_delays = (1.0, 2.0, 4.0)
        status, data, err = 0, None, ""
        auth_aborted = False
        for attempt in range(len(retry_delays) + 1):
            status, data, err = _http_json(url, headers=hdrs, timeout=timeout)
            if status in (401, 403):
                logger.warning(f"[FYERS] History auth rejected (HTTP {status}); token likely expired.")
                _mark_token_failed(cur_token)
                auth_aborted = True
                break
            code = data.get("code") if isinstance(data, dict) else status
            if code in (-8, -15, -16, -17):
                msg = data.get("message") if isinstance(data, dict) else err
                logger.warning(f"[FYERS] Session invalid (code={code}): {msg}")
                _mark_token_failed(cur_token)
                auth_aborted = True
                break
            if status == 200 and isinstance(data, dict) and data.get("s") == "ok":
                break

            is_retryable = status == 429 or status >= 500 or status == 0 or code in (-429, 429)
            msg = data.get("message") if isinstance(data, dict) else err
            if is_retryable and attempt < len(retry_delays):
                wait_s = retry_delays[attempt]
                logger.warning(
                    f"[FYERS] History chunk {cur_start}..{cur_end} transient error "
                    f"(status={status}, code={code}); retrying in {wait_s:.0f}s "
                    f"(attempt {attempt + 1}/{len(retry_delays)})."
                )
                time.sleep(wait_s)
                continue
            raise RuntimeError(f"[FYERS] History chunk {cur_start}..{cur_end} failed after retries: {msg or status}")

        if auth_aborted:
            return []

        for bar in data.get("candles") or []:
            if not isinstance(bar, (list, tuple)) or len(bar) < 5:
                continue
            try:
                ts = int(bar[0])
                o, h, l, c = float(bar[1]), float(bar[2]), float(bar[3]), float(bar[4])
                v = int(float(bar[5])) if len(bar) > 5 and bar[5] is not None else 0
            except (TypeError, ValueError):
                continue
            if not all(math.isfinite(x) and x > 0.0 for x in (o, h, l, c)) or h < l:
                continue
            candles_by_ts[ts] = {
                "time": ts,
                "open": round(o, 2),
                "high": round(h, 2),
                "low": round(l, 2),
                "close": round(c, 2),
                "volume": max(0, v),
            }

        chunks += 1
        cur_start = cur_end + timedelta(days=1)
        if cur_start <= end_dt and chunks > 0:
            time.sleep(0.22)

    return [candles_by_ts[k] for k in sorted(candles_by_ts)]


def fetch_intraday_candles_5m(days: int = 7) -> List[Dict[str, Any]]:
    """Returns sorted 5-minute NIFTY 50 candles suitable for NativeMarketScanner."""
    return fetch_historical_candles(symbol="NSE:NIFTY50-INDEX", resolution="5", days=days, timeout=6.0)


def fetch_option_chain(symbol: str = "NSE:NIFTY50-INDEX", strikecount: int = 15) -> Optional[Dict[str, Any]]:
    """
    Fetches live NSE Nifty option chain from Fyers /data/options-chain-v3 and maps
    it to Iron Bot's canonical option_chain_shield snapshot schema.
    """
    if not is_configured():
        return None
    cur_token = get_current_token()
    if _is_token_in_cooldown(cur_token):
        return None

    qs = urllib.parse.urlencode({"symbol": symbol, "strikecount": int(strikecount)})
    url = f"{FYERS_DATA_BASE}/options-chain-v3?{qs}"
    status, payload, err = _http_json(url, headers=_auth_header(cur_token), timeout=4.0)
    if status != 200 or not isinstance(payload, dict) or payload.get("s") != "ok":
        code = payload.get("code") if isinstance(payload, dict) else None
        if status in (401, 403) or code in (-8, -15, -16, -17):
            _mark_token_failed(cur_token)
        logger.warning(f"[FYERS] Option chain fetch failed (status={status}): {payload or err}")
        return None

    data = payload.get("data") or {}
    chain = data.get("optionsChain") or []
    if not chain:
        logger.warning("[FYERS] Option chain response empty")
        return None

    spot = 0.0
    exchange_ts: Optional[float] = None
    for cand_ts_key in ("tt", "timestamp", "ltt", "exch_feed_time"):
        raw_ex_ts = data.get(cand_ts_key)
        if raw_ex_ts is not None:
            try:
                ts_num = float(raw_ex_ts)
                if ts_num > 1e12:
                    ts_num /= 1000.0
                if math.isfinite(ts_num) and ts_num > 1e9:
                    exchange_ts = ts_num
                    break
            except (TypeError, ValueError):
                pass

    strikes_raw: Dict[int, Dict[str, Any]] = {}
    for row in chain:
        if not isinstance(row, dict):
            continue
        if exchange_ts is None:
            for row_ts_key in ("ltt", "tt"):
                raw_row_ts = row.get(row_ts_key)
                if raw_row_ts is not None:
                    try:
                        rts = float(raw_row_ts)
                        if rts > 1e12:
                            rts /= 1000.0
                        if math.isfinite(rts) and rts > 1e9:
                            exchange_ts = rts
                            break
                    except (TypeError, ValueError):
                        pass

        opt_type = str(row.get("option_type") or "").upper()
        sp_raw = row.get("strike_price")
        if opt_type == "" or sp_raw in (-1, None, 0):
            try:
                cand_spot = float(row.get("ltp") or 0.0)
                if math.isfinite(cand_spot) and cand_spot > 0.0:
                    spot = cand_spot
            except (TypeError, ValueError):
                pass
            continue

        if opt_type not in ("CE", "PE"):
            continue
        try:
            sp = int(float(sp_raw))
            ltp = float(row.get("ltp") or 0.0)
            bid = float(row.get("bid") or 0.0)
            ask = float(row.get("ask") or 0.0)
            oi = int(float(row.get("oi") or 0))
            oich = int(float(row.get("oich") or 0))
            vol = int(float(row.get("volume") or 0))
        except (TypeError, ValueError):
            continue
        if sp <= 0 or not math.isfinite(ltp):
            continue

        if ltp > 0.0:
            ask_eff = round(ask, 2) if (math.isfinite(ask) and ask > 0.0) else round(ltp + 0.6, 2)
            bid_eff = round(bid, 2) if (math.isfinite(bid) and bid > 0.0) else round(max(0.05, ltp - 0.6), 2)
        else:
            ask_eff = round(ask, 2) if math.isfinite(ask) and ask > 0.0 else 0.0
            bid_eff = round(bid, 2) if math.isfinite(bid) and bid > 0.0 else 0.0

        strikes_raw.setdefault(sp, {"CE": {}, "PE": {}})
        strikes_raw[sp][opt_type] = {
            "lastPrice": round(ltp, 2),
            "askPrice": ask_eff,
            "bidprice": bid_eff,
            "openInterest": max(0, oi),
            "oich": oich,
            "volume": max(0, vol),
            "symbol": row.get("symbol", ""),
        }

    if not math.isfinite(spot) or spot <= 0.0 or not strikes_raw:
        logger.warning("[FYERS] Option chain missing valid spot or strike quotes")
        return None

    atm_strike = round(spot / 50.0) * 50
    expiry_list = data.get("expiryData") or []
    nearest_expiry = str((expiry_list[0] or {}).get("date") or "Weekly") if expiry_list else "Weekly"

    vix_info = data.get("indiavixData") or {}
    try:
        vix_val = float(vix_info.get("ltp") or 15.0)
        if not math.isfinite(vix_val) or vix_val <= 0.0:
            vix_val = 15.0
    except (TypeError, ValueError):
        vix_val = 15.0

    # P1-5: Compute Black-Scholes per-strike Delta & Implied Volatility for accurate ITM/ATM/OTM Greeks
    dte_years = _parse_expiry_dte_years(nearest_expiry)
    for sp, rec in strikes_raw.items():
        for opt_type in ("CE", "PE"):
            side = rec.get(opt_type) or {}
            if not side:
                continue
            is_c = opt_type == "CE"
            bs_delta, bs_iv = compute_bs_delta_and_iv(
                spot=spot,
                strike=float(sp),
                dte_years=dte_years,
                option_price=float(side.get("lastPrice") or 0.0),
                is_call=is_c,
                default_iv_pct=vix_val,
            )
            side["delta"] = bs_delta
            side["impliedVolatility"] = bs_iv

    total_call_oi = int(float(data.get("callOi") or 0)) or sum(
        (v.get("CE") or {}).get("openInterest", 0) for v in strikes_raw.values()
    )
    total_put_oi = int(float(data.get("putOi") or 0)) or sum(
        (v.get("PE") or {}).get("openInterest", 0) for v in strikes_raw.values()
    )
    pcr = round(total_put_oi / total_call_oi, 2) if total_call_oi > 0 else 1.0

    near_strikes = sorted(sp for sp in strikes_raw if abs(sp - spot) <= 500)
    if not near_strikes:
        near_strikes = sorted(strikes_raw)
    call_cands = [sp for sp in near_strikes if sp >= atm_strike] or near_strikes
    put_cands = [sp for sp in near_strikes if sp <= atm_strike] or near_strikes

    call_wall_sp = max(call_cands, key=lambda sp: (strikes_raw[sp].get("CE") or {}).get("openInterest", 0))
    put_wall_sp = max(put_cands, key=lambda sp: (strikes_raw[sp].get("PE") or {}).get("openInterest", 0))

    atm_entry = strikes_raw.get(atm_strike) or {}
    ce_info = atm_entry.get("CE") or {}
    pe_info = atm_entry.get("PE") or {}
    ce_ltp = float(ce_info.get("lastPrice") or 0.0)
    pe_ltp = float(pe_info.get("lastPrice") or 0.0)

    # P1-3: Replace blind wall-clock time.time() with exchange_ts + sequential quote-fingerprint tracking
    now_ts = time.time()
    now_ist = config.get_now_ist()
    in_mkt = (now_ist.weekday() < 5) and (dt_time(9, 15) <= now_ist.time() <= dt_time(15, 30))
    fp = (round(spot, 2), round(ce_ltp, 2), round(pe_ltp, 2), total_call_oi, total_put_oi, atm_strike)
    with _CHAIN_STATE_LOCK:
        if in_mkt:
            if _CHAIN_STALL_TRACKER["fingerprint"] == fp:
                _CHAIN_STALL_TRACKER["same_count"] += 1
            else:
                _CHAIN_STALL_TRACKER["fingerprint"] = fp
                _CHAIN_STALL_TRACKER["last_change_ts"] = now_ts
                _CHAIN_STALL_TRACKER["same_count"] = 1
        else:
            _CHAIN_STALL_TRACKER["fingerprint"] = fp
            _CHAIN_STALL_TRACKER["last_change_ts"] = now_ts
            _CHAIN_STALL_TRACKER["same_count"] = 1
        tracker_ts = float(_CHAIN_STALL_TRACKER["last_change_ts"] or now_ts)
        frozen_polls = int(_CHAIN_STALL_TRACKER["same_count"])

    effective_upstream_ts = exchange_ts if exchange_ts is not None else tracker_ts
    if frozen_polls >= 2 and in_mkt:
        effective_upstream_ts = min(effective_upstream_ts, tracker_ts)

    return {
        "spot": round(spot, 2),
        "expiry": nearest_expiry,
        "atm_strike": atm_strike,
        "strikes": strikes_raw,
        "ce_ltp": ce_ltp,
        "pe_ltp": pe_ltp,
        "ce_ask": float(ce_info.get("askPrice") or (round(ce_ltp + 0.6, 2) if ce_ltp > 0 else 0.0)),
        "ce_bid": float(ce_info.get("bidprice") or (round(max(0.05, ce_ltp - 0.6), 2) if ce_ltp > 0 else 0.0)),
        "pe_ask": float(pe_info.get("askPrice") or (round(pe_ltp + 0.6, 2) if pe_ltp > 0 else 0.0)),
        "pe_bid": float(pe_info.get("bidprice") or (round(max(0.05, pe_ltp - 0.6), 2) if pe_ltp > 0 else 0.0)),
        "ce_delta": float(ce_info.get("delta") or 0.50),
        "pe_delta": float(pe_info.get("delta") or -0.50),
        "ce_iv": float(ce_info.get("impliedVolatility") or round(vix_val, 2)),
        "pe_iv": float(pe_info.get("impliedVolatility") or round(vix_val, 2)),
        "vix": round(vix_val, 2),
        "call_wall_resistance": int(call_wall_sp),
        "put_wall_support": int(put_wall_sp),
        "call_wall_oi": int((strikes_raw[call_wall_sp].get("CE") or {}).get("openInterest") or 0),
        "put_wall_oi": int((strikes_raw[put_wall_sp].get("PE") or {}).get("openInterest") or 0),
        "total_call_oi": total_call_oi,
        "total_put_oi": total_put_oi,
        "pcr": pcr,
        "sentiment": "🟢 BULLISH (Put Support)" if pcr >= 1.05 else ("🔴 BEARISH (Call Resistance)" if pcr <= 0.85 else "⚪ BALANCED"),
        "source": "fyers",
        "is_simulated": False,
        "upstream_ts": effective_upstream_ts,
        "frozen_polls": frozen_polls,
        "timestamp": config.get_now_str_ist(),
    }
