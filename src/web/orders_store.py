"""SQLite-backed order journal store with live PnL evaluation and performance stats."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from src.config import ROOT_DIR
from src.models import (
    ActiveOrderStatus,
    AssetPerformanceRow,
    ClosedTradeSummary,
    TradingPerformanceSummary,
)
from src.sheets.formatter import _parse_sheet_datetime, _parse_sheet_number

DEFAULT_DB_PATH = ROOT_DIR / "data" / "orders.db"

VALID_STATUSES = {"Đang mở", "Chờ khớp", "Chốt lời", "Cắt lỗ", "Đóng tay", "Đã hủy"}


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
                    sheet_row_num INTEGER
                )
                """
            )
            conn.commit()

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

        if entry <= 0 or sl <= 0:
            raise ValueError("Entry và SL phải lớn hơn 0")

        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO orders (
                    order_time, symbol, timeframe, direction, status,
                    entry, sl, tp1, tp2, capital_usd, exit_price, pnl_usd, note, sheet_row_num
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
        }
        merged = dict(existing)
        for key, val in updates.items():
            if key not in allowed_fields:
                continue
            if key == "symbol" and val is not None:
                merged[key] = str(val).strip().upper()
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
            merged["pnl_usd"] = round(float(merged["capital_usd"]) * (move / float(merged["entry"])), 2)

        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE orders
                SET order_time = ?, symbol = ?, timeframe = ?, direction = ?, status = ?,
                    entry = ?, sl = ?, tp1 = ?, tp2 = ?, capital_usd = ?,
                    exit_price = ?, pnl_usd = ?, note = ?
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
            unreal_pnl: float | None = None
            unreal_r: float | None = None
            dist_entry: float | None = None
            dist_sl: float | None = None
            dist_tp1: float | None = None
            dist_tp2: float | None = None
            alert = "Theo dõi bình thường"

            if live is not None and entry > 0:
                dist_entry = ((live - entry) / entry) * 100.0
                sl_dist = abs(sl - entry)
                if status == "Đang mở":
                    raw_move = (entry - live) if is_short else (live - entry)
                    if capital is not None:
                        unreal_pnl = capital * (raw_move / entry)
                    if sl_dist > 0:
                        unreal_r = raw_move / sl_dist
                    dist_sl = ((sl - live) / live * 100.0) if is_short else ((live - sl) / live * 100.0)
                    if tp1 is not None:
                        dist_tp1 = ((live - tp1) / live * 100.0) if is_short else ((tp1 - live) / live * 100.0)
                    if tp2 is not None:
                        dist_tp2 = ((live - tp2) / live * 100.0) if is_short else ((tp2 - live) / live * 100.0)

                    if dist_sl <= 0:
                        alert = "CẢNH BÁO: Giá đã chạm/vượt SL!"
                    elif dist_sl <= 1.5:
                        alert = f"Cảnh báo: Chỉ cách SL {dist_sl:.2f}%"
                    elif dist_tp2 is not None and dist_tp2 <= 0:
                        alert = "TÍN HIỆU: Đã chạm vùng TP2!"
                    elif dist_tp1 is not None and dist_tp1 <= 0:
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
                )
            )
        return results

    def summarize_performance(self) -> TradingPerformanceSummary:
        """Aggregate closed/open/pending performance stats across all stored orders."""
        orders = self.list_orders()
        closed_trades: list[ClosedTradeSummary] = []
        by_asset_acc: dict[str, dict[str, Any]] = {}
        total_orders = 0
        open_orders = 0
        pending_orders = 0

        for o in reversed(orders):
            status = o["status"]
            if status == "Đã hủy":
                continue
            sym = str(o["symbol"]).upper()
            bucket = by_asset_acc.setdefault(
                sym,
                {"total": 0, "closed": 0, "open": 0, "pending": 0, "wins": 0, "losses": 0, "net_pnl": 0.0},
            )
            total_orders += 1
            bucket["total"] += 1
            if status == "Đang mở":
                open_orders += 1
                bucket["open"] += 1
                continue
            if status == "Chờ khớp":
                pending_orders += 1
                bucket["pending"] += 1
                continue
            pnl = float(o["pnl_usd"]) if o["pnl_usd"] is not None else 0.0
            bucket["closed"] += 1
            bucket["net_pnl"] += pnl
            if pnl > 0:
                bucket["wins"] += 1
            elif pnl < 0:
                bucket["losses"] += 1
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
            by_asset=by_asset_rows,
            recent_closed=list(reversed(closed_trades[-10:])),
        )
