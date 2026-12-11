"""
Option A (D1) Autonomous 15-Minute BB-KC Squeeze Release + MACD + ADX < 16 Scanner.

Verified 5-year out-of-sample winner across NSE NIFTY 50 (2021-2026):
- Squeeze ON: Bollinger Bands(20, 2.0) strictly inside Keltner Channels(20 EMA, 1.5 * ATR20)
- Squeeze Release: prev bar Squeeze ON -> confirmed closed bar Squeeze OFF
- Chop/Coiling Confirmation: Wilder ADX(14) < 16.0
- Momentum & Structure Alignment:
  * BUY_CE when MACD(12,26,9) histogram > 0 and Spot Close > BB_MID(20)
  * BUY_PE when MACD(12,26,9) histogram < 0 and Spot Close < BB_MID(20)
- Targets ITM ~0.70 Delta strikes, capped Option SL, BB_MID spot SL, and 1.4R/2.2R ratchet trailing.
"""

from datetime import datetime
import json
import logging
import math
import os
import ssl
import time
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

import config

logger = logging.getLogger("SqueezeScanner")

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}
_SSL_CTX = ssl.create_default_context()


def compute_ema(vals: List[float], period: int) -> List[float]:
    """Computes standard exponential moving average over vals."""
    if not vals:
        return []
    alpha = 2.0 / (float(period) + 1.0)
    out = [float(vals[0])]
    for v in vals[1:]:
        out.append(alpha * float(v) + (1.0 - alpha) * out[-1])
    return out


def compute_atr(bars: List[Dict[str, Any]], period: int) -> List[float]:
    """Computes Wilder True Range & ATR series matching backtest D1 definition."""
    if not bars:
        return []
    tr: List[float] = []
    for i, b in enumerate(bars):
        h = float(b["high"])
        l = float(b["low"])
        if i == 0:
            tr.append(max(0.0, h - l))
        else:
            pc = float(bars[i - 1]["close"])
            tr.append(max(h - l, abs(h - pc), abs(l - pc)))

    atr: List[float] = []
    for i, val in enumerate(tr):
        if i == 0:
            atr.append(val)
        elif i < period:
            atr.append((atr[-1] * i + val) / float(i + 1))
        else:
            atr.append((atr[-1] * (period - 1) + val) / float(period))
    return atr


def compute_adx(bars: List[Dict[str, Any]], period: int = 14) -> List[float]:
    """Computes Wilder ADX(period) on 15m OHLC bars."""
    n = len(bars)
    if n < period + 2:
        return [0.0] * n

    tr_l = [0.0]
    pdm_l = [0.0]
    mdm_l = [0.0]
    for i in range(1, n):
        h = float(bars[i]["high"])
        l = float(bars[i]["low"])
        pc = float(bars[i - 1]["close"])
        ph = float(bars[i - 1]["high"])
        pl = float(bars[i - 1]["low"])
        tr_l.append(max(h - l, abs(h - pc), abs(l - pc)))
        up = h - ph
        dn = pl - l
        pdm_l.append(up if (up > dn and up > 0.0) else 0.0)
        mdm_l.append(dn if (dn > up and dn > 0.0) else 0.0)

    def _wilder_sum(arr: List[float]) -> List[float]:
        res = [0.0] * n
        s = sum(arr[1 : period + 1])
        res[period] = s
        for idx in range(period + 1, n):
            s = s - (s / float(period)) + arr[idx]
            res[idx] = s
        return res

    atr_s = _wilder_sum(tr_l)
    p_s = _wilder_sum(pdm_l)
    m_s = _wilder_sum(mdm_l)

    dx = [0.0] * n
    for i in range(period, n):
        if atr_s[i] <= 1e-9:
            continue
        pdi = 100.0 * p_s[i] / atr_s[i]
        mdi = 100.0 * m_s[i] / atr_s[i]
        denom = pdi + mdi
        dx[i] = (100.0 * abs(pdi - mdi) / denom) if denom > 1e-9 else 0.0

    adx = [0.0] * n
    start = min(n - 1, 2 * period)
    adx[start] = sum(dx[period : start + 1]) / float(max(1, start - period + 1))
    for i in range(start + 1, n):
        adx[i] = (adx[i - 1] * (period - 1) + dx[i]) / float(period)
    return adx


def _todays_open_ist(candles: List[Dict[str, Any]], now_ist: Optional[datetime] = None) -> float:
    if not candles:
        return 0.0
    today_date = (now_ist or config.get_now_ist()).date()
    for bar in candles:
        try:
            dt = datetime.fromtimestamp(float(bar["time"]), tz=config.IST_TIMEZONE)
            if dt.date() == today_date:
                return float(bar["open"])
        except Exception:
            continue
    return float(candles[-1]["open"])


def compute_squeeze_indicators(candles_15m: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Computes full BB(20,2), KC(20,1.5), MACD(12,26,9), ATR(14), and ADX(14) arrays."""
    n = len(candles_15m)
    closes = [float(b["close"]) for b in candles_15m]
    ema12 = compute_ema(closes, 12)
    ema20 = compute_ema(closes, 20)
    ema26 = compute_ema(closes, 26)
    macd_line = [a - b for a, b in zip(ema12, ema26)]
    macd_sig = compute_ema(macd_line, 9)
    macd_hist = [m - s for m, s in zip(macd_line, macd_sig)]
    atr14 = compute_atr(candles_15m, 14)
    atr20 = compute_atr(candles_15m, 20)
    adx14 = compute_adx(candles_15m, 14)

    bb_mid = list(closes)
    squeeze_on = [False] * n
    for i in range(19, n):
        win = closes[i - 19 : i + 1]
        m = sum(win) / 20.0
        var = sum((x - m) ** 2 for x in win) / 20.0
        sd = math.sqrt(max(0.0, var))
        bb_mid[i] = m
        bb_u = m + 2.0 * sd
        bb_l = m - 2.0 * sd
        kc_u = ema20[i] + 1.5 * atr20[i]
        kc_l = ema20[i] - 1.5 * atr20[i]
        squeeze_on[i] = (bb_u < kc_u) and (bb_l > kc_l)

    return {
        "bb_mid": bb_mid,
        "squeeze_on": squeeze_on,
        "macd_hist": macd_hist,
        "atr14": atr14,
        "adx14": adx14,
        "ema20": ema20,
    }


class SqueezeScanner:
    """Live 15M BB-KC Squeeze Release + MACD + ADX < 16 Scanner for Option A (D1)."""

    def __init__(self):
        self.last_candle_time: int = 0
        self.data_source: str = "yahoo"
        self.last_snapshot: Dict[str, Any] = {}
        self._cached_candles: List[Dict[str, float]] = []
        self._cache_ts: float = 0.0
        self._cache_mono: float = 0.0
        self._yahoo_cooldown_until: Dict[str, float] = {}
        self._yahoo_backoff_sec: Dict[str, float] = {}

    @staticmethod
    def _crossed_bar_boundary(cached_wall: float, cur_wall: float, bars: List[Dict[str, float]]) -> bool:
        if not bars:
            return True
        last_ts = int(bars[-1]["time"])
        confirm_at = last_ts + 890.0
        if cached_wall < confirm_at <= cur_wall:
            return True
        return int(cached_wall // 900) != int(cur_wall // 900)

    def fetch_intraday_candles_15m(self, now_ts: Optional[float] = None) -> List[Dict[str, float]]:
        """
        Fetches 15-day rolling 15-minute NIFTY 50 candles (~375 bars) so Wilder
        ADX(14), EMA(26), BB(20), and KC(20) are cleanly warmed from 09:15 AM IST.
        Uses a bar-boundary-aware 45s cache outside test mode and tries Fyers -> Angel One TOTP -> Yahoo (with 429 backoff).
        """
        cur_ts = float(time.time() if now_ts is None else now_ts)
        cur_mono = time.monotonic() if now_ts is None else cur_ts
        is_test = os.environ.get("IRON_BOT_TEST_MODE") == "1"
        if (
            not is_test
            and self._cached_candles
            and 0.0 <= (cur_mono - self._cache_mono) < 45.0
            and not self._crossed_bar_boundary(self._cache_ts, cur_ts, self._cached_candles)
        ):
            return self._cached_candles

        if getattr(config, "ENABLE_FYERS_DATA", True):
            try:
                import fyers_connector
                import market_recorder

                if fyers_connector.is_configured():
                    fyers_candles = fyers_connector.fetch_historical_candles(
                        symbol="NSE:NIFTY50-INDEX", resolution="15", days=15, timeout=6.0
                    )
                    if len(fyers_candles) >= 35:
                        self.data_source = "fyers"
                        self._cached_candles = fyers_candles
                        self._cache_ts = cur_ts
                        self._cache_mono = cur_mono
                        cutoff = int(cur_ts) - 900
                        closed_bars = [c for c in fyers_candles if int(c.get("time", 0)) <= cutoff]
                        if closed_bars:
                            try:
                                market_recorder.upsert_candles("NSE:NIFTY50-INDEX", "15", closed_bars, source="fyers")
                            except Exception as rec_err:
                                logger.debug(f"[SQUEEZE] 15m candle recording skipped: {rec_err}")
                        return fyers_candles
                    logger.warning("[SQUEEZE] Fyers returned insufficient 15m candles; trying Angel One TOTP / Yahoo.")
            except Exception as fy_err:
                logger.warning(f"[SQUEEZE] Fyers 15m feed failed ({fy_err}); trying Angel One TOTP / Yahoo.")

        if getattr(config, "ENABLE_ANGEL_DATA", True):
            try:
                import angel_connector
                import market_recorder

                if angel_connector.is_configured():
                    angel_candles = angel_connector.fetch_intraday_candles_15m(days=15)
                    if len(angel_candles) >= 35:
                        self.data_source = "angel"
                        self._cached_candles = angel_candles
                        self._cache_ts = cur_ts
                        self._cache_mono = cur_mono
                        cutoff = int(cur_ts) - 900
                        closed_bars = [c for c in angel_candles if int(c.get("time", 0)) <= cutoff]
                        if closed_bars:
                            try:
                                market_recorder.upsert_candles("NSE:NIFTY50-INDEX", "15", closed_bars, source="angel")
                            except Exception as rec_err:
                                logger.debug(f"[SQUEEZE] Angel 15m candle recording skipped: {rec_err}")
                        return angel_candles
                    logger.warning("[SQUEEZE] Angel One returned insufficient 15m candles; falling back to Yahoo Finance.")
            except Exception as ang_err:
                logger.warning(f"[SQUEEZE] Angel One 15m feed failed ({ang_err}); falling back to Yahoo Finance.")

        for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
            if not is_test and cur_mono < self._yahoo_cooldown_until.get(host, 0.0):
                continue
            url = f"https://{host}/v8/finance/chart/%5ENSEI?interval=15m&range=15d"
            req = urllib.request.Request(url, headers=_HEADERS)
            try:
                with urllib.request.urlopen(req, context=_SSL_CTX, timeout=6) as resp:
                    data = json.loads(resp.read().decode("utf-8"))

                chart_res = (data.get("chart") or {}).get("result") or []
                res = chart_res[0] if (chart_res and isinstance(chart_res[0], dict)) else {}
                times = res.get("timestamp")
                if not times:
                    continue
                quotes_list = (res.get("indicators") or {}).get("quote") or []
                q = quotes_list[0] if (quotes_list and isinstance(quotes_list[0], dict)) else {}
                opens = q.get("open") or []
                highs = q.get("high") or []
                lows = q.get("low") or []
                closes = q.get("close") or []

                candles: List[Dict[str, float]] = []
                limit = min(len(times), len(opens), len(highs), len(lows), len(closes))
                for i in range(limit):
                    t = times[i]
                    o, h, l, c = opens[i], highs[i], lows[i], closes[i]
                    if None in (t, o, h, l, c):
                        continue
                    try:
                        ts_int = int(t)
                        fo, fh, fl, fc = float(o), float(h), float(l), float(c)
                    except (TypeError, ValueError):
                        continue
                    if not all(math.isfinite(v) for v in (fo, fh, fl, fc)):
                        continue
                    if ts_int % 900 != 0:
                        if candles and 0 <= (ts_int - int(candles[-1]["time"])) < 900:
                            candles[-1]["close"] = round(fc, 2)
                            candles[-1]["high"] = max(candles[-1]["high"], round(fh, 2))
                            candles[-1]["low"] = min(candles[-1]["low"], round(fl, 2))
                        continue
                    candles.append(
                        {
                            "time": ts_int,
                            "open": round(fo, 2),
                            "high": round(fh, 2),
                            "low": round(fl, 2),
                            "close": round(fc, 2),
                        }
                    )

                if candles:
                    self._yahoo_cooldown_until.pop(host, None)
                    self._yahoo_backoff_sec.pop(host, None)
                    self.data_source = "yahoo"
                    self._cached_candles = candles
                    self._cache_ts = cur_ts
                    self._cache_mono = cur_mono
                    try:
                        import market_recorder
                        cutoff = int(cur_ts) - 900
                        closed_bars = [c for c in candles if int(c.get("time", 0)) <= cutoff]
                        if closed_bars:
                            market_recorder.upsert_candles("NSE:NIFTY50-INDEX", "15", closed_bars, source="yahoo")
                    except Exception as rec_err:
                        logger.debug(f"[SQUEEZE] Yahoo 15m candle recording skipped: {rec_err}")
                    return candles
            except Exception as e:
                if "429" in str(e):
                    prev_wait = self._yahoo_backoff_sec.get(host, 90.0)
                    wait_sec = min(600.0, prev_wait * 2.0)
                    self._yahoo_backoff_sec[host] = wait_sec
                    self._yahoo_cooldown_until[host] = cur_mono + wait_sec
                    logger.warning(f"[SQUEEZE] Yahoo {host} rate-limited (429); backing off for {wait_sec:.0f}s.")
                else:
                    logger.warning(f"[SQUEEZE] Yahoo {host} 15m fetch failed: {e}")
        return []

    def evaluate_15m_squeeze(
        self,
        candles_15m: List[Dict[str, Any]],
        now_ts: Optional[float] = None,
        now_ist: Optional[datetime] = None,
    ) -> Tuple[int, float, Optional[Dict[str, Any]]]:
        """
        Evaluates Option A (D1) on confirmed closed 15m bars:
          squeeze_on[i-1] and not squeeze_on[i] and adx14[i] < SQUEEZE_ADX_MAX
          BUY_CE if macd_hist[i] > 0 and close > bb_mid[i]
          BUY_PE if macd_hist[i] < 0 and close < bb_mid[i]
        Returns (pos_state, last_spot, signal_dict_or_none).
        """
        n = len(candles_15m)
        if n < 35:
            spot = float(candles_15m[-1]["close"]) if candles_15m else 0.0
            return 0, spot, None

        cur_ts = float(now_ts or time.time())
        last_bar_time = float(candles_15m[-1]["time"])
        eval_idx = (n - 1) if (cur_ts >= last_bar_time + 890.0) else (n - 2 if n >= 2 else n - 1)
        eval_candle = candles_15m[eval_idx]
        candle_ts = int(eval_candle["time"])
        close_px = float(eval_candle["close"])

        ind = compute_squeeze_indicators(candles_15m)
        sq = ind["squeeze_on"]
        adx14 = ind["adx14"]
        macd_hist = ind["macd_hist"]
        atr14 = ind["atr14"]
        bb_mid = ind["bb_mid"]

        adx_val = float(adx14[eval_idx])
        hist_val = float(macd_hist[eval_idx])
        atr_val = float(atr14[eval_idx])
        bb_mid_val = float(bb_mid[eval_idx])
        sq_prev = bool(sq[eval_idx - 1])
        sq_now = bool(sq[eval_idx])
        sq_released = sq_prev and (not sq_now)

        adx_max = float(getattr(config, "SQUEEZE_ADX_MAX", 16.0))
        pos_state = 1 if (hist_val > 0 and close_px > bb_mid_val) else (-1 if (hist_val < 0 and close_px < bb_mid_val) else 0)

        self.last_snapshot = {
            "candle_time": candle_ts,
            "close": round(close_px, 2),
            "bb_mid": round(bb_mid_val, 2),
            "atr14": round(atr_val, 2),
            "adx14": round(adx_val, 2),
            "macd_hist": round(hist_val, 4),
            "squeeze_on": sq_now,
            "squeeze_prev": sq_prev,
            "squeeze_released": sq_released,
            "status": "RELEASED" if sq_released else ("COILING" if sq_now else "EXPANSION"),
            "source": self.data_source,
        }

        if not (sq_released and adx_val < adx_max):
            return pos_state, close_px, None

        # Reject stale or prior-day holiday bars & enforce 09:30-14:15 IST entry window
        bar_close_dt = datetime.fromtimestamp(candle_ts + 900, tz=config.IST_TIMEZONE)
        cur_dt = now_ist or datetime.fromtimestamp(cur_ts, tz=config.IST_TIMEZONE)
        if bar_close_dt.date() != cur_dt.date() or (cur_ts - (candle_ts + 900.0)) > 960.0:
            return pos_state, close_px, None
        bar_close_ist = bar_close_dt.time()
        start_t = getattr(config, "SQUEEZE_ENTRY_START", None) or getattr(config, "MARKET_START_TIME", None)
        end_t = getattr(config, "SQUEEZE_ENTRY_END", None) or getattr(config, "NO_NEW_ENTRY_AFTER", None)
        if start_t and end_t and not (start_t <= bar_close_ist <= end_t):
            return pos_state, close_px, None

        if candle_ts == self.last_candle_time:
            return pos_state, close_px, None

        sig_type: Optional[str] = None
        if hist_val > 0.0 and close_px > bb_mid_val:
            sig_type = "BUY_CE"
        elif hist_val < 0.0 and close_px < bb_mid_val:
            sig_type = "BUY_PE"

        if not sig_type:
            return pos_state, close_px, None

        self.last_candle_time = candle_ts
        day_open = _todays_open_ist(candles_15m, now_ist=now_ist)
        signal_data = {
            "signal": sig_type,
            "strategy": "15M_BBKC_ADX16",
            "target_delta": float(getattr(config, "SQUEEZE_TARGET_DELTA", 0.70)),
            "min_option_premium": float(getattr(config, "SQUEEZE_MIN_OPTION_PREMIUM", 25.0)),
            "max_option_premium": float(getattr(config, "SQUEEZE_MAX_OPTION_PREMIUM", 800.0)),
            "spot": round(close_px, 2),
            "day_open": round(day_open, 2),
            "candle_open": round(float(eval_candle["open"]), 2),
            "candle_high": round(float(eval_candle["high"]), 2),
            "candle_low": round(float(eval_candle["low"]), 2),
            "candle_close": round(close_px, 2),
            "candle_range": round(float(eval_candle["high"]) - float(eval_candle["low"]), 2),
            "atr": round(atr_val, 2),
            "adx": round(adx_val, 2),
            "macd_hist": round(hist_val, 4),
            "bb_mid": round(bb_mid_val, 2),
            "timestamp": candle_ts,
        }
        return pos_state, close_px, signal_data


squeeze_scanner = SqueezeScanner()
