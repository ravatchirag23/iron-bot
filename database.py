"""
Database & Persistent Ledger Module for Iron Bot
Stores all paper trades, audit logs, daily stats, and debounce locks in SQLite.
"""

import json
import logging
import math
import os
import sqlite3
from datetime import datetime, date, timedelta
from typing import Optional, Dict, Any, List
from contextlib import contextmanager
import config

logger = logging.getLogger("IronBot.Database")

def get_db_path() -> str:
    return os.environ.get("IRON_BOT_DB_PATH", os.path.join(os.path.dirname(__file__), "trades.db"))

def get_connection():
    conn = sqlite3.connect(get_db_path(), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 15000;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    return conn

@contextmanager
def db_session():
    """Thread-safe context manager guaranteeing safe commits, rollbacks, and connection closures."""
    conn = get_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def init_db():
    conn = get_connection()
    try:
        cursor = conn.cursor()
        
        # 1. Trades table
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_date TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            signal_type TEXT NOT NULL,       -- BUY_CE or SELL_PE
            symbol TEXT NOT NULL,            -- e.g. NIFTY23800CE
            spot_price REAL NOT NULL,
            entry_price REAL NOT NULL,
            sl_price REAL NOT NULL,
            initial_sl_price REAL,           -- Baseline entry SL before trailing updates
            target_price REAL NOT NULL,
            quantity INTEGER NOT NULL,
            exit_price REAL,
            exit_time TEXT,
            exit_reason TEXT,                -- TARGET_HIT, SL_HIT, TIME_EXIT, TRAILING_SL_HIT
            pnl_points REAL DEFAULT 0.0,
            pnl_rupees REAL DEFAULT 0.0,
            status TEXT NOT NULL,            -- ACTIVE, CLOSED
            is_paper INTEGER DEFAULT 1
        );
        """)

        # 2. Daily summary tracker
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS daily_tracker (
            trade_date TEXT PRIMARY KEY,
            trade_count INTEGER DEFAULT 0,
            total_pnl_rupees REAL DEFAULT 0.0,
            is_locked INTEGER DEFAULT 0,
            lock_reason TEXT
        );
        """)

        # 3. Audit & debounce logs
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            event_type TEXT NOT NULL,
            details TEXT NOT NULL
        );
        """)

        # 4. System config table (dynamic tokens & broker settings)
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS system_config (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """)

        # Safe Schema Migration for Trend Runner (is_runner column)
        try:
            cursor.execute("ALTER TABLE trades ADD COLUMN is_runner INTEGER DEFAULT 0")
        except sqlite3.OperationalError:
            pass # Column already exists

        # Safe Schema Migration for Initial SL Price tracking
        try:
            cursor.execute("ALTER TABLE trades ADD COLUMN initial_sl_price REAL")
        except sqlite3.OperationalError:
            pass # Column already exists

        # Safe Schema Migrations for Option A strategy metadata
        try:
            cursor.execute("ALTER TABLE trades ADD COLUMN strategy TEXT DEFAULT 'UT_BOT'")
        except sqlite3.OperationalError:
            pass
        try:
            cursor.execute("ALTER TABLE trades ADD COLUMN bb_mid_sl REAL")
        except sqlite3.OperationalError:
            pass

        # 5. Isolated Option B (0-DTE Short Straddle) table & daily tracker
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS straddle_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_date TEXT NOT NULL,
            expiry_date TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            spot_entry REAL NOT NULL,
            quantity INTEGER NOT NULL,
            lot_count INTEGER DEFAULT 1,
            ce_strike INTEGER NOT NULL,
            ce_symbol TEXT NOT NULL,
            ce_entry_price REAL NOT NULL,
            ce_sl_price REAL NOT NULL,
            ce_status TEXT NOT NULL,
            ce_exit_price REAL,
            ce_exit_time TEXT,
            ce_exit_reason TEXT,
            ce_pnl_points REAL DEFAULT 0.0,
            ce_pnl_rupees REAL DEFAULT 0.0,
            pe_strike INTEGER NOT NULL,
            pe_symbol TEXT NOT NULL,
            pe_entry_price REAL NOT NULL,
            pe_sl_price REAL NOT NULL,
            pe_status TEXT NOT NULL,
            pe_exit_price REAL,
            pe_exit_time TEXT,
            pe_exit_reason TEXT,
            pe_pnl_points REAL DEFAULT 0.0,
            pe_pnl_rupees REAL DEFAULT 0.0,
            total_pnl_rupees REAL DEFAULT 0.0,
            status TEXT NOT NULL,
            is_paper INTEGER DEFAULT 1
        );
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS straddle_daily_tracker (
            trade_date TEXT PRIMARY KEY,
            trade_count INTEGER DEFAULT 0,
            total_pnl_rupees REAL DEFAULT 0.0,
            is_locked INTEGER DEFAULT 0,
            lock_reason TEXT
        );
        """)
        
        # High-Performance Indexes for 0ms Active Trade & Ledger Query Execution
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_trades_date ON trades(trade_date);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_audit_event_type_id ON audit_logs(event_type, id DESC);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_straddle_status ON straddle_trades(status);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_straddle_date ON straddle_trades(trade_date);")
        try:
            cursor.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_one_active_trade ON trades(status) WHERE status = 'ACTIVE';"
            )
        except sqlite3.IntegrityError as e:
            logger.critical(f"CRITICAL: Cannot enforce idx_one_active_trade due to existing duplicate ACTIVE rows in DB: {e}")
        try:
            cursor.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_one_active_straddle ON straddle_trades(status) WHERE status = 'ACTIVE';"
            )
        except sqlite3.IntegrityError as e:
            logger.critical(f"CRITICAL: Cannot enforce idx_one_active_straddle due to existing duplicate ACTIVE rows in DB: {e}")
        
        conn.commit()
    finally:
        conn.close()


def prune_old_audit_logs(keep_days: int = 30) -> int:
    """Prunes audit_logs older than keep_days IST to keep DB size bounded."""
    cutoff = (config.get_now_ist() - timedelta(days=max(1, int(keep_days)))).strftime("%Y-%m-%d 00:00:00")
    with db_session() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM audit_logs WHERE timestamp < ?", (cutoff,))
        return cursor.rowcount

def log_event(event_type: str, details: str):
    with db_session() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO audit_logs (timestamp, event_type, details) VALUES (?, ?, ?)",
            (config.get_now_str_ist(), event_type, details)
        )

def is_duplicate_alert(signal_type: str, debounce_seconds: int = 60) -> bool:
    """Check if same signal arrived within debounce window to prevent duplicate executions."""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT timestamp FROM audit_logs 
            WHERE event_type IN (?, ?) 
            ORDER BY id DESC LIMIT 1
        """, (f"SIGNAL_ACCEPTED_{signal_type}", f"SIGNAL_RECEIVED_{signal_type}"))
        row = cursor.fetchone()
        if not row:
            return False
            
        last_time = datetime.strptime(row["timestamp"], "%Y-%m-%d %H:%M:%S")
        now_naive = config.get_now_ist().replace(tzinfo=None)
        elapsed = (now_naive - last_time).total_seconds()
        return elapsed < debounce_seconds
    finally:
        conn.close()

def get_today_stats(today_str: Optional[str] = None) -> Dict[str, Any]:
    if not today_str:
        today_str = config.get_today_ist()
        
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM daily_tracker WHERE trade_date = ?", (today_str,))
        row = cursor.fetchone()
        
        if not row:
            cursor.execute("INSERT OR IGNORE INTO daily_tracker (trade_date, trade_count, total_pnl_rupees, is_locked) VALUES (?, 0, 0.0, 0)", (today_str,))
            conn.commit()
            stats = {"trade_date": today_str, "trade_count": 0, "total_pnl_rupees": 0.0, "is_locked": 0, "lock_reason": ""}
        else:
            stats = dict(row)
            stats["trade_count"] = stats.get("trade_count") or 0
            stats["total_pnl_rupees"] = stats.get("total_pnl_rupees") or 0.0
            stats["is_locked"] = stats.get("is_locked") or 0
        return stats
    finally:
        conn.close()

def record_trade_entry(trade_data: Dict[str, Any]) -> int:
    today_str = config.get_today_ist()
    now_str = config.get_now_str_ist()
    
    is_runner = 1 if trade_data.get("is_runner", False) else 0
    initial_sl = float(trade_data.get("initial_sl_price") or trade_data["sl_price"])
    strategy = str(trade_data.get("strategy") or "UT_BOT")
    bb_mid_sl = trade_data.get("bb_mid_sl")
    bb_mid_sl_val = float(bb_mid_sl) if bb_mid_sl is not None else None

    with db_session() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO trades (
                trade_date, timestamp, signal_type, symbol, spot_price,
                entry_price, sl_price, initial_sl_price, target_price, quantity, status, is_paper, is_runner,
                strategy, bb_mid_sl
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', 1, ?, ?, ?)
        """, (
            today_str, now_str, trade_data["signal_type"], trade_data["symbol"],
            trade_data["spot_price"], trade_data["entry_price"], trade_data["sl_price"],
            initial_sl, trade_data["target_price"], trade_data["quantity"], is_runner,
            strategy, bb_mid_sl_val
        ))
        
        trade_id = cursor.lastrowid
        
        # Increment daily count
        cursor.execute("""
            INSERT INTO daily_tracker (trade_date, trade_count, total_pnl_rupees, is_locked)
            VALUES (?, 1, 0.0, 0)
            ON CONFLICT(trade_date) DO UPDATE SET trade_count = trade_count + 1
        """, (today_str,))
    
    log_event(f"TRADE_ENTERED_{trade_data['signal_type']}", f"Trade #{trade_id} on {trade_data['symbol']} @ {trade_data['entry_price']}")
    return trade_id

def record_trade_exit(trade_id: int, exit_price: float, exit_reason: str, pnl_points: float, pnl_rupees: float):
    now_str = config.get_now_str_ist()
    today_str = config.get_today_ist()
    
    with db_session() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT trade_date FROM trades WHERE id = ?", (trade_id,))
        row = cursor.fetchone()
        tracker_date = (row["trade_date"] if row and row["trade_date"] else today_str)

        cursor.execute("""
            UPDATE trades SET
                exit_price = ?,
                exit_time = ?,
                exit_reason = ?,
                pnl_points = ?,
                pnl_rupees = ?,
                status = 'CLOSED'
            WHERE id = ?
        """, (exit_price, now_str, exit_reason, pnl_points, pnl_rupees, trade_id))
        
        # Ensure tracker row exists for trade's own trade_date and update daily total PnL
        cursor.execute(
            "INSERT OR IGNORE INTO daily_tracker (trade_date) VALUES (?)",
            (tracker_date,)
        )
        cursor.execute("""
            UPDATE daily_tracker SET
                total_pnl_rupees = total_pnl_rupees + ?
            WHERE trade_date = ?
        """, (pnl_rupees, tracker_date))
    
    log_event("TRADE_EXITED", f"Trade #{trade_id} closed @ {exit_price} | PnL: {pnl_points:.1f} pts (₹{pnl_rupees:.2f}) | Reason: {exit_reason}")

def lock_system_today(reason: str):
    today_str = config.get_today_ist()
    with db_session() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR IGNORE INTO daily_tracker (trade_date) VALUES (?)",
            (today_str,)
        )
        cursor.execute("""
            UPDATE daily_tracker SET is_locked = 1, lock_reason = ? WHERE trade_date = ?
        """, (reason, today_str))
    log_event("SYSTEM_LOCKED", f"System locked for {today_str}: {reason}")

def unlock_system_today(today_str: Optional[str] = None):
    """Clears the daily lock on daily_tracker for today."""
    if not today_str:
        today_str = config.get_today_ist()
    with db_session() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE daily_tracker SET is_locked = 0, lock_reason = NULL WHERE trade_date = ?
        """, (today_str,))
    log_event("SYSTEM_UNLOCKED", f"System unlocked for {today_str}")

def set_today_trade_limit(limit: int, target_date: Optional[str] = None):
    """Sets a date-specific trade limit override (for today only) and unlocks system."""
    if not target_date:
        target_date = config.get_today_ist()
    set_config("max_trades_override_date", target_date)
    set_config("max_trades_override_value", str(limit))
    unlock_system_today(target_date)
    log_event("TRADE_LIMIT_OVERRIDE", f"Trade limit set to {limit} for {target_date}")

def set_today_loss_limit(limit: float, target_date: Optional[str] = None):
    """Sets a date-specific loss limit override (for today only) and unlocks system."""
    if not target_date:
        target_date = config.get_today_ist()
    set_config("max_loss_override_date", target_date)
    set_config("max_loss_override_value", str(limit))
    unlock_system_today(target_date)
    log_event("LOSS_LIMIT_OVERRIDE", f"Daily loss limit set to ₹{limit} for {target_date}")

def set_max_sl_points(points: Optional[float]):
    """Sets a per-trade SL points override (e.g. 10.0 or 12.0 pts to reduce per-trade loss)."""
    val = str(points) if points is not None else None
    set_config("max_sl_points_override", val)
    log_event("SL_CAP_OVERRIDE", f"Per-trade Micro-SL point ceiling set to {points} pts")

def set_universal_trailing(enabled: bool):
    """Enables or disables universal trailing promotion on all trades."""
    set_config("enable_universal_trailing", "1" if enabled else "0")
    log_event("UNIVERSAL_TRAILING", f"Universal trailing set to {enabled}")

def get_active_trade() -> Optional[Dict[str, Any]]:
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM trades WHERE status = 'ACTIVE' ORDER BY id DESC LIMIT 1")
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()

def get_all_trades(limit: int = 20) -> List[Dict[str, Any]]:
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,))
        rows = cursor.fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()

def get_config(key: str, default: Optional[str] = None) -> Optional[str]:
    """Retrieves dynamic config value from system_config."""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM system_config WHERE key = ?", (key,))
        row = cursor.fetchone()
        return row["value"] if row else default
    finally:
        conn.close()

def set_config(key: str, value: Optional[str]):
    """Saves, updates, or deletes dynamic config value in system_config."""
    if value is None:
        with db_session() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM system_config WHERE key = ?", (key,))
        log_event("CONFIG_DELETED", f"Key '{key}' deleted from dynamic config")
        return

    now_str = config.get_now_str_ist()
    with db_session() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO system_config (key, value, updated_at) 
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """, (key, str(value), now_str))
    log_event("CONFIG_UPDATED", f"Key '{key}' updated dynamically")

def reset_daily_limits(today_str: Optional[str] = None):
    """Clears daily_tracker and closes any active trades for clean testing."""
    if not today_str:
        today_str = config.get_today_ist()
    with db_session() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM daily_tracker WHERE trade_date = ?", (today_str,))
        cursor.execute("UPDATE trades SET status = 'CLOSED' WHERE status = 'ACTIVE'")
        cursor.execute("DELETE FROM system_config WHERE key IN ('max_trades_override_date', 'max_trades_override_value', 'max_loss_override_date', 'max_loss_override_value', 'max_sl_points_override', 'enable_universal_trailing')")
        cursor.execute("DELETE FROM audit_logs WHERE substr(timestamp, 1, 10) = ?", (today_str[:10],))

def get_wallet_stats() -> Dict[str, Any]:
    """
    Computes strict ₹50,000 INR Wallet & 30-Day Campaign Performance Metrics.
    Tracks starting seed capital, current equity, available margin, ROI %, and circuit breakers.
    """
    start_date_str = get_config("campaign_start_date", getattr(config, "CAMPAIGN_START_DATE", "2026-11-25"))
    initial_capital = float(get_config("initial_wallet_capital", str(getattr(config, "INITIAL_WALLET_CAPITAL", 100000.0))))
    duration_days = int(getattr(config, "CAMPAIGN_DURATION_DAYS", 30))
    target_roi_pct = float(getattr(config, "TARGET_ROI_PCT", 20.0))
    preservation_floor = float(get_config("preservation_floor", str(round(initial_capital * 0.70, 2))))
    
    # Calculate Day N of 30
    try:
        start_date = datetime.strptime(start_date_str, "%Y-%m-%d").date()
    except Exception:
        start_date = config.get_now_ist().date()
        start_date_str = start_date.strftime("%Y-%m-%d")

    today_date = config.get_now_ist().date()
    days_elapsed = (today_date - start_date).days + 1
    day_number = max(1, min(days_elapsed, duration_days))
    days_remaining = max(0, duration_days - day_number + 1)
    
    conn = get_connection()
    cursor = conn.cursor()
    
    try:
        # 1. Closed trades within current campaign window (trade_date >= start_date)
        # Exclude dummy test dates (e.g. 2026-11-96/97/98 from unit tests)
        cursor.execute("""
            SELECT 
                COUNT(*),
                COALESCE(SUM(pnl_rupees), 0.0),
                COALESCE(SUM(pnl_points), 0.0),
                COALESCE(MAX(pnl_rupees), 0.0),
                COALESCE(MIN(pnl_rupees), 0.0)
            FROM trades 
            WHERE status = 'CLOSED' 
              AND trade_date >= ?
              AND trade_date NOT LIKE '%-9_'
        """, (start_date_str,))
        agg = cursor.fetchone()
        
        trade_count = agg[0] or 0
        realized_pnl = round(float(agg[1]), 2)
        realized_points = round(float(agg[2]), 1)
        best_trade = round(float(agg[3]), 2)
        worst_trade = round(float(agg[4]), 2)
        
        # 2. Win / Loss stats for campaign
        cursor.execute("""
            SELECT 
                COUNT(CASE WHEN pnl_rupees > 0 THEN 1 END),
                COUNT(CASE WHEN pnl_rupees < 0 THEN 1 END)
            FROM trades 
            WHERE status = 'CLOSED' 
              AND trade_date >= ?
              AND trade_date NOT LIKE '%-9_'
        """, (start_date_str,))
        w_row = cursor.fetchone()
        wins = w_row[0] or 0
        losses = w_row[1] or 0
        win_rate = round((wins / trade_count * 100.0), 1) if trade_count > 0 else 0.0
        
        # 3. Active trade margin lock
        cursor.execute("SELECT * FROM trades WHERE status = 'ACTIVE' ORDER BY id DESC LIMIT 1")
        active = cursor.fetchone()
        margin_used = 0.0
        active_trade_info = None
        if active:
            active_trade_info = dict(active)
            entry_px = float(active_trade_info.get("entry_price", 0.0))
            q = int(active_trade_info.get("quantity", config.DEFAULT_LOT_SIZE))
            margin_used = round(entry_px * q, 2)
    finally:
        conn.close()  # BUG-11 fix: always close even on exception
    
    safe_initial_capital = initial_capital if initial_capital > 0 else 100000.0
    safe_duration_days = max(1, duration_days)
    
    current_balance = round(initial_capital + realized_pnl, 2)
    available_margin = max(0.0, round(current_balance - margin_used, 2))
    roi_pct = round((realized_pnl / safe_initial_capital) * 100.0, 2)
    
    target_profit = round(safe_initial_capital * (target_roi_pct / 100.0), 2)
    target_balance = round(safe_initial_capital + target_profit, 2)
    progress_to_target = 0.0
    if target_profit > 0 and realized_pnl > 0:
        progress_to_target = min(100.0, round((realized_pnl / target_profit) * 100.0, 1))

    is_preservation_triggered = current_balance <= preservation_floor
    max_safe_drawdown = round(current_balance - preservation_floor, 2)
    
    # Timeline percentage (e.g. Day 1 of 30 = 3.3%)
    timeline_pct = min(100, max(0, int((day_number / safe_duration_days) * 100)))
    alloc_per_lot = float(getattr(config, "SQUEEZE_ALLOCATION_PER_LOT", 50000.0))
    enable_comp = bool(getattr(config, "SQUEEZE_ENABLE_YEARLY_COMPOUNDING", True))
    comp_a = get_compounded_lots(
        "option_a",
        current_balance,
        alloc_per_lot,
        enable_compounding=enable_comp,
    )

    return {
        "campaign_name": "30-Day ₹1 Lakh Alpha Campaign",
        "start_date": start_date_str,
        "day_number": day_number,
        "total_days": duration_days,
        "days_remaining": days_remaining,
        "timeline_pct": timeline_pct,
        "initial_capital": initial_capital,
        "current_balance": current_balance,
        "realized_pnl": realized_pnl,
        "realized_points": realized_points,
        "roi_pct": roi_pct,
        "margin_used": margin_used,
        "available_margin": available_margin,
        "trade_count": trade_count,
        "wins": wins,
        "losses": losses,
        "win_rate": win_rate,
        "best_trade": best_trade,
        "worst_trade": worst_trade,
        "target_roi_pct": target_roi_pct,
        "target_profit": target_profit,
        "target_balance": target_balance,
        "progress_to_target": progress_to_target,
        "preservation_floor": preservation_floor,
        "max_safe_drawdown": max_safe_drawdown,
        "is_preservation_triggered": is_preservation_triggered,
        "compounded_lots": comp_a["lots"],
        "compounding_year": comp_a["year"],
        "compounding_basis": comp_a["equity_basis"],
    }

def init_campaign_wallet(initial_capital: float = 100000.0, start_date: Optional[str] = None):
    """Initializes or resets the 30-Day Campaign starting ledger."""
    if not start_date:
        start_date = config.get_today_ist()
    now_str = config.get_now_str_ist()
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        for k, v in (
            ("initial_wallet_capital", str(float(initial_capital))),
            ("campaign_start_date", start_date),
            ("preservation_floor", str(round(float(initial_capital) * 0.70, 2))),
        ):
            cur.execute(
                "INSERT INTO system_config (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (k, v, now_str),
            )
        cur.execute("DELETE FROM system_config WHERE key IN ('comp_option_a_state', 'comp_option_a_year', 'comp_option_a_equity_basis')")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    log_event("CAMPAIGN_INITIALIZED", f"30-Day Campaign started on {start_date} with ₹{initial_capital:,.2f} wallet cap")


def get_compounded_lots(
    sleeve: str,
    current_equity: float,
    alloc_per_lot: float,
    now_ist: Optional[datetime] = None,
    enable_compounding: bool = True,
) -> Dict[str, Any]:
    """
    Computes yearly step-up compounded lot count for a sleeve atomically in SQLite.
    Locks the Jan-1 equity basis per calendar year inside one JSON row in system_config
    so concurrent UI polling and order entry never observe torn year/basis updates.
    """
    now_dt = now_ist or config.get_now_ist()
    cur_year = str(now_dt.year)
    safe_alloc = max(1.0, float(alloc_per_lot or 50000.0))
    try:
        eq_val = float(current_equity)
    except (TypeError, ValueError):
        eq_val = safe_alloc
    if not math.isfinite(eq_val) or eq_val <= 0.0:
        eq_val = safe_alloc

    if not enable_compounding:
        return {"year": cur_year, "equity_basis": round(eq_val, 2), "lots": 1}

    state_key = f"comp_{sleeve}_state"
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    equity_basis = round(eq_val, 2)

    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        cur.execute("SELECT value FROM system_config WHERE key = ?", (state_key,))
        row = cur.fetchone()
        parsed: Dict[str, Any] = {}
        if row and row["value"]:
            try:
                loaded = json.loads(row["value"])
                if isinstance(loaded, dict):
                    parsed = loaded
            except Exception:
                parsed = {}

        stored_year = str(parsed.get("year") or "")
        raw_basis = parsed.get("equity_basis")
        try:
            stored_basis = float(raw_basis) if raw_basis is not None else float("nan")
        except (TypeError, ValueError):
            stored_basis = float("nan")

        if stored_year != cur_year or not math.isfinite(stored_basis) or stored_basis <= 0.0:
            equity_basis = round(eq_val, 2)
            payload = json.dumps({"year": cur_year, "equity_basis": equity_basis})
            cur.execute(
                "INSERT INTO system_config (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (state_key, payload, now_str),
            )
        else:
            equity_basis = stored_basis
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    lots = max(1, int(equity_basis // safe_alloc))
    return {"year": cur_year, "equity_basis": equity_basis, "lots": lots}


def record_straddle_entry(data: dict) -> int:
    """Atomically inserts a new 0-DTE straddle trade. Returns -1 if active or already traded today."""
    now_str = data.get("timestamp") or config.get_now_str_ist()
    today_str = data.get("trade_date") or config.get_today_ist()
    expiry_str = str(data.get("expiry_date") or today_str)
    qty = int(data["quantity"])
    lots = int(data.get("lot_count") or max(1, qty // max(1, config.DEFAULT_LOT_SIZE)))

    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        cursor.execute("SELECT id FROM straddle_trades WHERE status = 'ACTIVE' LIMIT 1")
        if cursor.fetchone() is not None:
            conn.rollback()
            return -1
        cursor.execute(
            "SELECT id FROM straddle_trades WHERE trade_date = ? AND trade_date NOT LIKE '%-9_' LIMIT 1",
            (today_str,),
        )
        if cursor.fetchone() is not None:
            conn.rollback()
            return -1

        cursor.execute("""
            INSERT INTO straddle_trades (
                trade_date, expiry_date, timestamp, spot_entry, quantity, lot_count,
                ce_strike, ce_symbol, ce_entry_price, ce_sl_price, ce_status,
                pe_strike, pe_symbol, pe_entry_price, pe_sl_price, pe_status,
                total_pnl_rupees, status, is_paper
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?, ?, 'ACTIVE', 0.0, 'ACTIVE', 1)
        """, (
            today_str, expiry_str, now_str, float(data["spot_entry"]), qty, lots,
            int(data["ce_strike"]), str(data["ce_symbol"]), float(data["ce_entry_price"]), float(data["ce_sl_price"]),
            int(data["pe_strike"]), str(data["pe_symbol"]), float(data["pe_entry_price"]), float(data["pe_sl_price"]),
        ))
        sid = cursor.lastrowid
        cursor.execute("""
            INSERT INTO straddle_daily_tracker (trade_date, trade_count, total_pnl_rupees, is_locked)
            VALUES (?, 1, 0.0, 0)
            ON CONFLICT(trade_date) DO UPDATE SET trade_count = trade_count + 1
        """, (today_str,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    log_event(
        "STRADDLE_ENTERED",
        f"Straddle #{sid} on {data['ce_symbol']}@{data['ce_entry_price']} + {data['pe_symbol']}@{data['pe_entry_price']} ({lots} lot / {qty} qty)",
    )
    return sid


def record_straddle_leg_exit(
    straddle_id: int,
    leg: str,
    exit_price: float,
    exit_reason: str,
    pnl_points: float,
    pnl_rupees: float,
    exit_time: Optional[str] = None,
) -> Optional[dict]:
    """Closes either 'CE' or 'PE' leg of an active straddle; closes parent row when both legs exit."""
    leg_upper = leg.strip().upper()
    if leg_upper not in ("CE", "PE"):
        raise ValueError(f"Invalid straddle leg: {leg}")
    now_str = exit_time or config.get_now_str_ist()

    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        cursor.execute("SELECT * FROM straddle_trades WHERE id = ?", (straddle_id,))
        row = cursor.fetchone()
        if not row:
            conn.rollback()
            return None
        rec = dict(row)
        prefix = "ce" if leg_upper == "CE" else "pe"
        if rec.get(f"{prefix}_status") == "CLOSED":
            conn.commit()
            return rec

        other_prefix = "pe" if leg_upper == "CE" else "ce"
        other_closed = rec.get(f"{other_prefix}_status") == "CLOSED"
        other_pnl = float(rec.get(f"{other_prefix}_pnl_rupees") or 0.0) if other_closed else 0.0
        total_pnl = round(float(pnl_rupees) + other_pnl, 2)
        new_parent_status = "CLOSED" if other_closed else "ACTIVE"

        cursor.execute(f"""
            UPDATE straddle_trades SET
                {prefix}_status = 'CLOSED',
                {prefix}_exit_price = ?,
                {prefix}_exit_time = ?,
                {prefix}_exit_reason = ?,
                {prefix}_pnl_points = ?,
                {prefix}_pnl_rupees = ?,
                total_pnl_rupees = ?,
                status = ?
            WHERE id = ?
        """, (
            round(float(exit_price), 2),
            now_str,
            exit_reason,
            round(float(pnl_points), 2),
            round(float(pnl_rupees), 2),
            total_pnl,
            new_parent_status,
            straddle_id,
        ))

        tracker_date = rec.get("trade_date") or config.get_today_ist()
        cursor.execute("INSERT OR IGNORE INTO straddle_daily_tracker (trade_date) VALUES (?)", (tracker_date,))
        cursor.execute(
            "UPDATE straddle_daily_tracker SET total_pnl_rupees = total_pnl_rupees + ? WHERE trade_date = ?",
            (round(float(pnl_rupees), 2), tracker_date),
        )
        conn.commit()

        cursor.execute("SELECT * FROM straddle_trades WHERE id = ?", (straddle_id,))
        updated = dict(cursor.fetchone())
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    log_event(
        f"STRADDLE_{leg_upper}_CLOSED",
        f"Straddle #{straddle_id} {leg_upper} closed @ {exit_price:.2f} | {pnl_points:+.1f} pts (₹{pnl_rupees:+.2f}) | {exit_reason}",
    )
    return updated


def get_active_straddle() -> Optional[dict]:
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM straddle_trades WHERE status = 'ACTIVE' ORDER BY id DESC LIMIT 1")
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_all_straddles(limit: int = 50) -> list:
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM straddle_trades ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()


def get_straddle_today_stats(today_str: Optional[str] = None) -> dict:
    if not today_str:
        today_str = config.get_today_ist()
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM straddle_daily_tracker WHERE trade_date = ?", (today_str,))
        row = cursor.fetchone()
        if not row:
            return {"trade_date": today_str, "trade_count": 0, "total_pnl_rupees": 0.0, "is_locked": 0, "lock_reason": ""}
        return dict(row)
    finally:
        conn.close()


def get_straddle_wallet_stats(now_ist: Optional[datetime] = None) -> dict:
    """Returns Option B (0-DTE Short Straddle) ₹2L isolated virtual ledger metrics & yearly lot tier."""
    init_cap = float(get_config("straddle_initial_capital") or getattr(config, "STRADDLE_INITIAL_CAPITAL", 200000.0))
    start_date_str = get_config("straddle_start_date") or ""
    alloc_per_lot = float(getattr(config, "STRADDLE_ALLOCATION_PER_LOT", 200000.0))
    enable_comp = bool(getattr(config, "STRADDLE_ENABLE_YEARLY_COMPOUNDING", True))

    conn = get_connection()
    try:
        cursor = conn.cursor()
        date_filter = "AND trade_date >= ?" if start_date_str else ""
        params = (start_date_str,) if start_date_str else ()
        cursor.execute(f"""
            SELECT
                COUNT(*),
                COALESCE(SUM(total_pnl_rupees), 0.0),
                COUNT(CASE WHEN total_pnl_rupees > 0 THEN 1 END),
                COUNT(CASE WHEN total_pnl_rupees <= 0 THEN 1 END),
                COALESCE(SUM(CASE WHEN total_pnl_rupees > 0 THEN total_pnl_rupees ELSE 0.0 END), 0.0),
                COALESCE(ABS(SUM(CASE WHEN total_pnl_rupees < 0 THEN total_pnl_rupees ELSE 0.0 END)), 0.0)
            FROM straddle_trades
            WHERE status = 'CLOSED'
              AND trade_date NOT LIKE '%-9_'
              {date_filter}
        """, params)
        row = cursor.fetchone()
        total_trades = int(row[0] or 0)
        realized_pnl = round(float(row[1] or 0.0), 2)
        wins = int(row[2] or 0)
        losses = int(row[3] or 0)
        gross_win = float(row[4] or 0.0)
        gross_loss = float(row[5] or 0.0)
        active = None
        cursor.execute("SELECT * FROM straddle_trades WHERE status = 'ACTIVE' ORDER BY id DESC LIMIT 1")
        arow = cursor.fetchone()
        if arow:
            active = dict(arow)
    finally:
        conn.close()

    current_balance = round(init_cap + realized_pnl, 2)
    roi_pct = round((realized_pnl / init_cap) * 100.0, 2) if init_cap > 0 else 0.0
    win_rate = round((wins / total_trades) * 100.0, 1) if total_trades > 0 else 0.0
    profit_factor = round(gross_win / gross_loss, 2) if gross_loss > 0 else (2.0 if gross_win > 0 else 1.0)
    comp = get_compounded_lots(
        "option_b",
        current_balance,
        alloc_per_lot,
        now_ist=now_ist,
        enable_compounding=enable_comp,
    )
    active_margin = round(alloc_per_lot * int(active.get("lot_count") or 1), 2) if active else 0.0

    return {
        "sleeve_name": "Option B — 0-DTE Auto-Straddle (09:25 IST)",
        "initial_capital": init_cap,
        "current_balance": current_balance,
        "realized_pnl": realized_pnl,
        "roi_pct": roi_pct,
        "total_trades": total_trades,
        "wins": wins,
        "losses": losses,
        "win_rate": win_rate,
        "profit_factor": profit_factor,
        "compounded_lots": comp["lots"],
        "compounding_year": comp["year"],
        "compounding_basis": comp["equity_basis"],
        "margin_used": active_margin,
        "available_margin": max(0.0, round(current_balance - active_margin, 2)),
    }


def reset_straddle_wallet(initial_capital: float = 200000.0, start_date: Optional[str] = None):
    """Clears today's straddle rows, isolates history via straddle_start_date, and resets compounding."""
    today_str = config.get_today_ist()
    effective_start = start_date or today_str
    now_str = config.get_now_str_ist()
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        cursor.execute("DELETE FROM straddle_trades WHERE trade_date = ?", (today_str,))
        cursor.execute("UPDATE straddle_trades SET status = 'CLOSED' WHERE status = 'ACTIVE'")
        cursor.execute("DELETE FROM straddle_daily_tracker WHERE trade_date = ?", (today_str,))
        for k, v in (
            ("straddle_initial_capital", str(float(initial_capital))),
            ("straddle_start_date", effective_start),
        ):
            cursor.execute(
                "INSERT INTO system_config (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (k, v, now_str),
            )
        cursor.execute("DELETE FROM system_config WHERE key IN ('comp_option_b_state', 'comp_option_b_year', 'comp_option_b_equity_basis')")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    log_event("STRADDLE_WALLET_RESET", f"Option B 0-DTE Straddle wallet reset on {today_str} (₹{initial_capital:,.2f})")

# Initialize tables when module is imported
init_db()
