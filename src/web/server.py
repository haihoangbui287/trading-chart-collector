"""FastAPI server for the Realtime Trading Desk Web Dashboard & Telegram Bot."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from src.config import load_config
from src.sheets.webhook_client import AppsScriptWebhookClient
from src.telegram.bot import format_orders_html, format_summary_html
from src.web.state import MarketStateService

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("trading_web")

STATIC_DIR = Path(__file__).resolve().parent / "static"


class OrderCreateRequest(BaseModel):
    symbol: str = Field(..., min_length=1, max_length=20)
    timeframe: str = Field(default="4H")
    direction: str = Field(default="Long")
    status: str = Field(default="Đang mở")
    entry: float = Field(..., gt=0)
    sl: float = Field(..., gt=0)
    tp1: float | None = None
    tp2: float | None = None
    capital_usd: float | None = None
    note: str = ""
    order_time: str | None = None
    strategy: str | None = None


class OrderUpdateRequest(BaseModel):
    symbol: str | None = None
    timeframe: str | None = None
    direction: str | None = None
    status: str | None = None
    entry: float | None = None
    sl: float | None = None
    tp1: float | None = None
    tp2: float | None = None
    capital_usd: float | None = None
    exit_price: float | None = None
    pnl_usd: float | None = None
    note: str | None = None
    strategy: str | None = None


class TelegramTestRequest(BaseModel):
    message: str | None = None


class SettingsUpdateRequest(BaseModel):
    auto_execute: bool | None = None
    auto_signal_bot: bool | None = None
    auto_short_bot: bool | None = None
    auto_five_strategies: bool | None = None
    auto_trail_pending: bool | None = None
    auto_soft_sl: bool | None = None
    reset_circuit_breaker: bool | None = None
    max_open_positions: int | None = Field(default=None, ge=1, le=15)


def create_app(service: MarketStateService | None = None, enable_background: bool = True) -> FastAPI:
    """Create configured FastAPI app (accepts injected service for unit tests)."""
    state_service = service or MarketStateService(config=load_config(), enable_background=enable_background)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        state_service.start()
        try:
            yield
        finally:
            state_service.stop()

    app = FastAPI(title="Trading Desk Realtime", version="1.0.0", lifespan=lifespan)
    app.state.market_service = state_service

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", response_class=HTMLResponse)
    async def index() -> Any:
        index_path = STATIC_DIR / "index.html"
        if not index_path.exists():
            return HTMLResponse("<h1>Trading Desk UI chưa được khởi tạo</h1>", status_code=503)
        return FileResponse(index_path)

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return state_service.get_health_payload()

    @app.get("/api/snapshot")
    def snapshot() -> dict[str, Any]:
        return state_service.get_snapshot_payload()

    @app.get("/api/asset/{symbol}")
    def asset_detail(symbol: str) -> dict[str, Any]:
        detail = state_service.get_asset_detail(symbol)
        if detail is None:
            raise HTTPException(status_code=404, detail=f"Không tìm thấy dữ liệu cho mã {symbol}")
        return detail

    @app.post("/api/refresh")
    def trigger_refresh() -> dict[str, Any]:
        threading.Thread(target=state_service.run_full_refresh, daemon=True).start()
        return {
            "ok": True,
            "message": f"Đã kích hoạt làm mới toàn bộ {len(state_service.config.assets)} mã & chỉ số vĩ mô.",
        }

    @app.get("/api/bot/insight")
    def bot_insight() -> dict[str, Any]:
        snap = state_service.get_snapshot_payload()
        return {"bot_insight": snap["bot_insight"], "settings": snap["settings"]}

    @app.get("/api/review-2026")
    def review_2026() -> dict[str, Any]:
        return state_service.get_year_end_review()

    @app.get("/api/gemini-prompt")
    def gemini_prompt() -> dict[str, str]:
        return {"prompt": state_service.build_gemini_prompt()}

    @app.get("/api/stream")
    async def sse_stream(request: Request) -> StreamingResponse:
        async def event_gen():
            last_ver = -1
            while True:
                if await request.is_disconnected():
                    break
                payload = await asyncio.to_thread(state_service.get_snapshot_payload)
                ver = payload["version"]
                if ver != last_ver:
                    last_ver = ver
                    light = {
                        "version": ver,
                        "updated_at_local": payload["updated_at_local"],
                        "price_updated_at_local": payload["price_updated_at_local"],
                        "live_prices": payload["live_prices"],
                        "active_orders": payload["active_orders"],
                        "all_orders": payload["all_orders"],
                        "performance": payload["performance"],
                        "execution_events": payload["execution_events"],
                        "settings": payload["settings"],
                        "portfolio_heat": payload["portfolio_heat"],
                        "bot_insight": payload["bot_insight"],
                        "sheet_sync": payload.get("sheet_sync"),
                        "refresh_in_progress": payload["refresh_in_progress"],
                    }
                    yield f"event: tick\ndata: {json.dumps(light, ensure_ascii=False)}\n\n"
                else:
                    yield ": keepalive\n\n"
                await asyncio.sleep(2.5)

        return StreamingResponse(
            event_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/orders")
    def list_orders() -> dict[str, Any]:
        snap = state_service.get_snapshot_payload()
        return {
            "active_orders": snap["active_orders"],
            "all_orders": snap["all_orders"],
            "execution_events": snap["execution_events"],
            "settings": snap["settings"],
            "performance": snap["performance"],
            "portfolio_heat": snap["portfolio_heat"],
            "bot_insight": snap["bot_insight"],
        }

    @app.get("/api/settings")
    def get_settings() -> dict[str, Any]:
        return state_service.orders_store.get_settings()

    @app.patch("/api/settings")
    def update_settings(body: SettingsUpdateRequest) -> dict[str, Any]:
        raw = body.model_dump()
        updates = {k: v for k, v in raw.items() if v is not None and k != "reset_circuit_breaker"}
        if raw.get("reset_circuit_breaker"):
            updates["circuit_breaker_reset_at"] = state_service._now_local_str()
        updated = state_service.orders_store.update_settings(updates)
        if updated.get("auto_execute"):
            state_service._process_auto_trades()
        if updated.get("auto_signal_bot") or updated.get("auto_short_bot") or updated.get("auto_five_strategies"):
            state_service._evaluate_auto_signals()
        state_service.mark_sheet_dirty()
        return {"ok": True, "settings": updated}

    @app.post("/api/orders/process-auto")
    def trigger_auto_process() -> dict[str, Any]:
        exec_events = state_service._process_auto_trades()
        sig_events = state_service._evaluate_auto_signals()
        return {"ok": True, "executions": exec_events, "signals": sig_events}

    @app.post("/api/orders")
    def create_order(body: OrderCreateRequest) -> dict[str, Any]:
        try:
            created = state_service.orders_store.create_order(body.model_dump())
            state_service.mark_sheet_dirty()
            return {"ok": True, "order": created}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.patch("/api/orders/{order_id}")
    def update_order(order_id: int, body: OrderUpdateRequest) -> dict[str, Any]:
        updates = {k: v for k, v in body.model_dump().items() if v is not None}
        try:
            updated = state_service.orders_store.update_order(order_id, updates)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not updated:
            raise HTTPException(status_code=404, detail="Không tìm thấy lệnh.")
        state_service.mark_sheet_dirty()
        return {"ok": True, "order": updated}

    @app.delete("/api/orders/{order_id}")
    def delete_order(order_id: int) -> dict[str, Any]:
        deleted = state_service.orders_store.delete_order(order_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Không tìm thấy lệnh.")
        state_service.mark_sheet_dirty()
        return {"ok": True}

    @app.post("/api/orders/sync-sheet-push")
    def sync_orders_to_sheet() -> dict[str, Any]:
        if not AppsScriptWebhookClient.is_configured():
            raise HTTPException(
                status_code=400,
                detail="Chưa cấu hình APPS_SCRIPT_WEBHOOK_URL và APPS_SCRIPT_SECRET trong biến môi trường.",
            )
        res = state_service.sync_bot_state_to_sheet(force_empty=False)
        if not res.get("ok"):
            raise HTTPException(status_code=502, detail=f"Không đẩy được lên Google Sheet: {res.get('error')}")
        return res

    @app.post("/api/orders/sync-sheet")
    def sync_orders_from_sheet() -> dict[str, Any]:
        if not AppsScriptWebhookClient.is_configured():
            raise HTTPException(
                status_code=400,
                detail="Chưa cấu hình APPS_SCRIPT_WEBHOOK_URL và APPS_SCRIPT_SECRET trong biến môi trường.",
            )
        try:
            restored = state_service.restore_bot_state_from_sheet(only_if_empty=False)
            client = AppsScriptWebhookClient()
            rows = client.read_journal_rows(state_service.config.journal_sheet_name)
            imported_journal = state_service.orders_store.import_from_sheet_rows(rows)
            pushed = state_service.sync_bot_state_to_sheet(force_empty=False)
            return {
                "ok": True,
                "restored_orders": restored.get("restored_orders", 0),
                "imported": imported_journal + restored.get("restored_orders", 0),
                "total_sheet_rows": len(rows),
                "pushed_orders": pushed.get("synced_orders", 0),
                "synced_at": pushed.get("synced_at", ""),
            }
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Không đồng bộ được Google Sheet: {exc}")

    @app.post("/api/telegram/test")
    async def telegram_test(body: TelegramTestRequest | None = None) -> dict[str, Any]:
        if not state_service.telegram.is_configured:
            raise HTTPException(
                status_code=400,
                detail="Chưa cấu hình TELEGRAM_BOT_TOKEN và TELEGRAM_CHAT_ID trong file .env.",
            )
        msg = (body.message if body and body.message else None) or (
            "✅ <b>Kết nối Telegram Bot Trading Desk thành công!</b>\n"
            "Hệ thống đã sẵn sàng gửi cảnh báo SL/TP/Entry tức thời và nhận lệnh <code>/tomtat</code>, <code>/gia ANT</code>, <code>/lenh</code>."
        )
        try:
            state_service.telegram.send_message(msg)
            return {"ok": True, "message": "Đã gửi tin nhắn kiểm tra tới Telegram."}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Lỗi gửi Telegram: {exc}")

    @app.post("/api/telegram/send-summary")
    async def telegram_send_summary() -> dict[str, Any]:
        if not state_service.telegram.is_configured:
            raise HTTPException(
                status_code=400,
                detail="Chưa cấu hình TELEGRAM_BOT_TOKEN và TELEGRAM_CHAT_ID trong file .env.",
            )
        bot_state = state_service.get_bot_state()
        try:
            text = format_summary_html(
                bot_state["summaries"],
                bot_state["sentiment"],
                bot_state["macro_snapshots"],
                bot_state["updated_at_local"],
            )
            state_service.telegram.send_message(text)
            if bot_state["active_orders"]:
                state_service.telegram.send_message(
                    format_orders_html(bot_state["active_orders"], bot_state["updated_at_local"])
                )
            return {"ok": True, "message": "Đã gửi báo cáo thị trường & lệnh sang Telegram."}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Lỗi gửi Telegram: {exc}")

    return app


def main() -> None:
    load_config()
    host = os.getenv("WEB_HOST", "0.0.0.0")
    port = int(os.getenv("WEB_PORT") or os.getenv("PORT") or "8000")
    app = create_app(enable_background=True)
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
