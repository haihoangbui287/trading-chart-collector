"""SQLite-backed order journal store with live PnL evaluation and performance stats."""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from src.config import ROOT_DIR
from src.models import (
    ActiveOrderStatus,
    AssetPerformanceRow,
    ClosedTradeSummary,
    StrategyPerformanceRow,
    TimeframePerformanceRow,
    TradingPerformanceSummary,
)
from src.sheets.formatter import _parse_sheet_datetime, _parse_sheet_number

DEFAULT_DB_PATH = ROOT_DIR / "data" / "orders.db"

VALID_STATUSES = {"Đang mở", "Chờ khớp", "Chốt lời", "Cắt lỗ", "Đóng tay", "Đã hủy"}

CORE_STRATEGIES: tuple[str, ...] = (
    "SFP",
    "PULLBACK",
    "VCP",
    "MEAN_REV",
    "ORDERFLOW",
    "TREND_EMA_1D",
    "DONCHIAN_1D",
)
CORE_FIVE_STRATEGIES: tuple[str, ...] = CORE_STRATEGIES

STRATEGY_LABELS: dict[str, str] = {
    "SFP": "1. Quét thanh khoản (SFP)",
    "PULLBACK": "2. Trend Pullback hợp lưu",
    "VCP": "3. Nén biến động (VCP/Squeeze)",
    "MEAN_REV": "4. Mean Reversion + Phân kỳ",
    "ORDERFLOW": "5. Phái sinh quá tải (Orderflow)",
    "TREND_EMA_1D": "6. Trend EMA20/50 1D (Chủ lực)",
    "DONCHIAN_1D": "7. Turtle Donchian 20D/10D (1D)",
    "MULTI_TF_4H": "Lệnh cũ (Khung 4H)",
    "SHORT_15M_1H": "Lệnh cũ (Khung ngắn 15p-1H)",
    "MANUAL": "Thủ công (Ngoài 7 PP)",
}

CORE_TIMEFRAME_GROUPS: tuple[str, ...] = ("SHORT", "4H", "1D", "1W", "1M")

TIMEFRAME_GROUP_LABELS: dict[str, str] = {
    "SHORT": "Khung ngắn (15p-30p-1H)",
    "4H": "Khung 4H",
    "1D": "Khung Ngày (1D)",
    "1W": "Khung Tuần (1W)",
    "1M": "Khung Tháng (1M)",
}


def normalize_timeframe_group(raw_tf: str | None) -> str:
    """Group any timeframe label into SHORT (15p-1H), 4H, 1D, 1W, or 1M."""
    s = str(raw_tf or "").strip().upper()
    if any(k in s for k in ("15M", "30M", "1H", "15P", "30P", "KHUNG NGẮN", "NGẮN")):
        return "SHORT"
    if "4H" in s:
        return "4H"
    if "1D" in s or "NGÀY" in s or "DAILY" in s:
        return "1D"
    if "1W" in s or "TUẦN" in s or "WEEK" in s:
        return "1W"
    if "1M" in s or "THÁNG" in s or "MONTH" in s:
        return "1M"
    return "4H"


def normalize_strategy_code(raw: str | None, direction: str = "", note: str = "", is_auto: bool = False) -> str:
    code = str(raw or "").strip().upper()
    if code in STRATEGY_LABELS:
        return code
    blob = f"{direction} {note}".upper()
    for k in CORE_STRATEGIES:
        if f"[{k}]" in blob or f" {k} " in blob:
            return k
    if "15P-1H" in blob or "KHUNG NGẮN" in blob:
        return "SHORT_15M_1H"
    if is_auto or "AUTO-BOT" in blob or "SCOUT" in blob:
        return "MULTI_TF_4H"
    return "MANUAL"


class OrdersStore:
    """Thread-safe SQLite store for personal trading orders (compatible with Nhat ky Lenh)."""

    def __init__(self, db_path: Path | None = None, timezone_name: str = "Asia/Bangkok") -> None:
        self.db_path = db_path or DEFAULT_DB_PATH
        self.timezone_name = timezone_name
        self._lock = threading.Lock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_time TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    status TEXT NOT NULL,
                    entry REAL NOT NULL,
                    sl REAL NOT NULL,
                    tp1 REAL,
                    tp2 REAL,
                    capital_usd REAL,
                    exit_price REAL,
                    pnl_usd REAL,
                    note TEXT DEFAULT '',
                    sheet_row_num INTEGER,
                    tp1_hit INTEGER DEFAULT 0,
                    realized_partial_pnl REAL DEFAULT 0.0,
                    is_auto INTEGER DEFAULT 0,
                    strategy TEXT DEFAULT 'MANUAL'
                )
                """
            )
            existing_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(orders)").fetchall()
            }
            for col_name, col_def in (
                ("tp1_hit", "INTEGER DEFAULT 0"),
                ("realized_partial_pnl", "REAL DEFAULT 0.0"),
                ("is_auto", "INTEGER DEFAULT 0"),
                ("strategy", "TEXT DEFAULT 'MANUAL'"),
            ):
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE orders ADD COLUMN {col_name} {col_def}")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS execution_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_time TEXT NOT NULL,
                    order_id INTEGER NOT NULL,
                    symbol TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    price REAL NOT NULL,
                    pnl_usd REAL,
                    detail TEXT NOT NULL
                )
                """
            )
            defaults = {
                "auto_execute": os.getenv("BOT_AUTO_EXECUTE", "1"),
                "auto_signal_bot": os.getenv("BOT_AUTO_SIGNAL", "0"),
                "auto_short_bot": os.getenv("BOT_AUTO_SHORT", "0"),
                "auto_five_strategies": os.getenv("BOT_AUTO_FIVE_STRATEGIES", "1"),
                "auto_trail_pending": os.getenv("BOT_AUTO_TRAIL", "1"),
                "auto_soft_sl": os.getenv("BOT_AUTO_SOFT_SL", "1"),
                "circuit_breaker_reset_at": "",
                "yearend_2026_sent": "",
                "max_open_positions": os.getenv("BOT_MAX_POSITIONS", "10"),
            }
            for k, v in defaults.items():
                conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))
            conn.commit()

    def get_settings(self) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
            raw = {r["key"]: r["value"] for r in rows}
        return {
            "auto_execute": raw.get("auto_execute", "1") == "1",
            "auto_signal_bot": raw.get("auto_signal_bot", "0") == "1",
            "auto_short_bot": raw.get("auto_short_bot", "0") == "1",
            "auto_five_strategies": raw.get("auto_five_strategies", "1") == "1",
            "auto_trail_pending": raw.get("auto_trail_pending", "1") == "1",
            "auto_soft_sl": raw.get("auto_soft_sl", "1") == "1",
            "circuit_breaker_reset_at": str(raw.get("circuit_breaker_reset_at", "") or ""),
            "yearend_2026_sent": str(raw.get("yearend_2026_sent", "") or ""),
            "max_open_positions": int(raw.get("max_open_positions", "10")),
        }

    def update_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            for bool_key in (
                "auto_execute",
                "auto_signal_bot",
                "auto_short_bot",
                "auto_five_strategies",
                "auto_trail_pending",
                "auto_soft_sl",
            ):
                if bool_key in updates:
                    conn.execute(
                        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                        (bool_key, "1" if bool(updates[bool_key]) else "0"),
                    )
            for str_key in ("circuit_breaker_reset_at", "yearend_2026_sent"):
                if str_key in updates:
                    conn.execute(
                        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                        (str_key, str(updates[str_key] or "")),
                    )
            if "max_open_positions" in updates:
                val = max(1, min(15, int(updates["max_open_positions"])))
                conn.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES ('max_open_positions', ?)",
                    (str(val),),
                )
            conn.commit()
        return self.get_settings()

    def list_execution_events(self, limit: int = 25) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM execution_events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def record_execution_event(
        self,
        order_id: int,
        symbol: str,
        event_type: str,
        price: float,
        pnl_usd: float | None,
        detail: str,
    ) -> dict[str, Any]:
        tz = ZoneInfo(self.timezone_name)
        now_str = datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S")
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO execution_events (event_time, order_id, symbol, event_type, price, pnl_usd, detail)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (now_str, order_id, symbol, event_type, float(price), pnl_usd, detail),
            )
            conn.commit()
            ev_id = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM execution_events WHERE id = ?", (ev_id,)).fetchone()
            return dict(row) if row else {}

    def list_orders(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM orders ORDER BY id DESC").fetchall()
            return [dict(r) for r in rows]

    def get_order(self, order_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
            return dict(row) if row else None

    def create_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        tz = ZoneInfo(self.timezone_name)
        order_time = str(payload.get("order_time") or datetime.now(tz).strftime("%Y-%m-%d %H:%M")).strip()
        symbol = str(payload["symbol"]).strip().upper()
        timeframe = str(payload.get("timeframe") or "4H").strip()
        direction = str(payload.get("direction") or "Long").strip()
        status = str(payload.get("status") or "Đang mở").strip()
        if status not in VALID_STATUSES:
            raise ValueError(f"Trạng thái không hợp lệ: {status}")

        entry = float(payload["entry"])
        sl = float(payload["sl"])
        tp1 = float(payload["tp1"]) if payload.get("tp1") not in (None, "") else None
        tp2 = float(payload["tp2"]) if payload.get("tp2") not in (None, "") else None
        capital = float(payload["capital_usd"]) if payload.get("capital_usd") not in (None, "") else None
        exit_price = float(payload["exit_price"]) if payload.get("exit_price") not in (None, "") else None
        pnl_usd = float(payload["pnl_usd"]) if payload.get("pnl_usd") not in (None, "") else None
        note = str(payload.get("note") or "").strip()
        sheet_row_num = int(payload["sheet_row_num"]) if payload.get("sheet_row_num") not in (None, "") else None
        is_auto = 1 if payload.get("is_auto") else 0
        strategy = normalize_strategy_code(payload.get("strategy"), direction, note, bool(is_auto))

        if entry <= 0 or sl <= 0:
            raise ValueError("Entry và SL phải lớn hơn 0")

        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO orders (
                    order_time, symbol, timeframe, direction, status,
                    entry, sl, tp1, tp2, capital_usd, exit_price, pnl_usd, note, sheet_row_num, is_auto, strategy
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_time,
                    symbol,
                    timeframe,
                    direction,
                    status,
                    entry,
                    sl,
                    tp1,
                    tp2,
                    capital,
                    exit_price,
                    pnl_usd,
                    note,
                    sheet_row_num,
                    is_auto,
                    strategy,
                ),
            )
            conn.commit()
            new_id = int(cur.lastrowid)
        created = self.get_order(new_id)
        assert created is not None
        return created

    def update_order(self, order_id: int, updates: dict[str, Any]) -> dict[str, Any] | None:
        existing = self.get_order(order_id)
        if not existing:
            return None

        allowed_fields = {
            "order_time",
            "symbol",
            "timeframe",
            "direction",
            "status",
            "entry",
            "sl",
            "tp1",
            "tp2",
            "capital_usd",
            "exit_price",
            "pnl_usd",
            "note",
            "strategy",
        }
        merged = dict(existing)
        for key, val in updates.items():
            if key not in allowed_fields:
                continue
            if key == "symbol" and val is not None:
                merged[key] = str(val).strip().upper()
            elif key == "strategy" and val is not None:
                merged[key] = normalize_strategy_code(str(val), str(merged.get("direction", "")), str(merged.get("note", "")), bool(merged.get("is_auto")))
            elif key in {"entry", "sl", "tp1", "tp2", "capital_usd", "exit_price", "pnl_usd"}:
                merged[key] = float(val) if val not in (None, "") else None
            elif key == "status" and val is not None:
                st = str(val).strip()
                if st not in VALID_STATUSES:
                    raise ValueError(f"Trạng thái không hợp lệ: {st}")
                merged[key] = st
            else:
                merged[key] = str(val).strip() if val is not None else ""

        # Auto-compute realized PnL when closing a trade with an exit_price and no manual pnl_usd.
        if (
            merged["status"] in {"Chốt lời", "Cắt lỗ", "Đóng tay"}
            and merged.get("exit_price") is not None
            and "pnl_usd" not in updates
            and merged.get("capital_usd")
            and merged["entry"] > 0
        ):
            is_short = "short" in str(merged["direction"]).lower()
            move = (merged["entry"] - merged["exit_price"]) if is_short else (merged["exit_price"] - merged["entry"])
            partial_banked = float(merged.get("realized_partial_pnl") or 0.0) if bool(merged.get("tp1_hit")) else 0.0
            merged["pnl_usd"] = round(partial_banked + float(merged["capital_usd"]) * (move / float(merged["entry"])), 2)

        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE orders
                SET order_time = ?, symbol = ?, timeframe = ?, direction = ?, status = ?,
                    entry = ?, sl = ?, tp1 = ?, tp2 = ?, capital_usd = ?,
                    exit_price = ?, pnl_usd = ?, note = ?, strategy = ?
                WHERE id = ?
                """,
                (
                    merged["order_time"],
                    merged["symbol"],
                    merged["timeframe"],
                    merged["direction"],
                    merged["status"],
                    merged["entry"],
                    merged["sl"],
                    merged["tp1"],
                    merged["tp2"],
                    merged["capital_usd"],
                    merged["exit_price"],
                    merged["pnl_usd"],
                    merged["note"],
                    normalize_strategy_code(merged.get("strategy"), str(merged.get("direction", "")), str(merged.get("note", "")), bool(merged.get("is_auto"))),
                    order_id,
                ),
            )
            conn.commit()
        return self.get_order(order_id)

    def delete_order(self, order_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM orders WHERE id = ?", (order_id,))
            conn.commit()
            return cur.rowcount > 0

    def import_from_sheet_rows(self, journal_rows: list[list[Any]]) -> int:
        """Import non-example rows from 'Nhat ky Lenh', avoiding duplicates by sheet_row_num."""
        excluded = {"Ví dụ", ""}
        imported = 0
        with self._lock, self._connect() as conn:
            existing_rows = {
                r[0] for r in conn.execute("SELECT sheet_row_num FROM orders WHERE sheet_row_num IS NOT NULL").fetchall()
            }
            for offset, row in enumerate(journal_rows):
                if len(row) < 13:
                    continue
                sheet_row = 6 + offset
                if sheet_row in existing_rows:
                    continue
                status = str(row[12] or "").strip()
                raw_sym = str(row[1] or "").strip()
                if not raw_sym or status in excluded:
                    continue
                entry = _parse_sheet_number(row[5])
                sl = _parse_sheet_number(row[6])
                if entry is None or sl is None or entry <= 0 or sl <= 0:
                    continue
                tp2 = _parse_sheet_number(row[7])
                capital = _parse_sheet_number(row[8]) if len(row) > 8 else None
                exit_p = _parse_sheet_number(row[10]) if len(row) > 10 else None
                pnl = _parse_sheet_number(row[11]) if len(row) > 11 else None
                tp1 = _parse_sheet_number(row[13]) if len(row) > 13 else None
                note = str(row[14] or "").strip() if len(row) > 14 else ""

                conn.execute(
                    """
                    INSERT INTO orders (
                        order_time, symbol, timeframe, direction, status,
                        entry, sl, tp1, tp2, capital_usd, exit_price, pnl_usd, note, sheet_row_num
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _parse_sheet_datetime(row[0]),
                        raw_sym.upper().split(" ")[0],
                        str(row[2] or "").strip(),
                        str(row[4] or "").strip(),
                        status if status in VALID_STATUSES else "Đóng tay",
                        entry,
                        sl,
                        tp1,
                        tp2,
                        capital,
                        exit_p,
                        pnl,
                        note,
                        sheet_row,
                    ),
                )
                imported += 1
            conn.commit()
        return imported

    def evaluate_active(self, live_prices: dict[str, float]) -> list[ActiveOrderStatus]:
        """Compute real-time PnL, R-multiple, SL/TP distances, and alerts for open/pending orders."""
        orders = self.list_orders()
        results: list[ActiveOrderStatus] = []
        for o in reversed(orders):  # oldest first for consistent ordering
            status = o["status"]
            if status not in {"Đang mở", "Chờ khớp"}:
                continue
            sym = str(o["symbol"]).upper()
            direction = str(o["direction"])
            entry = float(o["entry"])
            sl = float(o["sl"])
            tp1 = float(o["tp1"]) if o["tp1"] is not None else None
            tp2 = float(o["tp2"]) if o["tp2"] is not None else None
            capital = float(o["capital_usd"]) if o["capital_usd"] is not None else None

            live = live_prices.get(sym)
            is_short = "short" in direction.lower()
            tp1_hit = bool(o.get("tp1_hit"))
            partial_pnl = float(o.get("realized_partial_pnl") or 0.0)
            strat_code = normalize_strategy_code(o.get("strategy"), direction, str(o.get("note") or ""), bool(o.get("is_auto")))
            unreal_pnl: float | None = None
            unreal_r: float | None = None
            dist_entry: float | None = None
            dist_sl: float | None = None
            dist_tp1: float | None = None
            dist_tp2: float | None = None
            alert = "TP1 đã chốt 50% + SL tại BE" if tp1_hit else "Theo dõi bình thường"

            if live is not None and entry > 0:
                dist_entry = ((live - entry) / entry) * 100.0
                sl_dist = abs(sl - entry)
                if status == "Đang mở":
                    raw_move = (entry - live) if is_short else (live - entry)
                    if capital is not None:
                        unreal_pnl = partial_pnl + capital * (raw_move / entry)
                    ref_r_dist = sl_dist
                    if ref_r_dist <= 1e-9 and tp1 is not None and abs(tp1 - entry) > 0:
                        tp1_r_mult = 1.0 if strat_code in CORE_FIVE_STRATEGIES else 1.5
                        ref_r_dist = abs(tp1 - entry) / tp1_r_mult
                    if ref_r_dist > 0:
                        unreal_r = raw_move / ref_r_dist
                    dist_sl = ((sl - live) / live * 100.0) if is_short else ((live - sl) / live * 100.0)
                    if tp1 is not None:
                        dist_tp1 = ((live - tp1) / live * 100.0) if is_short else ((tp1 - live) / live * 100.0)
                    if tp2 is not None:
                        dist_tp2 = ((live - tp2) / live * 100.0) if is_short else ((tp2 - live) / live * 100.0)

                    if dist_sl <= 0:
                        alert = "CẢNH BÁO: Giá đã chạm/vượt SL!"
                    elif not tp1_hit and dist_sl <= 1.5:
                        alert = f"Cảnh báo: Chỉ cách SL {dist_sl:.2f}%"
                    elif dist_tp2 is not None and dist_tp2 <= 0:
                        alert = "TÍN HIỆU: Đã chạm vùng TP2!"
                    elif not tp1_hit and dist_tp1 is not None and dist_tp1 <= 0:
                        alert = "TÍN HIỆU: Đã chạm vùng TP1 (Chốt 50% + BE)"
                else:
                    hit = (is_short and live >= entry) or ((not is_short) and live <= entry)
                    alert = (
                        "CHÚ Ý: Giá đã chạm/vượt vùng Entry chờ khớp!"
                        if hit
                        else f"Cách Entry {abs(dist_entry):.2f}%"
                    )

            results.append(
                ActiveOrderStatus(
                    row_num=int(o["id"]),
                    order_time=str(o["order_time"]),
                    symbol=sym,
                    timeframe=str(o["timeframe"]),
                    direction=direction,
                    status=status,
                    entry=entry,
                    sl=sl,
                    tp1=tp1,
                    tp2=tp2,
                    capital_usd=capital,
                    live_price=live,
                    unrealized_pnl_usd=unreal_pnl,
                    unrealized_r=unreal_r,
                    dist_to_entry_pct=dist_entry,
                    dist_to_sl_pct=dist_sl,
                    dist_to_tp1_pct=dist_tp1,
                    dist_to_tp2_pct=dist_tp2,
                    alert=alert,
                    strategy=strat_code,
                    tp1_hit=tp1_hit,
                    realized_partial_pnl=round(partial_pnl, 2),
                    timeframe_group=normalize_timeframe_group(str(o["timeframe"])),
                )
            )
        return results

    def summarize_performance(self) -> TradingPerformanceSummary:
        """Aggregate closed/open/pending performance stats across all stored orders."""
        orders = self.list_orders()
        closed_trades: list[ClosedTradeSummary] = []
        by_asset_acc: dict[str, dict[str, Any]] = {}
        by_strat_acc: dict[str, dict[str, Any]] = {
            code: {
                "total": 0, "closed": 0, "open": 0, "pending": 0,
                "wins": 0, "losses": 0, "gp": 0.0, "gl": 0.0, "net_pnl": 0.0,
            }
            for code in CORE_FIVE_STRATEGIES
        }
        by_tf_acc: dict[str, dict[str, Any]] = {
            grp: {
                "total": 0, "closed": 0, "open": 0, "pending": 0,
                "wins": 0, "losses": 0, "gp": 0.0, "gl": 0.0, "net_pnl": 0.0,
            }
            for grp in CORE_TIMEFRAME_GROUPS
        }
        total_orders = 0
        open_orders = 0
        pending_orders = 0

        for o in reversed(orders):
            status = o["status"]
            if status == "Đã hủy":
                continue
            sym = str(o["symbol"]).upper()
            strat = normalize_strategy_code(o.get("strategy"), str(o.get("direction") or ""), str(o.get("note") or ""), bool(o.get("is_auto")))
            tf_grp = normalize_timeframe_group(str(o.get("timeframe") or ""))
            bucket = by_asset_acc.setdefault(
                sym,
                {"total": 0, "closed": 0, "open": 0, "pending": 0, "wins": 0, "losses": 0, "net_pnl": 0.0},
            )
            # Only accumulate strategy stats for the 5 core bot methods (never pollute with timeframe tags).
            sbucket = by_strat_acc.get(strat)
            tbucket = by_tf_acc[tf_grp]
            total_orders += 1
            bucket["total"] += 1
            tbucket["total"] += 1
            if sbucket is not None:
                sbucket["total"] += 1
            if status == "Đang mở":
                open_orders += 1
                bucket["open"] += 1
                tbucket["open"] += 1
                if sbucket is not None:
                    sbucket["open"] += 1
                partial_banked = float(o.get("realized_partial_pnl") or 0.0)
                if bool(o.get("tp1_hit")) and abs(partial_banked) > 0:
                    # 50% profit is already realized in cash at TP1 and SL is locked at Breakeven:
                    # record it immediately in realized PnL & win stats (no double-count when fully closed later).
                    bucket["closed"] += 1
                    bucket["net_pnl"] += partial_banked
                    tbucket["closed"] += 1
                    tbucket["net_pnl"] += partial_banked
                    if sbucket is not None:
                        sbucket["closed"] += 1
                        sbucket["net_pnl"] += partial_banked
                    if partial_banked > 0:
                        bucket["wins"] += 1
                        tbucket["wins"] += 1
                        tbucket["gp"] += partial_banked
                        if sbucket is not None:
                            sbucket["wins"] += 1
                            sbucket["gp"] += partial_banked
                    elif partial_banked < 0:
                        bucket["losses"] += 1
                        tbucket["losses"] += 1
                        tbucket["gl"] += partial_banked
                        if sbucket is not None:
                            sbucket["losses"] += 1
                            sbucket["gl"] += partial_banked
                    closed_trades.append(
                        ClosedTradeSummary(
                            order_time=str(o["order_time"]),
                            symbol=sym,
                            timeframe=str(o["timeframe"]),
                            direction=str(o["direction"]),
                            entry=float(o["entry"]),
                            exit_price=float(o["tp1"]) if o.get("tp1") is not None else float(o["entry"]),
                            pnl_usd=round(partial_banked, 2),
                            status="Đã chốt 50% TP1 (SL=BE)",
                            note=str(o["note"] or ""),
                            strategy=strat,
                        )
                    )
                continue
            if status == "Chờ khớp":
                pending_orders += 1
                bucket["pending"] += 1
                tbucket["pending"] += 1
                if sbucket is not None:
                    sbucket["pending"] += 1
                continue
            pnl = float(o["pnl_usd"]) if o["pnl_usd"] is not None else 0.0
            bucket["closed"] += 1
            bucket["net_pnl"] += pnl
            tbucket["closed"] += 1
            tbucket["net_pnl"] += pnl
            if sbucket is not None:
                sbucket["closed"] += 1
                sbucket["net_pnl"] += pnl
            if pnl > 0:
                bucket["wins"] += 1
                tbucket["wins"] += 1
                tbucket["gp"] += pnl
                if sbucket is not None:
                    sbucket["wins"] += 1
                    sbucket["gp"] += pnl
            elif pnl < 0:
                bucket["losses"] += 1
                tbucket["losses"] += 1
                tbucket["gl"] += pnl
                if sbucket is not None:
                    sbucket["losses"] += 1
                    sbucket["gl"] += pnl
            closed_trades.append(
                ClosedTradeSummary(
                    order_time=str(o["order_time"]),
                    symbol=sym,
                    timeframe=str(o["timeframe"]),
                    direction=str(o["direction"]),
                    entry=float(o["entry"]),
                    exit_price=float(o["exit_price"]) if o["exit_price"] is not None else None,
                    pnl_usd=pnl,
                    status=status,
                    note=str(o["note"] or ""),
                    strategy=strat,
                )
            )

        closed_count = len(closed_trades)
        wins = sum(1 for t in closed_trades if t.pnl_usd > 0)
        losses = sum(1 for t in closed_trades if t.pnl_usd < 0)
        gross_profit = sum(t.pnl_usd for t in closed_trades if t.pnl_usd > 0)
        gross_loss = sum(t.pnl_usd for t in closed_trades if t.pnl_usd < 0)
        net_pnl = gross_profit + gross_loss
        win_rate = (wins / closed_count * 100.0) if closed_count > 0 else 0.0
        profit_factor = (gross_profit / abs(gross_loss)) if gross_loss < 0 else (99.99 if gross_profit > 0 else 0.0)
        avg_pnl = (net_pnl / closed_count) if closed_count > 0 else 0.0

        avg_win = (gross_profit / wins) if wins > 0 else 0.0
        avg_loss = (abs(gross_loss) / losses) if losses > 0 else 0.0
        win_prob = (wins / closed_count) if closed_count > 0 else 0.0
        expectancy = (win_prob * avg_win) - ((1.0 - win_prob) * avg_loss) if closed_count > 0 else 0.0

        equity = 0.0
        peak = 0.0
        max_dd = 0.0
        for t in closed_trades:
            equity += t.pnl_usd
            if equity > peak:
                peak = equity
            dd = peak - equity
            if dd > max_dd:
                max_dd = dd

        by_asset_rows = [
            AssetPerformanceRow(
                symbol=sym,
                total_orders=b["total"],
                closed_orders=b["closed"],
                open_orders=b["open"],
                pending_orders=b["pending"],
                wins=b["wins"],
                losses=b["losses"],
                win_rate_pct=(b["wins"] / b["closed"] * 100.0) if b["closed"] > 0 else 0.0,
                net_pnl_usd=b["net_pnl"],
            )
            for sym, b in by_asset_acc.items()
        ]

        by_strategy_rows: list[StrategyPerformanceRow] = []
        for code, b in by_strat_acc.items():
            c_cnt = b["closed"]
            s_wr = (b["wins"] / c_cnt * 100.0) if c_cnt > 0 else 0.0
            s_pf = (b["gp"] / abs(b["gl"])) if b["gl"] < 0 else (99.99 if b["gp"] > 0 else 0.0)
            s_exp = (b["net_pnl"] / c_cnt) if c_cnt > 0 else 0.0
            by_strategy_rows.append(
                StrategyPerformanceRow(
                    strategy=code,
                    label=STRATEGY_LABELS.get(code, code),
                    total_orders=b["total"],
                    closed_orders=c_cnt,
                    open_orders=b["open"],
                    pending_orders=b["pending"],
                    wins=b["wins"],
                    losses=b["losses"],
                    win_rate_pct=round(s_wr, 1),
                    net_pnl_usd=round(b["net_pnl"], 2),
                    profit_factor=round(s_pf, 2),
                    expectancy_usd=round(s_exp, 2),
                )
            )

        by_timeframe_rows: list[TimeframePerformanceRow] = []
        for grp, tb in by_tf_acc.items():
            t_cnt = tb["closed"]
            t_wr = (tb["wins"] / t_cnt * 100.0) if t_cnt > 0 else 0.0
            t_pf = (tb["gp"] / abs(tb["gl"])) if tb["gl"] < 0 else (99.99 if tb["gp"] > 0 else 0.0)
            t_exp = (tb["net_pnl"] / t_cnt) if t_cnt > 0 else 0.0
            by_timeframe_rows.append(
                TimeframePerformanceRow(
                    timeframe_group=grp,
                    label=TIMEFRAME_GROUP_LABELS.get(grp, grp),
                    total_orders=tb["total"],
                    closed_orders=t_cnt,
                    open_orders=tb["open"],
                    pending_orders=tb["pending"],
                    wins=tb["wins"],
                    losses=tb["losses"],
                    win_rate_pct=round(t_wr, 1),
                    net_pnl_usd=round(tb["net_pnl"], 2),
                    profit_factor=round(t_pf, 2),
                    expectancy_usd=round(t_exp, 2),
                )
            )

        # Rank strictly among the 5 core methods with closed trades first
        ranked_closed = [r for r in by_strategy_rows if r.closed_orders > 0]
        ranked_closed.sort(key=lambda r: (r.net_pnl_usd, r.profit_factor, r.win_rate_pct), reverse=True)
        best_strategy = ranked_closed[0].strategy if ranked_closed else ""
        by_strategy_rows.sort(
            key=lambda r: (
                1 if r.total_orders > 0 else 0,
                r.net_pnl_usd,
                r.profit_factor,
                r.win_rate_pct,
            ),
            reverse=True,
        )

        return TradingPerformanceSummary(
            total_orders=total_orders,
            closed_orders=closed_count,
            open_orders=open_orders,
            pending_orders=pending_orders,
            wins=wins,
            losses=losses,
            win_rate_pct=win_rate,
            net_pnl_usd=net_pnl,
            gross_profit_usd=gross_profit,
            gross_loss_usd=gross_loss,
            profit_factor=profit_factor,
            avg_pnl_usd=avg_pnl,
            expectancy_usd=round(expectancy, 2),
            max_drawdown_usd=round(max_dd, 2),
            by_asset=by_asset_rows,
            by_strategy=by_strategy_rows,
            by_timeframe=by_timeframe_rows,
            best_strategy=best_strategy,
            recent_closed=list(reversed(closed_trades[-10:])),
        )

    def trail_pending_order(
        self,
        order_id: int,
        new_entry: float,
        new_sl: float,
        new_tp1: float | None,
        new_tp2: float | None,
        new_capital_usd: float | None,
        detail: str,
    ) -> dict[str, Any] | None:
        """Dynamically adjust a pending Limit order (EMA7 4H / S1-R1 1H trailing)."""
        existing = self.get_order(order_id)
        if not existing or existing["status"] != "Chờ khớp":
            return None
        tz = ZoneInfo(self.timezone_name)
        now_str = datetime.now(tz).strftime("%Y-%m-%d %H:%M")
        sym = str(existing["symbol"]).upper()
        dec = 0 if sym == "FPT" else 2
        old_entry = float(existing["entry"])
        note = str(existing.get("note") or "").strip()
        tag = f"[Dời Limit {old_entry:.{dec}f}->{new_entry:.{dec}f} lúc {now_str}]"
        new_note = f"{note} {tag}".strip()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE orders
                SET entry = ?, sl = ?, tp1 = ?, tp2 = ?, capital_usd = ?, note = ?
                WHERE id = ? AND status = 'Chờ khớp'
                """,
                (
                    round(new_entry, dec),
                    round(new_sl, dec),
                    round(new_tp1, dec) if new_tp1 is not None else None,
                    round(new_tp2, dec) if new_tp2 is not None else None,
                    round(new_capital_usd, 2) if new_capital_usd is not None else existing.get("capital_usd"),
                    new_note,
                    order_id,
                ),
            )
            conn.commit()
        return self.record_execution_event(
            order_id=order_id,
            symbol=sym,
            event_type="AUTO_TRAIL_PENDING",
            price=new_entry,
            pnl_usd=None,
            detail=detail,
        )

    def trail_open_order_sl(
        self,
        order_id: int,
        new_sl: float,
        detail: str,
        anchor_price: float | None = None,
    ) -> dict[str, Any] | None:
        """Tighten SL on an open TP1-hit trend order without ever moving SL backward."""
        existing = self.get_order(order_id)
        if not existing or existing.get("status") != "Đang mở" or not bool(existing.get("tp1_hit")):
            return None
        sym = str(existing["symbol"]).upper()
        dec = 0 if sym == "FPT" else 2
        old_sl = float(existing["sl"])
        rounded_sl = round(float(new_sl), dec)
        if new_sl <= 0 or rounded_sl <= 0:
            return None
        is_short = "short" in str(existing.get("direction") or "").lower()
        if (not is_short and rounded_sl <= old_sl) or (is_short and rounded_sl >= old_sl):
            return None

        tz = ZoneInfo(self.timezone_name)
        now_str = datetime.now(tz).strftime("%Y-%m-%d %H:%M")
        note = str(existing.get("note") or "").strip()
        tag = f"[Trailing SL {old_sl:.{dec}f}->{rounded_sl:.{dec}f} lúc {now_str}]"
        new_note = f"{note} {tag}".strip()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE orders
                SET sl = ?, note = ?
                WHERE id = ? AND status = 'Đang mở' AND tp1_hit = 1
                """,
                (rounded_sl, new_note, order_id),
            )
            conn.commit()
            if cur.rowcount == 0:
                return None

        event_price = round(float(anchor_price) if anchor_price else rounded_sl, dec)
        return self.record_execution_event(
            order_id=order_id,
            symbol=sym,
            event_type="AUTO_TRAIL_TREND_SL",
            price=event_price,
            pnl_usd=None,
            detail=detail,
        )

    def process_live_executions(self, live_prices: dict[str, float]) -> list[dict[str, Any]]:
        """Auto-fill pending orders, take 50% + move SL to BE at TP1, and close at TP2/SL."""
        if not live_prices:
            return []
        tz = ZoneInfo(self.timezone_name)
        now_str = datetime.now(tz).strftime("%Y-%m-%d %H:%M")
        events: list[dict[str, Any]] = []

        orders = self.list_orders()
        for o in reversed(orders):
            status = o["status"]
            if status not in {"Chờ khớp", "Đang mở"}:
                continue
            sym = str(o["symbol"]).upper()
            live = live_prices.get(sym)
            if live is None or live <= 0:
                continue

            order_id = int(o["id"])
            direction = str(o["direction"])
            is_short = "short" in direction.lower()
            entry = float(o["entry"])
            sl = float(o["sl"])
            tp1 = float(o["tp1"]) if o["tp1"] is not None else None
            tp2 = float(o["tp2"]) if o["tp2"] is not None else None
            capital = float(o["capital_usd"]) if o["capital_usd"] is not None else None
            tp1_hit = bool(o.get("tp1_hit"))
            partial_pnl = float(o.get("realized_partial_pnl") or 0.0)
            note = str(o.get("note") or "").strip()
            dec = 0 if sym == "FPT" else 2

            if status == "Chờ khớp":
                hit_entry = (is_short and live >= entry) or ((not is_short) and live <= entry)
                if hit_entry:
                    tag = f"[Auto-Khớp @ {live:.{dec}f} lúc {now_str}]"
                    new_note = f"{note} {tag}".strip()
                    with self._lock, self._connect() as conn:
                        conn.execute(
                            "UPDATE orders SET status = 'Đang mở', note = ? WHERE id = ?",
                            (new_note, order_id),
                        )
                        conn.commit()
                    ev = self.record_execution_event(
                        order_id=order_id,
                        symbol=sym,
                        event_type="AUTO_FILL",
                        price=live,
                        pnl_usd=None,
                        detail=f"Khớp lệnh {direction} tại {live:.{dec}f} (Entry {entry:.{dec}f})",
                    )
                    events.append(ev)
                continue

            # Open order: check SL -> TP2 -> TP1
            hit_sl = (live >= sl) if is_short else (live <= sl)
            hit_tp2 = (tp2 is not None) and ((live <= tp2) if is_short else (live >= tp2))
            hit_tp1 = (tp1 is not None) and (not tp1_hit) and ((live <= tp1) if is_short else (live >= tp1))

            move = (entry - live) if is_short else (live - entry)
            rem_pnl = (capital * (move / entry)) if (capital is not None and entry > 0) else 0.0

            if hit_sl:
                total_pnl = round(partial_pnl + rem_pnl, 2)
                if tp1_hit and total_pnl > 0:
                    new_status = "Chốt lời"
                    ev_type = "AUTO_BE_CLOSE"
                    tag = (
                        f"[Auto-BE @ {live:.{dec}f} lúc {now_str}: tổng lãi ${total_pnl:+.2f} | "
                        f"Phản tư: {direction} ({o['timeframe']}) -> BE sau TP1 -> Giữ kỷ luật dời SL hòa vốn]"
                    )
                    detail = f"Chạm SL hòa vốn sau TP1 tại {live:.{dec}f} | Tổng PnL: ${total_pnl:+.2f}"
                else:
                    new_status = "Cắt lỗ"
                    ev_type = "AUTO_SL"
                    tag = (
                        f"[Auto-SL @ {live:.{dec}f} lúc {now_str}: ${total_pnl:+.2f} | "
                        f"Phản tư: {direction} ({o['timeframe']}) -> Dính SL -> Kiểm tra Soft SL/ATR buffer trước khi vào lại]"
                    )
                    detail = f"Tự động cắt lỗ tại {live:.{dec}f} (SL {sl:.{dec}f}) | PnL: ${total_pnl:+.2f}"

                new_note = f"{note} {tag}".strip()
                with self._lock, self._connect() as conn:
                    conn.execute(
                        "UPDATE orders SET status = ?, exit_price = ?, pnl_usd = ?, note = ? WHERE id = ?",
                        (new_status, round(live, dec), total_pnl, new_note, order_id),
                    )
                    conn.commit()
                events.append(self.record_execution_event(order_id, sym, ev_type, live, total_pnl, detail))

            elif hit_tp2:
                total_pnl = round(partial_pnl + rem_pnl, 2)
                tag = (
                    f"[Auto-TP2 @ {live:.{dec}f} lúc {now_str}: ${total_pnl:+.2f} | "
                    f"Phản tư: {direction} ({o['timeframe']}) -> Đạt TP2 -> Duy trì chia TP1 50%+gồng]"
                )
                new_note = f"{note} {tag}".strip()
                detail = f"Tự động chốt lời TP2 tại {live:.{dec}f} (TP2 {tp2:.{dec}f}) | PnL: ${total_pnl:+.2f}"
                with self._lock, self._connect() as conn:
                    conn.execute(
                        "UPDATE orders SET status = 'Chốt lời', exit_price = ?, pnl_usd = ?, note = ? WHERE id = ?",
                        (round(live, dec), total_pnl, new_note, order_id),
                    )
                    conn.commit()
                events.append(self.record_execution_event(order_id, sym, "AUTO_TP2", live, total_pnl, detail))

            elif hit_tp1:
                half_cap = (capital * 0.5) if capital is not None else None
                rem_cap = round(capital - half_cap, 2) if (capital is not None and half_cap is not None) else None
                banked = round((half_cap * (move / entry)), 2) if (half_cap is not None and entry > 0) else 0.0
                new_partial = round(partial_pnl + banked, 2)
                tag = f"[Auto-TP1 50% @ {live:.{dec}f} lúc {now_str}: +${banked:.2f}, dời SL -> BE {entry:.{dec}f}]"
                new_note = f"{note} {tag}".strip()
                detail = f"Chốt 50% TP1 tại {live:.{dec}f} (+${banked:.2f}), tự dời SL về hòa vốn {entry:.{dec}f}"
                with self._lock, self._connect() as conn:
                    conn.execute(
                        """
                        UPDATE orders
                        SET capital_usd = ?, sl = ?, tp1_hit = 1, realized_partial_pnl = ?, note = ?
                        WHERE id = ?
                        """,
                        (rem_cap, entry, new_partial, new_note, order_id),
                    )
                    conn.commit()
                events.append(self.record_execution_event(order_id, sym, "AUTO_TP1_50PCT", live, banked, detail))

        return events

    @staticmethod
    def _compute_exit_metrics(o: dict[str, Any], exit_price: float) -> tuple[float, float, str]:
        """Compute (remaining_pnl_usd, total_pnl_usd, closed_status) for an open order."""
        direction = str(o.get("direction") or "")
        is_short = "short" in direction.lower()
        entry = float(o["entry"])
        capital = float(o["capital_usd"]) if o.get("capital_usd") is not None else None
        partial_pnl = float(o.get("realized_partial_pnl") or 0.0)
        move = (entry - exit_price) if is_short else (exit_price - entry)
        rem_pnl = (capital * (move / entry)) if (capital is not None and entry > 0) else 0.0
        total_pnl = round(partial_pnl + rem_pnl, 2)
        closed_status = "Chốt lời" if total_pnl > 0 else ("Cắt lỗ" if total_pnl < 0 else "Đóng tay")
        return rem_pnl, total_pnl, closed_status

    def close_order_soft_sl(self, order_id: int, live_price: float, reason: str) -> dict[str, Any] | None:
        """Auto-close an open order on a Soft SL trigger and record realized PnL & reflection."""
        o = self.get_order(order_id)
        if not o or o["status"] != "Đang mở" or live_price <= 0:
            return None
        tz = ZoneInfo(self.timezone_name)
        now_str = datetime.now(tz).strftime("%Y-%m-%d %H:%M")
        sym = str(o["symbol"]).upper()
        direction = str(o["direction"])
        dec = 0 if sym == "FPT" else 2
        _, total_pnl, new_status = self._compute_exit_metrics(o, float(live_price))
        note = str(o.get("note") or "").strip()
        tag = (
            f"[Auto-SoftSL @ {live_price:.{dec}f} lúc {now_str}: ${total_pnl:+.2f} | "
            f"Phản tư: {direction} ({o['timeframe']}) -> {reason[:60]} -> Đóng sớm Soft SL bảo vệ vốn]"
        )
        new_note = f"{note} {tag}".strip()
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE orders SET status = ?, exit_price = ?, pnl_usd = ?, note = ? WHERE id = ? AND status = 'Đang mở'",
                (new_status, round(live_price, dec), total_pnl, new_note, order_id),
            )
            conn.commit()
        detail = f"Auto Soft SL tại {live_price:.{dec}f} ({reason}) | PnL: ${total_pnl:+.2f}"
        return self.record_execution_event(order_id, sym, "AUTO_SOFT_SL", live_price, total_pnl, detail)

    def confirm_order_from_telegram(
        self,
        order_id: int,
        action: str,
        live_price: float | None = None,
    ) -> dict[str, Any]:
        """Apply an interactive Telegram button confirmation (close, soft, tp1, fill, cancel, keep)."""
        act = str(action or "").strip().lower()
        o = self.get_order(order_id)
        if not o:
            return {
                "ok": False,
                "changed": False,
                "clear_buttons": True,
                "show_alert": True,
                "toast": f"Không tìm thấy lệnh #{order_id}.",
            }
        sym = str(o["symbol"]).upper()
        status = str(o["status"])
        direction = str(o["direction"])
        dec = 0 if sym == "FPT" else 2
        tz = ZoneInfo(self.timezone_name)
        now_str = datetime.now(tz).strftime("%Y-%m-%d %H:%M")
        note = str(o.get("note") or "").strip()

        if act == "keep":
            return {
                "ok": True,
                "changed": False,
                "clear_buttons": True,
                "show_alert": False,
                "action": "keep",
                "order_id": order_id,
                "symbol": sym,
                "toast": f"Đã giữ nguyên lệnh #{order_id} ({sym}).",
            }

        if act in {"close", "soft"}:
            if status != "Đang mở":
                return {
                    "ok": False,
                    "changed": False,
                    "clear_buttons": True,
                    "show_alert": True,
                    "toast": f"Lệnh #{order_id} ({sym}) hiện đang '{status}', không thể chốt.",
                }
            exit_p = float(live_price) if (live_price is not None and live_price > 0) else float(o["entry"])
            _, total_pnl, new_status = self._compute_exit_metrics(o, exit_p)
            ev_type = "TELEGRAM_SOFT_SL" if act == "soft" else "TELEGRAM_CLOSE"
            kind_lbl = "Soft SL" if act == "soft" else "chốt lệnh"
            tag = (
                f"[Telegram Đồng ý {kind_lbl} @ {exit_p:.{dec}f} lúc {now_str}: ${total_pnl:+.2f} | "
                f"Phản tư: {direction} ({o['timeframe']}) -> Đóng theo xác nhận nút Telegram]"
            )
            new_note = f"{note} {tag}".strip()
            with self._lock, self._connect() as conn:
                cur = conn.execute(
                    "UPDATE orders SET status = ?, exit_price = ?, pnl_usd = ?, note = ? WHERE id = ? AND status = 'Đang mở'",
                    (new_status, round(exit_p, dec), total_pnl, new_note, order_id),
                )
                conn.commit()
            if cur.rowcount <= 0:
                return {
                    "ok": False,
                    "changed": False,
                    "clear_buttons": True,
                    "show_alert": True,
                    "toast": f"Lệnh #{order_id} ({sym}) đã được đóng trước đó.",
                }
            detail = f"Xác nhận Telegram ({kind_lbl}) tại {exit_p:.{dec}f} | Kết quả: {new_status} | PnL: ${total_pnl:+.2f}"
            ev = self.record_execution_event(order_id, sym, ev_type, exit_p, total_pnl, detail)
            return {
                "ok": True,
                "changed": True,
                "clear_buttons": True,
                "show_alert": False,
                "action": act,
                "order_id": order_id,
                "symbol": sym,
                "status": new_status,
                "exit_price": round(exit_p, dec),
                "pnl_usd": total_pnl,
                "event": ev,
                "toast": f"Đã chốt #{order_id} ({sym}) @ {exit_p:.{dec}f} ({total_pnl:+.2f}$)",
            }

        if act == "tp1":
            if status != "Đang mở":
                return {
                    "ok": False,
                    "changed": False,
                    "clear_buttons": True,
                    "show_alert": True,
                    "toast": f"Lệnh #{order_id} ({sym}) không ở trạng thái Đang mở.",
                }
            if bool(o.get("tp1_hit")):
                return {
                    "ok": False,
                    "changed": False,
                    "clear_buttons": True,
                    "show_alert": False,
                    "toast": f"Lệnh #{order_id} ({sym}) đã chốt TP1 trước đó rồi.",
                }
            exit_p = float(live_price) if (live_price is not None and live_price > 0) else float(o.get("tp1") or o["entry"])
            entry = float(o["entry"])
            is_short = "short" in direction.lower()
            capital = float(o["capital_usd"]) if o.get("capital_usd") is not None else None
            partial_pnl = float(o.get("realized_partial_pnl") or 0.0)
            move = (entry - exit_p) if is_short else (exit_p - entry)
            half_cap = (capital * 0.5) if capital is not None else None
            rem_cap = round(capital - half_cap, 2) if (capital is not None and half_cap is not None) else None
            banked = round((half_cap * (move / entry)), 2) if (half_cap is not None and entry > 0) else 0.0
            new_partial = round(partial_pnl + banked, 2)
            tag = f"[Telegram Chốt 50% TP1 @ {exit_p:.{dec}f} lúc {now_str}: +${banked:.2f}, dời SL -> BE {entry:.{dec}f}]"
            new_note = f"{note} {tag}".strip()
            with self._lock, self._connect() as conn:
                cur = conn.execute(
                    """
                    UPDATE orders
                    SET capital_usd = ?, sl = ?, tp1_hit = 1, realized_partial_pnl = ?, note = ?
                    WHERE id = ? AND status = 'Đang mở' AND COALESCE(tp1_hit, 0) = 0
                    """,
                    (rem_cap, entry, new_partial, new_note, order_id),
                )
                conn.commit()
            if cur.rowcount <= 0:
                return {
                    "ok": False,
                    "changed": False,
                    "clear_buttons": True,
                    "show_alert": False,
                    "toast": f"Lệnh #{order_id} ({sym}) đã được cập nhật trước đó.",
                }
            detail = f"Telegram chốt 50% TP1 tại {exit_p:.{dec}f} (${banked:+.2f}), dời SL về hòa vốn {entry:.{dec}f}"
            ev = self.record_execution_event(order_id, sym, "TELEGRAM_TP1_50PCT", exit_p, banked, detail)
            return {
                "ok": True,
                "changed": True,
                "clear_buttons": True,
                "show_alert": False,
                "action": "tp1",
                "order_id": order_id,
                "symbol": sym,
                "status": "Đang mở (TP1 50%+BE)",
                "exit_price": round(exit_p, dec),
                "pnl_usd": banked,
                "event": ev,
                "toast": f"Đã chốt 50% TP1 #{order_id} ({sym}) + dời SL BE",
            }

        if act == "fill":
            if status != "Chờ khớp":
                return {
                    "ok": False,
                    "changed": False,
                    "clear_buttons": True,
                    "show_alert": True,
                    "toast": f"Lệnh #{order_id} ({sym}) không còn ở trạng thái Chờ khớp.",
                }
            fill_p = float(live_price) if (live_price is not None and live_price > 0) else float(o["entry"])
            tag = f"[Telegram Đồng ý khớp @ {fill_p:.{dec}f} lúc {now_str}]"
            new_note = f"{note} {tag}".strip()
            with self._lock, self._connect() as conn:
                cur = conn.execute(
                    "UPDATE orders SET status = 'Đang mở', note = ? WHERE id = ? AND status = 'Chờ khớp'",
                    (new_note, order_id),
                )
                conn.commit()
            if cur.rowcount <= 0:
                return {"ok": False, "changed": False, "clear_buttons": True, "show_alert": False, "toast": "Lệnh đã thay đổi trạng thái."}
            detail = f"Xác nhận khớp lệnh qua Telegram tại {fill_p:.{dec}f}"
            ev = self.record_execution_event(order_id, sym, "TELEGRAM_FILL", fill_p, None, detail)
            return {
                "ok": True,
                "changed": True,
                "clear_buttons": True,
                "show_alert": False,
                "action": "fill",
                "order_id": order_id,
                "symbol": sym,
                "status": "Đang mở",
                "exit_price": round(fill_p, dec),
                "pnl_usd": None,
                "event": ev,
                "toast": f"Đã khớp lệnh #{order_id} ({sym}) @ {fill_p:.{dec}f}",
            }

        if act == "cancel":
            if status != "Chờ khớp":
                return {
                    "ok": False,
                    "changed": False,
                    "clear_buttons": True,
                    "show_alert": True,
                    "toast": f"Lệnh #{order_id} ({sym}) không còn ở trạng thái Chờ khớp.",
                }
            tag = f"[Telegram Hủy lệnh chờ lúc {now_str}]"
            new_note = f"{note} {tag}".strip()
            with self._lock, self._connect() as conn:
                cur = conn.execute(
                    "UPDATE orders SET status = 'Đã hủy', note = ? WHERE id = ? AND status = 'Chờ khớp'",
                    (new_note, order_id),
                )
                conn.commit()
            if cur.rowcount <= 0:
                return {"ok": False, "changed": False, "clear_buttons": True, "show_alert": False, "toast": "Lệnh đã thay đổi trạng thái."}
            detail = f"Hủy lệnh chờ #{order_id} ({sym}) qua Telegram"
            ev = self.record_execution_event(order_id, sym, "TELEGRAM_CANCEL", float(o["entry"]), None, detail)
            return {
                "ok": True,
                "changed": True,
                "clear_buttons": True,
                "show_alert": False,
                "action": "cancel",
                "order_id": order_id,
                "symbol": sym,
                "status": "Đã hủy",
                "exit_price": None,
                "pnl_usd": None,
                "event": ev,
                "toast": f"Đã hủy lệnh chờ #{order_id} ({sym})",
            }

        return {
            "ok": False,
            "changed": False,
            "clear_buttons": False,
            "show_alert": True,
            "toast": f"Thao tác không hợp lệ: {act}",
        }

    def export_state(self) -> dict[str, Any]:
        """Export full SQLite order state + performance + settings for Google Sheets backup."""
        with self._lock, self._connect() as conn:
            orders = [dict(r) for r in conn.execute("SELECT * FROM orders ORDER BY id ASC").fetchall()]
            events = [
                dict(r)
                for r in conn.execute("SELECT * FROM execution_events ORDER BY id DESC LIMIT 25").fetchall()
            ]
        return {
            "orders": orders,
            "settings": self.get_settings(),
            "execution_events": events,
            "performance": asdict(self.summarize_performance()),
        }

    def restore_state(
        self,
        orders: list[dict[str, Any]],
        settings: dict[str, Any] | None = None,
        execution_events: list[dict[str, Any]] | None = None,
        only_if_empty: bool = True,
    ) -> dict[str, int]:
        """Restore persisted orders, settings, and execution events from Google Sheets."""
        restored_orders = 0
        restored_events = 0
        restored_settings = 0

        with self._lock, self._connect() as conn:
            existing_count = int(conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0])
            if only_if_empty and existing_count > 0:
                return {"restored_orders": 0, "restored_events": 0, "restored_settings": 0}

            existing_keys: set[tuple[str, str, str, float]] = set()
            if existing_count > 0:
                for row in conn.execute("SELECT order_time, symbol, direction, entry FROM orders").fetchall():
                    existing_keys.add(
                        (str(row["order_time"]), str(row["symbol"]).upper(), str(row["direction"]), round(float(row["entry"]), 4))
                    )

            for raw in orders or []:
                sym = str(raw.get("symbol") or "").strip().upper()
                try:
                    entry = float(raw.get("entry") or 0)
                    sl = float(raw.get("sl") or 0)
                except (TypeError, ValueError):
                    continue
                if not sym or entry <= 0 or sl <= 0:
                    continue

                order_time = str(raw.get("order_time") or "").strip()
                direction = str(raw.get("direction") or "Long").strip()
                dedup_key = (order_time, sym, direction, round(entry, 4))
                if existing_count > 0 and dedup_key in existing_keys:
                    continue

                status = str(raw.get("status") or "Đang mở").strip()
                if status not in VALID_STATUSES:
                    status = "Đang mở"
                timeframe = str(raw.get("timeframe") or "4H").strip()
                note = str(raw.get("note") or "").strip()
                is_auto = 1 if raw.get("is_auto") else 0
                strategy = normalize_strategy_code(raw.get("strategy"), direction, note, bool(is_auto))
                tp1 = float(raw["tp1"]) if raw.get("tp1") not in (None, "") else None
                tp2 = float(raw["tp2"]) if raw.get("tp2") not in (None, "") else None
                capital = float(raw["capital_usd"]) if raw.get("capital_usd") not in (None, "") else None
                exit_price = float(raw["exit_price"]) if raw.get("exit_price") not in (None, "") else None
                pnl_usd = float(raw["pnl_usd"]) if raw.get("pnl_usd") not in (None, "") else None
                tp1_hit = 1 if raw.get("tp1_hit") else 0
                partial_pnl = float(raw.get("realized_partial_pnl") or 0.0)
                sheet_row_num = int(raw["sheet_row_num"]) if raw.get("sheet_row_num") not in (None, "") else None
                raw_id = raw.get("id")
                order_id = int(raw_id) if (existing_count == 0 and raw_id not in (None, "")) else None

                if order_id is not None and order_id > 0:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO orders (
                            id, order_time, symbol, timeframe, direction, status,
                            entry, sl, tp1, tp2, capital_usd, exit_price, pnl_usd,
                            note, sheet_row_num, tp1_hit, realized_partial_pnl, is_auto, strategy
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            order_id,
                            order_time,
                            sym,
                            timeframe,
                            direction,
                            status,
                            entry,
                            sl,
                            tp1,
                            tp2,
                            capital,
                            exit_price,
                            pnl_usd,
                            note,
                            sheet_row_num,
                            tp1_hit,
                            partial_pnl,
                            is_auto,
                            strategy,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO orders (
                            order_time, symbol, timeframe, direction, status,
                            entry, sl, tp1, tp2, capital_usd, exit_price, pnl_usd,
                            note, sheet_row_num, tp1_hit, realized_partial_pnl, is_auto, strategy
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            order_time,
                            sym,
                            timeframe,
                            direction,
                            status,
                            entry,
                            sl,
                            tp1,
                            tp2,
                            capital,
                            exit_price,
                            pnl_usd,
                            note,
                            sheet_row_num,
                            tp1_hit,
                            partial_pnl,
                            is_auto,
                            strategy,
                        ),
                    )
                existing_keys.add(dedup_key)
                restored_orders += 1

            # Restore settings only when database was empty (fresh Render boot)
            if settings and existing_count == 0:
                valid_keys = {
                    "auto_execute",
                    "auto_signal_bot",
                    "auto_short_bot",
                    "auto_five_strategies",
                    "auto_trail_pending",
                    "auto_soft_sl",
                    "circuit_breaker_reset_at",
                    "yearend_2026_sent",
                    "max_open_positions",
                }
                for k, v in settings.items():
                    if k not in valid_keys:
                        continue
                    str_v = "1" if v is True else ("0" if v is False else str(v if v is not None else ""))
                    if k == "max_open_positions":
                        env_max = os.getenv("BOT_MAX_POSITIONS", "").strip()
                        if env_max.isdigit() and str_v.isdigit():
                            str_v = str(max(int(str_v), int(env_max)))
                    conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, str_v))
                    restored_settings += 1

            # Restore execution events when empty
            existing_ev_count = int(conn.execute("SELECT COUNT(*) FROM execution_events").fetchone()[0])
            if execution_events and existing_ev_count == 0:
                for ev in reversed(list(execution_events)):
                    ev_time = str(ev.get("event_time") or "").strip()
                    sym = str(ev.get("symbol") or "").strip()
                    ev_type = str(ev.get("event_type") or "").strip()
                    if not ev_time or not sym or not ev_type:
                        continue
                    conn.execute(
                        """
                        INSERT INTO execution_events (event_time, order_id, symbol, event_type, price, pnl_usd, detail)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ev_time,
                            int(ev.get("order_id") or 0),
                            sym,
                            ev_type,
                            float(ev.get("price") or 0.0),
                            float(ev["pnl_usd"]) if ev.get("pnl_usd") not in (None, "") else None,
                            str(ev.get("detail") or ""),
                        ),
                    )
                    restored_events += 1

            conn.commit()
        return {
            "restored_orders": restored_orders,
            "restored_events": restored_events,
            "restored_settings": restored_settings,
        }
