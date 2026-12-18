"""Unit tests for multi-user account management, Admin/Viewer RBAC, and instant revocation."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from src.web.auth import WebAuthManager, hash_password
from src.web.orders_store import OrdersStore
from src.web.server import create_app
from src.web.state import MarketStateService


def _make_auth_app(tmp_path: Path) -> tuple[TestClient, WebAuthManager]:
    cfg_path = tmp_path / "auth_config.json"
    # Legacy single-owner format (exactly matching existing Oracle VPS file)
    cfg_path.write_text(
        json.dumps(
            {
                "enabled": True,
                "username": "haihoang",
                "password_hash": hash_password("ownerPass123"),
                "secret": "test-secret-0123456789abcdef",
                "updated_at": 1797000000,
            }
        ),
        encoding="utf-8",
    )
    auth = WebAuthManager(config_path=cfg_path)
    svc = MarketStateService(orders_store=OrdersStore(db_path=tmp_path / "orders.db"), enable_background=False)
    app = create_app(service=svc, enable_background=False, auth_manager=auth)
    return TestClient(app), auth


def test_admin_creates_viewer_enforces_rbac_and_revokes(tmp_path: Path) -> None:
    admin_client, auth = _make_auth_app(tmp_path)

    # Unauthenticated blocked
    assert admin_client.get("/api/snapshot").status_code == 401
    assert admin_client.get("/api/auth/users").status_code == 401

    # Primary owner logs in -> role=admin, is_primary=True
    res = admin_client.post("/api/auth/login", json={"username": "haihoang", "password": "ownerPass123"})
    assert res.status_code == 200
    st = admin_client.get("/api/auth/status").json()
    assert st["authenticated"] is True
    assert st["username"] == "haihoang"
    assert st["role"] == "admin"
    assert st["is_primary"] is True

    # Admin creates a viewer account
    cr = admin_client.post(
        "/api/auth/users",
        json={"username": "khach01", "password": "viewerPass99", "role": "viewer", "note": "Anh Nam"},
    )
    assert cr.status_code == 201
    assert len(cr.json()["users"]) == 2

    # Primary owner cannot be deleted, locked, or demoted
    assert admin_client.delete("/api/auth/users/haihoang").status_code == 400
    assert admin_client.patch("/api/auth/users/haihoang", json={"active": False}).status_code == 400
    assert admin_client.patch("/api/auth/users/haihoang", json={"role": "viewer"}).status_code == 400

    # Separate client logs in as viewer
    viewer_client = TestClient(admin_client.app)
    vres = viewer_client.post("/api/auth/login", json={"username": "khach01", "password": "viewerPass99"})
    assert vres.status_code == 200
    vst = viewer_client.get("/api/auth/status").json()
    assert vst["username"] == "khach01"
    assert vst["role"] == "viewer"
    assert vst["is_primary"] is False

    # Viewer CAN read dashboard endpoints
    assert viewer_client.get("/api/snapshot").status_code == 200
    assert viewer_client.get("/api/gemini-prompt").status_code == 200

    # Viewer CANNOT manage users, orders, settings, or Telegram
    assert viewer_client.get("/api/auth/users").status_code == 403
    assert viewer_client.post("/api/auth/users", json={"username": "x1", "password": "secret123"}).status_code == 403
    assert viewer_client.patch("/api/settings", json={"auto_execute": False}).status_code == 403
    assert viewer_client.post("/api/telegram/test", json={}).status_code == 403

    # Viewer CAN change their own password without touching owner's password
    cp = viewer_client.post(
        "/api/auth/change-password",
        json={"current_password": "viewerPass99", "new_password": "newViewer456"},
    )
    assert cp.status_code == 200
    assert auth.authenticate("haihoang", "ownerPass123")[0] is True
    assert auth.authenticate("khach01", "newViewer456")[0] is True

    # Admin locks viewer -> viewer's existing cookie is immediately revoked (401)!
    lk = admin_client.patch("/api/auth/users/khach01", json={"active": False})
    assert lk.status_code == 200
    assert viewer_client.get("/api/snapshot").status_code == 401
    assert auth.authenticate("khach01", "newViewer456")[0] is False

    # Admin unlocks & then deletes viewer
    assert admin_client.patch("/api/auth/users/khach01", json={"active": True}).status_code == 200
    assert admin_client.delete("/api/auth/users/khach01").status_code == 200
    assert len(auth.list_users()) == 1


def test_self_registration_approval_and_telegram_broadcast(tmp_path: Path) -> None:
    from unittest.mock import patch

    client, auth = _make_auth_app(tmp_path)
    svc = client.app.state.market_service
    svc.telegram.bot_token = "fake-token"
    svc.telegram.chat_id = "999000111"

    sent_calls: list[dict] = []

    def fake_call(method: str, payload: dict | None = None, timeout: float | None = None) -> dict:
        sent_calls.append({"method": method, "payload": dict(payload or {})})
        return {"ok": True, "result": {}}

    with patch.object(svc.telegram, "_call", side_effect=fake_call):
        # 1. Guest self-registers with Telegram Chat ID (no login needed)
        reg_res = client.post(
            "/api/auth/register",
            json={
                "username": "namtrader",
                "password": "myPassword99",
                "note": "Anh Nam",
                "telegram_chat_id": "555888777",
            },
        )
        assert reg_res.status_code == 201
        # Admin got a Telegram alert with Approve/Reject inline buttons (NOT broadcast to others)
        assert len(sent_calls) == 1
        assert sent_calls[0]["payload"]["chat_id"] == "999000111"
        assert "reply_markup" in sent_calls[0]["payload"]
        assert "namtrader" in sent_calls[0]["payload"]["text"]

        # 2. Pending guest cannot log in yet
        login_pending = client.post("/api/auth/login", json={"username": "namtrader", "password": "myPassword99"})
        assert login_pending.status_code == 401
        assert "chờ quản trị viên phê duyệt" in login_pending.json()["detail"]

        # 3. Admin approves directly via Telegram inline button callback `reg:approve:viewer:namtrader`
        cb_res = svc.handle_telegram_callback("reg:approve:viewer:namtrader")
        assert cb_res["ok"] is True
        assert cb_res["clear_buttons"] is True
        # Guest immediately received Welcome message on their Telegram Chat ID 555888777
        assert sent_calls[-1]["payload"]["chat_id"] == "555888777"
        assert "ĐÃ ĐƯỢC DUYỆT" in sent_calls[-1]["payload"]["text"]

        # 4. Now guest can log in cleanly as viewer
        guest_client = TestClient(client.app)
        login_ok = guest_client.post("/api/auth/login", json={"username": "namtrader", "password": "myPassword99"})
        assert login_ok.status_code == 200
        assert guest_client.get("/api/auth/status").json()["role"] == "viewer"

        # 5. Broadcast alert goes to BOTH owner (with buttons) AND approved subscriber (clean copy, NO buttons!)
        sent_calls.clear()
        svc.telegram.send_message(
            "🎯 <b>TÍN HIỆU TP1</b>",
            reply_markup={"inline_keyboard": [[{"text": "✅ Chốt", "callback_data": "ord:tp1:1"}]]},
        )
        assert len(sent_calls) == 2
        by_cid = {c["payload"]["chat_id"]: c["payload"] for c in sent_calls}
        assert "reply_markup" in by_cid["999000111"]
        assert "reply_markup" not in by_cid["555888777"]
        assert "TÍN HIỆU TP1" in by_cid["555888777"]["text"]

