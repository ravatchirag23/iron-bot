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
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import config
import database

logger = logging.getLogger("IronBot.Fyers")

FYERS_API_BASE = "https://api-t1.fyers.in/api/v3"
FYERS_DATA_BASE = "https://api-t1.fyers.in/data"
DEFAULT_REDIRECT_URI = "https://trade.fyers.in/api-login/redirect-uri/index.html"

_ssl_ctx = ssl.create_default_context()
if os.environ.get("IRON_BOT_INSECURE_SSL") == "1":
    _ssl_ctx.check_hostname = False
    _ssl_ctx.verify_mode = ssl.CERT_NONE


def _get_setting(key: str, default: str = "") -> str:
    """Reads non-empty value from system_config DB first, then os.environ, then config."""
    try:
        db_val = database.get_config(key)
        if db_val and str(db_val).strip():
            return str(db_val).strip()
    except Exception:
        pass
    env_val = os.environ.get(key)
    if env_val and env_val.strip():
        return env_val.strip()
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

    hdrs = _auth_header()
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
        status, data, err = _http_json(url, headers=hdrs, timeout=timeout)
        if status in (401, 403):
            logger.warning(f"[FYERS] History auth rejected (HTTP {status}); token likely expired.")
            break
        if status != 200 or not isinstance(data, dict) or data.get("s") != "ok":
            code = data.get("code") if isinstance(data, dict) else status
            msg = data.get("message") if isinstance(data, dict) else err
            # Code -16 / -17 indicates invalid/expired session token
            if code in (-16, -17, -15):
                logger.warning(f"[FYERS] Session invalid (code={code}): {msg}")
                break
            logger.warning(f"[FYERS] History chunk {cur_start}..{cur_end} failed: {msg or status}")
        else:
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

    qs = urllib.parse.urlencode({"symbol": symbol, "strikecount": int(strikecount)})
    url = f"{FYERS_DATA_BASE}/options-chain-v3?{qs}"
    status, payload, err = _http_json(url, headers=_auth_header(), timeout=4.0)
    if status != 200 or not isinstance(payload, dict) or payload.get("s") != "ok":
        logger.warning(f"[FYERS] Option chain fetch failed (status={status}): {payload or err}")
        return None

    data = payload.get("data") or {}
    chain = data.get("optionsChain") or []
    if not chain:
        logger.warning("[FYERS] Option chain response empty")
        return None

    spot = 0.0
    strikes_raw: Dict[int, Dict[str, Any]] = {}
    for row in chain:
        if not isinstance(row, dict):
            continue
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

    now_ts = time.time()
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
        "ce_delta": 0.50,
        "pe_delta": -0.50,
        "ce_iv": round(vix_val, 2),
        "pe_iv": round(vix_val, 2),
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
        "upstream_ts": now_ts,
        "timestamp": config.get_now_str_ist(),
    }
