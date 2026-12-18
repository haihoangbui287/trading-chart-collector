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
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from src.config import load_config
from src.sheets.webhook_client import AppsScriptWebhookClient
from src.telegram.bot import format_orders_html, format_summary_html
from src.web.auth import SESSION_COOKIE_NAME, WebAuthManager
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


class AiAnalyzeRequest(BaseModel):
    symbol: str | None = Field(default=None, max_length=20)
    force: bool = False


class SettingsUpdateRequest(BaseModel):
    auto_execute: bool | None = None
    auto_signal_bot: bool | None = None
    auto_short_bot: bool | None = None
    auto_five_strategies: bool | None = None
    auto_trail_pending: bool | None = None
    auto_soft_sl: bool | None = None
    reset_circuit_breaker: bool | None = None
    max_open_positions: int | None = Field(default=None, ge=1, le=15)


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=60)
    password: str = Field(..., min_length=1, max_length=200)
    remember: bool = True


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=200)
    new_password: str = Field(..., min_length=6, max_length=200)
    new_username: str | None = Field(default=None, min_length=2, max_length=40)


class RegisterRequest(BaseModel):
    username: str = Field(..., min_length=2, max_length=40)
    password: str = Field(..., min_length=6, max_length=200)
    note: str = Field(default="", max_length=120)
    telegram_chat_id: str = Field(default="", max_length=32)


class CreateUserRequest(BaseModel):
    username: str = Field(..., min_length=2, max_length=40)
    password: str = Field(..., min_length=6, max_length=200)
    role: str = Field(default="viewer")
    note: str = Field(default="", max_length=120)
    telegram_chat_id: str = Field(default="", max_length=32)
    telegram_enabled: bool | None = None


class ApproveUserRequest(BaseModel):
    role: str = Field(default="viewer")
    telegram_enabled: bool | None = None


class UpdateUserRequest(BaseModel):
    password: str | None = Field(default=None, min_length=6, max_length=200)
    role: str | None = None
    active: bool | None = None
    note: str | None = Field(default=None, max_length=120)
    telegram_chat_id: str | None = Field(default=None, max_length=32)
    telegram_enabled: bool | None = None


_PUBLIC_EXACT_PATHS = frozenset({
    "/login",
    "/api/auth/login",
    "/api/auth/register",
    "/api/auth/logout",
    "/api/auth/status",
    "/api/auth/bot-info",
    "/api/health",
})

_VIEWER_ALLOWED_WRITE_PATHS = frozenset({
    "/api/auth/logout",
    "/api/auth/change-password",
    "/api/ai/analyze",
})


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip() or "unknown"
    return request.client.host if request.client else "unknown"


def create_app(
    service: MarketStateService | None = None,
    enable_background: bool = True,
    auth_manager: WebAuthManager | None = None,
) -> FastAPI:
    """Create configured FastAPI app (accepts injected service & auth manager for unit tests)."""
    state_service = service or MarketStateService(config=load_config(), enable_background=enable_background)
    auth = auth_manager or WebAuthManager()
    state_service.attach_auth_manager(auth)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        state_service.start()
        try:
            yield
        finally:
            state_service.stop()

    app = FastAPI(title="Trading Desk Realtime", version="1.0.0", lifespan=lifespan)
    app.state.market_service = state_service
    app.state.auth_manager = auth

    @app.middleware("http")
    async def auth_gate_middleware(request: Request, call_next):
        if not auth.is_enabled:
            request.state.auth_user = auth.username
            request.state.auth_role = "admin"
            request.state.auth_is_primary = True
            return await call_next(request)

        token = request.cookies.get(SESSION_COOKIE_NAME)
        session = auth.verify_session(token)
        request.state.auth_user = session["username"] if session else None
        request.state.auth_role = session["role"] if session else None
        request.state.auth_is_primary = bool(session.get("is_primary", False)) if session else False

        path = request.url.path
        if path in _PUBLIC_EXACT_PATHS:
            return await call_next(request)

        if session:
            if (
                session["role"] != "admin"
                and request.method in {"POST", "PUT", "PATCH", "DELETE"}
                and path not in _VIEWER_ALLOWED_WRITE_PATHS
            ):
                return JSONResponse(
                    {"detail": "Tài khoản chỉ có quyền xem (Viewer), không được chỉnh sửa lệnh hoặc cấu hình bot."},
                    status_code=403,
                )
            return await call_next(request)

        if path.startswith("/api/") or path.startswith("/static/"):
            return JSONResponse(
                {"detail": "Vui lòng đăng nhập để truy cập."},
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )
        return RedirectResponse(url="/login", status_code=302, headers={"Cache-Control": "no-store"})

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request) -> Any:
        if (not auth.is_enabled) or getattr(request.state, "auth_user", None):
            return RedirectResponse(url="/", status_code=302)
        login_path = STATIC_DIR / "login.html"
        if not login_path.exists():
            return HTMLResponse("<h1>Trang đăng nhập chưa được khởi tạo</h1>", status_code=503)
        return FileResponse(login_path, headers={"Cache-Control": "no-store"})

    @app.get("/api/auth/bot-info")
    def auth_bot_info() -> dict[str, Any]:
        return {
            "telegram_bot_username": state_service.bot_poller.bot_username or "",
            "telegram_configured": state_service.telegram.is_configured,
        }

    @app.get("/api/auth/status")
    def auth_status(request: Request) -> dict[str, Any]:
        user = getattr(request.state, "auth_user", None)
        role = getattr(request.state, "auth_role", None)
        is_primary = bool(getattr(request.state, "auth_is_primary", False))
        is_admin = (not auth.is_enabled) or (role == "admin")
        pending_count = len(auth.list_pending_users()) if (user and is_admin) else 0
        return {
            "enabled": auth.is_enabled,
            "authenticated": bool(user) if auth.is_enabled else True,
            "username": user if (user or not auth.is_enabled) else None,
            "role": role if (user or not auth.is_enabled) else None,
            "is_primary": is_primary if (user or not auth.is_enabled) else False,
            "pending_count": pending_count,
        }

    @app.post("/api/auth/register")
    async def auth_register(body: RegisterRequest, request: Request) -> JSONResponse:
        ip = _client_ip(request)
        ok, info = auth.register_user(
            username=body.username,
            password=body.password,
            note=body.note,
            telegram_chat_id=body.telegram_chat_id,
            client_ip=ip,
        )
        if not ok:
            return JSONResponse({"detail": str(info)}, status_code=400)
        site_url = str(request.base_url).rstrip("/")
        await asyncio.to_thread(state_service.notify_admin_new_registration, info, site_url)
        return JSONResponse(
            {
                "ok": True,
                "user": info,
                "message": "Đã gửi yêu cầu đăng ký! Vui lòng chờ quản trị viên phê duyệt.",
            },
            status_code=201,
        )

    @app.post("/api/auth/login")
    def auth_login(body: LoginRequest, request: Request) -> JSONResponse:
        ip = _client_ip(request)
        limited, retry_after = auth.is_rate_limited(ip)
        if limited:
            return JSONResponse(
                {"detail": f"Đăng nhập sai quá nhiều lần. Vui lòng thử lại sau {retry_after} giây."},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
        ok, info = auth.authenticate(body.username, body.password, client_ip=ip)
        if not ok:
            return JSONResponse({"detail": info}, status_code=401)
        token, ttl_sec = auth.create_session_token(info, remember=body.remember)
        resp = JSONResponse({"ok": True, "username": info})
        resp.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            max_age=ttl_sec,
            httponly=True,
            samesite="lax",
            path="/",
            secure=request.url.scheme == "https",
        )
        return resp

    @app.post("/api/auth/logout")
    def auth_logout() -> JSONResponse:
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        return resp

    @app.post("/api/auth/change-password")
    def auth_change_password(body: ChangePasswordRequest, request: Request) -> JSONResponse:
        actor = getattr(request.state, "auth_user", None)
        if auth.is_enabled and not actor:
            return JSONResponse({"detail": "Vui lòng đăng nhập trước."}, status_code=401)
        ok, info = auth.change_password(
            current_password=body.current_password,
            new_password=body.new_password,
            new_username=body.new_username,
            actor_username=actor,
        )
        if not ok:
            return JSONResponse({"detail": info}, status_code=400)
        token, ttl_sec = auth.create_session_token(info, remember=True)
        resp = JSONResponse({"ok": True, "username": info, "message": "Đã cập nhật mật khẩu thành công."})
        resp.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            max_age=ttl_sec,
            httponly=True,
            samesite="lax",
            path="/",
            secure=request.url.scheme == "https",
        )
        return resp

    def _require_admin(request: Request) -> None:
        if auth.is_enabled and getattr(request.state, "auth_role", None) != "admin":
            raise HTTPException(status_code=403, detail="Chỉ tài khoản Quản trị (Admin) mới có quyền quản lý người dùng.")

    @app.get("/api/auth/users")
    def auth_list_users(request: Request) -> dict[str, Any]:
        _require_admin(request)
        return {"users": auth.list_users()}

    @app.post("/api/auth/users")
    async def auth_create_user(body: CreateUserRequest, request: Request) -> JSONResponse:
        _require_admin(request)
        ok, info = auth.create_user(
            username=body.username,
            password=body.password,
            role=body.role,
            note=body.note,
            telegram_chat_id=body.telegram_chat_id,
            telegram_enabled=body.telegram_enabled,
        )
        if not ok:
            return JSONResponse({"detail": str(info)}, status_code=400)
        if info.get("telegram_chat_id") and info.get("telegram_enabled"):
            site_url = str(request.base_url).rstrip("/")
            await asyncio.to_thread(state_service.notify_user_approved, info, site_url)
        return JSONResponse(
            {"ok": True, "user": info, "users": auth.list_users(), "message": f"Đã tạo tài khoản '{info['username']}'."},
            status_code=201,
        )

    @app.post("/api/auth/users/{username}/approve")
    async def auth_approve_user(username: str, request: Request, body: ApproveUserRequest | None = None) -> JSONResponse:
        _require_admin(request)
        role = body.role if body else "viewer"
        tg_en = body.telegram_enabled if body else None
        ok, info = auth.approve_user(username=username, role=role, telegram_enabled=tg_en)
        if not ok:
            return JSONResponse({"detail": str(info)}, status_code=400)
        site_url = str(request.base_url).rstrip("/")
        notified = await asyncio.to_thread(state_service.notify_user_approved, info, site_url)
        return JSONResponse(
            {
                "ok": True,
                "user": info,
                "telegram_notified": notified,
                "users": auth.list_users(),
                "message": f"Đã duyệt tài khoản '{info['username']}'."
                + (" Đã gửi thông báo Telegram cho khách." if notified else ""),
            }
        )

    @app.post("/api/auth/users/{username}/reject")
    async def auth_reject_user(username: str, request: Request) -> JSONResponse:
        _require_admin(request)
        ok, info = auth.reject_user(username)
        if not ok:
            return JSONResponse({"detail": str(info)}, status_code=400)
        cid = str(info.get("telegram_chat_id") or "").strip() if isinstance(info, dict) else ""
        if cid and state_service.telegram.has_token:
            try:
                await asyncio.to_thread(
                    state_service.telegram.send_message,
                    f"❌ Yêu cầu đăng ký tài khoản <b>{info['username']}</b> trên Trading Desk 24/7 đã không được phê duyệt.",
                    cid,
                    "HTML",
                    False,
                    None,
                    False,
                )
            except Exception:
                pass
        return JSONResponse(
            {
                "ok": True,
                "users": auth.list_users(),
                "message": f"Đã từ chối yêu cầu đăng ký '{username}'.",
            }
        )

    @app.patch("/api/auth/users/{username}")
    def auth_update_user(username: str, body: UpdateUserRequest, request: Request) -> JSONResponse:
        _require_admin(request)
        ok, info = auth.update_user(
            username=username,
            password=body.password,
            role=body.role,
            active=body.active,
            note=body.note,
            telegram_chat_id=body.telegram_chat_id,
            telegram_enabled=body.telegram_enabled,
        )
        if not ok:
            return JSONResponse({"detail": str(info)}, status_code=400)
        return JSONResponse({"ok": True, "user": info, "users": auth.list_users()})

    @app.delete("/api/auth/users/{username}")
    def auth_delete_user(username: str, request: Request) -> JSONResponse:
        _require_admin(request)
        ok, msg = auth.delete_user(username)
        if not ok:
            return JSONResponse({"detail": msg}, status_code=400)
        return JSONResponse({"ok": True, "message": msg, "users": auth.list_users()})

    @app.get("/", response_class=HTMLResponse)
    async def index() -> Any:
        index_path = STATIC_DIR / "index.html"
        if not index_path.exists():
            return HTMLResponse("<h1>Trading Desk UI chưa được khởi tạo</h1>", status_code=503)
        return FileResponse(index_path, headers={"Cache-Control": "no-cache"})

    @app.get("/api/health")
    def health(request: Request) -> dict[str, Any]:
        payload = state_service.get_health_payload()
        if auth.is_enabled and not getattr(request.state, "auth_user", None):
            return {
                "ok": payload.get("ok", True),
                "assets_ok": payload.get("assets_ok", 0),
                "assets_total": payload.get("assets_total", 0),
                "refresh_in_progress": payload.get("refresh_in_progress", False),
                "auth_required": True,
            }
        return payload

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

    @app.get("/api/ai/status")
    def ai_status() -> dict[str, Any]:
        return state_service.gemini.get_status()

    @app.post("/api/ai/analyze")
    async def ai_analyze(body: AiAnalyzeRequest | None = None) -> dict[str, Any]:
        if not state_service.gemini.is_configured:
            raise HTTPException(
                status_code=400,
                detail="Chưa cấu hình GEMINI_API_KEY trong file .env trên máy chủ.",
            )
        sym = (body.symbol.strip().upper() if body and body.symbol else None) or None
        force = bool(body.force) if body else False
        try:
            if sym:
                return await asyncio.to_thread(state_service.run_ai_asset_analysis, sym, force)
            return await asyncio.to_thread(state_service.run_ai_market_analysis, force)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc).strip("'"))
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Lỗi gọi Gemini AI: {exc}")

    @app.post("/api/ai/send-telegram")
    async def ai_send_telegram() -> dict[str, Any]:
        if not state_service.gemini.is_configured:
            raise HTTPException(status_code=400, detail="Chưa cấu hình GEMINI_API_KEY trên máy chủ.")
        if not state_service.telegram.is_configured:
            raise HTTPException(status_code=400, detail="Chưa cấu hình Telegram Bot.")
        try:
            res = await asyncio.to_thread(
                state_service.send_ai_briefing_to_telegram,
                "BẢN TIN PHÂN TÍCH AI (THEO YÊU CẦU)",
                False,
            )
            return {"ok": True, "message": f"Đã gửi bản tin AI ({res['model']}) sang Telegram.", **res}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Không gửi được bản tin AI sang Telegram: {exc}")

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
