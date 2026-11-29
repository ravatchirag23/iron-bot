"""
Zero-Cost Market Data Recorder & Historical Archive for Iron Bot
Stores real NSE Nifty candles (1m, 5m, 1D) and live option-chain/strike snapshots
in a dedicated SQLite WAL database (`market_data.db`) isolated from `trades.db`
so live execution locks never contend with historical recording.
"""

import argparse
import csv
import logging
import math
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Dict, List, Optional

import config

logger = logging.getLogger("IronBot.MarketRecorder")

_write_lock = threading.Lock()
_snap_lock = threading.Lock()
_initialized_paths: set = set()
_last_snap_record_ts = 0.0
_thread_local = threading.local()


def _get_pooled_connection(path: str) -> sqlite3.Connection:
    """Returns a thread-local WAL-configured SQLite connection so PRAGMAs execute once per thread/DB path."""
    conns: Dict[str, sqlite3.Connection] = getattr(_thread_local, "conns", None)
    if conns is None:
        conns = {}
        _thread_local.conns = conns

    conn = conns.get(path)
    if conn is not None:
        try:
            conn.execute("SELECT 1")
            return conn
        except sqlite3.Error:
            try:
                conn.close()
            except Exception:
                pass
            conns.pop(path, None)

    conn = sqlite3.connect(path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 15000;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conns[path] = conn
    return conn


def close_pooled_connections() -> None:
    """Closes any cached SQLite connections on the calling thread cleanly."""
    conns: Optional[Dict[str, sqlite3.Connection]] = getattr(_thread_local, "conns", None)
    if not conns:
        return
    for conn in list(conns.values()):
        try:
            conn.close()
        except Exception:
            pass
    conns.clear()


def get_market_db_path() -> str:
    return os.environ.get(
        "IRON_BOT_MARKET_DB_PATH",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "market_data.db"),
    )


def _recording_enabled() -> bool:
    if os.environ.get("IRON_BOT_TEST_MODE") != "1":
        return True
    return bool(os.environ.get("IRON_BOT_MARKET_DB_PATH"))


@contextmanager
def market_db_session():
    path = get_market_db_path()
    ensure_schema(path)
    conn = _get_pooled_connection(path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def ensure_schema(db_path: Optional[str] = None) -> None:
    path = db_path or get_market_db_path()
    if path in _initialized_paths and os.path.exists(path):
        return
    with _write_lock:
        if path in _initialized_paths and os.path.exists(path):
            return
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(path, timeout=30.0)
        try:
            cur = conn.cursor()
            cur.execute("PRAGMA journal_mode = WAL;")
            cur.execute("PRAGMA synchronous = NORMAL;")
            cur.execute("""
            CREATE TABLE IF NOT EXISTS market_candles (
                symbol TEXT NOT NULL,
                resolution TEXT NOT NULL,
                ts INTEGER NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                volume INTEGER DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'fyers',
                PRIMARY KEY (symbol, resolution, ts)
            );
            """)
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_candles_sym_res_ts ON market_candles(symbol, resolution, ts);"
            )
            cur.execute("""
            CREATE TABLE IF NOT EXISTS option_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recorded_at TEXT NOT NULL,
                ts REAL NOT NULL,
                source TEXT NOT NULL,
                spot REAL NOT NULL,
                vix REAL DEFAULT 0.0,
                expiry TEXT DEFAULT '',
                atm_strike INTEGER NOT NULL,
                pcr REAL DEFAULT 1.0,
                call_wall INTEGER DEFAULT 0,
                put_wall INTEGER DEFAULT 0,
                ce_ltp REAL DEFAULT 0.0,
                ce_bid REAL DEFAULT 0.0,
                ce_ask REAL DEFAULT 0.0,
                ce_oi INTEGER DEFAULT 0,
                pe_ltp REAL DEFAULT 0.0,
                pe_bid REAL DEFAULT 0.0,
                pe_ask REAL DEFAULT 0.0,
                pe_oi INTEGER DEFAULT 0
            );
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_opt_snap_ts ON option_snapshots(ts);")
            cur.execute("""
            CREATE TABLE IF NOT EXISTS option_strike_ticks (
                snapshot_id INTEGER NOT NULL,
                strike INTEGER NOT NULL,
                ce_ltp REAL DEFAULT 0.0,
                ce_bid REAL DEFAULT 0.0,
                ce_ask REAL DEFAULT 0.0,
                ce_oi INTEGER DEFAULT 0,
                ce_oich INTEGER DEFAULT 0,
                ce_iv REAL DEFAULT 0.0,
                ce_volume INTEGER DEFAULT 0,
                pe_ltp REAL DEFAULT 0.0,
                pe_bid REAL DEFAULT 0.0,
                pe_ask REAL DEFAULT 0.0,
                pe_oi INTEGER DEFAULT 0,
                pe_oich INTEGER DEFAULT 0,
                pe_iv REAL DEFAULT 0.0,
                pe_volume INTEGER DEFAULT 0,
                PRIMARY KEY (snapshot_id, strike)
            );
            """)
            # Safe schema migrations for existing market_data.db databases
            for alter_sql in (
                "ALTER TABLE option_strike_ticks ADD COLUMN ce_oich INTEGER DEFAULT 0",
                "ALTER TABLE option_strike_ticks ADD COLUMN ce_iv REAL DEFAULT 0.0",
                "ALTER TABLE option_strike_ticks ADD COLUMN ce_volume INTEGER DEFAULT 0",
                "ALTER TABLE option_strike_ticks ADD COLUMN pe_oich INTEGER DEFAULT 0",
                "ALTER TABLE option_strike_ticks ADD COLUMN pe_iv REAL DEFAULT 0.0",
                "ALTER TABLE option_strike_ticks ADD COLUMN pe_volume INTEGER DEFAULT 0",
            ):
                try:
                    cur.execute(alter_sql)
                except sqlite3.OperationalError:
                    pass
            conn.commit()
            _initialized_paths.add(path)
        finally:
            conn.close()


def upsert_candles(
    symbol: str,
    resolution: str,
    candles: List[Dict[str, Any]],
    source: str = "fyers",
) -> int:
    """Safely stores valid OHLCV bars into market_candles (idempotent upsert)."""
    if not _recording_enabled() or not candles:
        return 0

    rows = []
    for c in candles:
        if not isinstance(c, dict):
            continue
        try:
            ts = int(c["time"])
            o = float(c["open"])
            h = float(c["high"])
            l = float(c["low"])
            cl = float(c["close"])
            v = int(float(c.get("volume", 0) or 0))
        except (KeyError, TypeError, ValueError):
            continue
        if ts <= 0 or not all(math.isfinite(x) and x > 0.0 for x in (o, h, l, cl)) or h < l:
            continue
        rows.append((symbol, str(resolution), ts, round(o, 2), round(h, 2), round(l, 2), round(cl, 2), max(0, v), source))

    if not rows:
        return 0

    with market_db_session() as conn:
        conn.executemany(
            """
            INSERT OR REPLACE INTO market_candles
            (symbol, resolution, ts, open, high, low, close, volume, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
    return len(rows)


def load_candles(
    symbol: str = "NSE:NIFTY50-INDEX",
    resolution: str = "5",
    start_ts: int = 0,
    end_ts: Optional[int] = None,
    limit: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Loads sorted historical candles from market_data.db for backtesting/replay (untruncated by default)."""
    path = get_market_db_path()
    if not os.path.exists(path):
        return []
    ensure_schema(path)
    clauses = ["symbol = ?", "resolution = ?", "ts >= ?"]
    params: List[Any] = [symbol, str(resolution), int(start_ts)]
    if end_ts is not None:
        clauses.append("ts <= ?")
        params.append(int(end_ts))
    sql = (
        "SELECT ts, open, high, low, close, volume, source "
        "FROM market_candles "
        f"WHERE {' AND '.join(clauses)} "
        "ORDER BY ts ASC"
    )
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))
    with market_db_session() as conn:
        cur = conn.execute(sql, tuple(params))
        return [
            {
                "time": int(r["ts"]),
                "open": float(r["open"]),
                "high": float(r["high"]),
                "low": float(r["low"]),
                "close": float(r["close"]),
                "volume": int(r["volume"]),
                "source": r["source"],
            }
            for r in cur.fetchall()
        ]


def record_option_snapshot(
    snapshot: Dict[str, Any],
    min_interval_sec: float = 3.0,
    force: bool = False,
) -> bool:
    """
    Records a real (non-simulated, non-stale) option chain snapshot and ATM+/-10 strike ticks.
    Throttled by min_interval_sec so tight cache reads never duplicate rows.
    """
    global _last_snap_record_ts
    if not _recording_enabled() or not isinstance(snapshot, dict):
        return False
    if snapshot.get("is_simulated") or snapshot.get("is_stale"):
        return False

    try:
        spot = float(snapshot.get("spot") or 0.0)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(spot) or spot <= 0.0:
        return False

    now_ts = time.time()
    atm = int(snapshot.get("atm_strike") or (round(spot / 50.0) * 50))
    strikes_map = snapshot.get("strikes") or {}
    atm_rec = strikes_map.get(atm) or strikes_map.get(str(atm)) or {}
    ce_info = atm_rec.get("CE") or {}
    pe_info = atm_rec.get("PE") or {}

    ce_ltp = float(snapshot.get("ce_ltp") or ce_info.get("lastPrice") or 0.0)
    pe_ltp = float(snapshot.get("pe_ltp") or pe_info.get("lastPrice") or 0.0)
    ce_bid = float(snapshot.get("ce_bid") or ce_info.get("bidprice") or 0.0)
    ce_ask = float(snapshot.get("ce_ask") or ce_info.get("askPrice") or 0.0)
    pe_bid = float(snapshot.get("pe_bid") or pe_info.get("bidprice") or 0.0)
    pe_ask = float(snapshot.get("pe_ask") or pe_info.get("askPrice") or 0.0)
    ce_oi = int(ce_info.get("openInterest") or 0)
    pe_oi = int(pe_info.get("openInterest") or 0)

    try:
        vix = float(snapshot.get("vix") or snapshot.get("ce_iv") or 0.0)
        if not math.isfinite(vix):
            vix = 0.0
    except (TypeError, ValueError):
        vix = 0.0

    with _snap_lock:
        if not force and (now_ts - _last_snap_record_ts) < max(0.0, float(min_interval_sec)):
            return False

        with market_db_session() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO option_snapshots (
                    recorded_at, ts, source, spot, vix, expiry, atm_strike, pcr,
                    call_wall, put_wall, ce_ltp, ce_bid, ce_ask, ce_oi,
                    pe_ltp, pe_bid, pe_ask, pe_oi
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    config.get_now_str_ist(),
                    now_ts,
                    str(snapshot.get("source") or "nse_relay"),
                    round(spot, 2),
                    round(vix, 2),
                    str(snapshot.get("expiry") or ""),
                    atm,
                    float(snapshot.get("pcr") or 1.0),
                    int(snapshot.get("call_wall_resistance") or 0),
                    int(snapshot.get("put_wall_support") or 0),
                    round(ce_ltp, 2),
                    round(ce_bid, 2),
                    round(ce_ask, 2),
                    ce_oi,
                    round(pe_ltp, 2),
                    round(pe_bid, 2),
                    round(pe_ask, 2),
                    pe_oi,
                ),
            )
            snap_id = cur.lastrowid
            tick_rows = []
            for raw_sp, rec in strikes_map.items():
                try:
                    sp = int(raw_sp)
                except (TypeError, ValueError):
                    continue
                if abs(sp - atm) > 500 or not isinstance(rec, dict):
                    continue
                c = rec.get("CE") or {}
                p = rec.get("PE") or {}
                tick_rows.append((
                    snap_id,
                    sp,
                    float(c.get("lastPrice") or 0.0),
                    float(c.get("bidprice") or 0.0),
                    float(c.get("askPrice") or 0.0),
                    int(c.get("openInterest") or 0),
                    int(c.get("oich") or 0),
                    float(c.get("impliedVolatility") or 0.0),
                    int(c.get("volume") or 0),
                    float(p.get("lastPrice") or 0.0),
                    float(p.get("bidprice") or 0.0),
                    float(p.get("askPrice") or 0.0),
                    int(p.get("openInterest") or 0),
                    int(p.get("oich") or 0),
                    float(p.get("impliedVolatility") or 0.0),
                    int(p.get("volume") or 0),
                ))
            if tick_rows:
                cur.executemany(
                    """
                    INSERT OR REPLACE INTO option_strike_ticks (
                        snapshot_id, strike, ce_ltp, ce_bid, ce_ask, ce_oi, ce_oich, ce_iv, ce_volume,
                        pe_ltp, pe_bid, pe_ask, pe_oi, pe_oich, pe_iv, pe_volume
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    tick_rows,
                )
        # Mutate throttle timestamp ONLY after SQLite transaction commits cleanly
        _last_snap_record_ts = now_ts
    return True


def prune_old_market_data(keep_snapshot_days: int = 14, keep_1m_days: int = 365) -> Dict[str, int]:
    """Prunes old option chain ticks/snapshots and ancient 1m bars to keep market_data.db bounded."""
    path = get_market_db_path()
    if not os.path.exists(path):
        return {"deleted_ticks": 0, "deleted_snapshots": 0, "deleted_1m_candles": 0}
    ensure_schema(path)
    now_ts = time.time()
    snap_cutoff = now_ts - max(1, int(keep_snapshot_days)) * 86400.0
    m1_cutoff = int(now_ts - max(1, int(keep_1m_days)) * 86400.0)
    with market_db_session() as conn:
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM option_strike_ticks WHERE snapshot_id IN (SELECT id FROM option_snapshots WHERE ts < ?)",
            (snap_cutoff,),
        )
        del_ticks = cur.rowcount
        cur.execute("DELETE FROM option_snapshots WHERE ts < ?", (snap_cutoff,))
        del_snaps = cur.rowcount
        cur.execute("DELETE FROM market_candles WHERE resolution = '1' AND ts < ?", (m1_cutoff,))
        del_1m = cur.rowcount
    return {
        "deleted_ticks": int(del_ticks or 0),
        "deleted_snapshots": int(del_snaps or 0),
        "deleted_1m_candles": int(del_1m or 0),
    }


def get_recording_stats() -> Dict[str, Any]:
    """Returns database coverage metrics across historical candles and live snapshots."""
    path = get_market_db_path()
    if not os.path.exists(path):
        return {
            "db_exists": False,
            "db_path": path,
            "db_size_mb": 0.0,
            "candles_1m": 0,
            "candles_5m": 0,
            "candles_1d": 0,
            "option_snapshots": 0,
            "option_strike_ticks": 0,
        }

    ensure_schema(path)
    size_mb = round(os.path.getsize(path) / (1024.0 * 1024.0), 2)
    with market_db_session() as conn:
        counts = {}
        for res in ("1", "5", "D"):
            row = conn.execute(
                "SELECT COUNT(*) AS cnt, MIN(ts) AS min_ts, MAX(ts) AS max_ts FROM market_candles WHERE resolution = ?",
                (res,),
            ).fetchone()
            counts[res] = {
                "count": int(row["cnt"] or 0),
                "from": datetime.fromtimestamp(row["min_ts"], config.IST_TIMEZONE).strftime("%Y-%m-%d") if row["min_ts"] else None,
                "to": datetime.fromtimestamp(row["max_ts"], config.IST_TIMEZONE).strftime("%Y-%m-%d") if row["max_ts"] else None,
            }
        snap_cnt = int(conn.execute("SELECT COUNT(*) FROM option_snapshots").fetchone()[0])
        tick_cnt = int(conn.execute("SELECT COUNT(*) FROM option_strike_ticks").fetchone()[0])

    return {
        "db_exists": True,
        "db_path": path,
        "db_size_mb": size_mb,
        "candles_1m": counts["1"]["count"],
        "candles_1m_range": (counts["1"]["from"], counts["1"]["to"]),
        "candles_5m": counts["5"]["count"],
        "candles_5m_range": (counts["5"]["from"], counts["5"]["to"]),
        "candles_1d": counts["D"]["count"],
        "candles_1d_range": (counts["D"]["from"], counts["D"]["to"]),
        "option_snapshots": snap_cnt,
        "option_strike_ticks": tick_cnt,
    }


def export_candles_csv(
    out_path: str,
    symbol: str = "NSE:NIFTY50-INDEX",
    resolution: str = "5",
) -> int:
    """Exports stored candles to BigQuery/cloud-ready CSV."""
    candles = load_candles(symbol=symbol, resolution=resolution, limit=None)
    if not candles:
        return 0
    parent = os.path.dirname(os.path.abspath(out_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(out_path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["ts", "iso_ist", "symbol", "resolution", "open", "high", "low", "close", "volume", "source"])
        for c in candles:
            iso_ist = datetime.fromtimestamp(c["time"], config.IST_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S")
            writer.writerow([
                c["time"], iso_ist, symbol, str(resolution),
                c["open"], c["high"], c["low"], c["close"], c["volume"], c.get("source", "fyers"),
            ])
    return len(candles)


def backfill_fyers_history(
    days_1m: int = 360,
    days_5m: int = 360,
    days_1d: int = 1800,
    symbol: str = "NSE:NIFTY50-INDEX",
    export_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Downloads free Fyers Standard historical candles into market_data.db (and optional CSVs)."""
    import fyers_connector

    if not fyers_connector.is_configured():
        return {"success": False, "error": "Fyers credentials/token missing in environment or DB"}

    saved: Dict[str, int] = {}
    for res, d in (("1", days_1m), ("5", days_5m), ("D", days_1d)):
        if d <= 0:
            saved[res] = 0
            continue
        bars = fyers_connector.fetch_historical_candles(symbol=symbol, resolution=res, days=d, timeout=12.0)
        n = upsert_candles(symbol, res, bars, source="fyers")
        saved[res] = n
        if export_dir and n > 0:
            safe_sym = symbol.replace(":", "_").replace("-", "_")
            export_candles_csv(os.path.join(export_dir, f"{safe_sym}_{res}.csv"), symbol=symbol, resolution=res)

    return {"success": True, "symbol": symbol, "saved": saved, "stats": get_recording_stats()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Iron Bot Market Data Recorder & Fyers Backfill")
    parser.add_argument("--backfill", action="store_true", help="Fetch free Fyers 1m/5m/1D history into market_data.db")
    parser.add_argument("--export-dir", default="", help="Optional directory to write cloud-ready CSV files")
    args = parser.parse_args()
    if args.backfill:
        res = backfill_fyers_history(export_dir=args.export_dir or None)
        print(res)
    else:
        print(get_recording_stats())
