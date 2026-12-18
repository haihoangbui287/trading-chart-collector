"""Unit tests for Gemini Free Tier advisor, web AI endpoints, and Telegram /ai integration."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from src.telegram.bot import TelegramBotPoller, TelegramNotifier
from src.web.auth import WebAuthManager
from src.web.gemini_ai import GeminiAdvisor, markdown_to_telegram_html
from src.web.orders_store import OrdersStore
from src.web.server import create_app
from src.web.state import MarketStateService


def test_markdown_to_telegram_html_escapes_and_formats() -> None:
    raw = "### 1. Nhịp thị trường\n* **BTC** > 45,000 & `RSI < 50`\n- Giữ **SL** chặt"
    out = markdown_to_telegram_html(raw)
    assert "<b>1. Nhịp thị trường</b>" in out
    assert "• <b>BTC</b> &gt; 45,000 &amp; <code>RSI &lt; 50</code>" in out
    assert "• Giữ <b>SL</b> chặt" in out


def test_gemini_advisor_fallback_cache_and_redaction() -> None:
    advisor = GeminiAdvisor(
        api_key="AQ.SECRET_TEST_KEY_12345",
        models=("m-fail", "m-ok"),
        cache_ttl_sec=120.0,
    )

    resp_fail = MagicMock(status_code=429, text="Quota exceeded for AQ.SECRET_TEST_KEY_12345")
    resp_ok = MagicMock(status_code=200)
    resp_ok.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "**BTC**: Xu hướng ổn định."}]}}]
    }

    with patch("src.web.gemini_ai.requests.post", side_effect=[resp_fail, resp_ok]) as mock_post:
        r1 = advisor.generate("test prompt", cache_key="market")
        assert r1["ok"] is True
        assert r1["model"] == "m-ok"
        assert r1["cached"] is False
        assert r1["calls_today"] == 1
        assert "BTC" in r1["text"]
        assert mock_post.call_count == 2

        # Second call within TTL hits cache (no extra network call)
        r2 = advisor.generate("test prompt", cache_key="market")
        assert r2["cached"] is True
        assert r2["model"] == "m-ok"
        assert mock_post.call_count == 2


def test_gemini_advisor_strips_thought_parts_and_uses_thinking_priority() -> None:
    advisor = GeminiAdvisor(api_key="AQ.TEST_KEY")
    assert advisor.model_chain[0] == "gemini-3-flash-preview"
    assert "gemini-3.8-flash" in advisor.model_chain
    assert "gemini-3.5-flash-lite" in advisor.model_chain

    resp_ok = MagicMock(status_code=200)
    resp_ok.json.return_value = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"thought": True, "text": "internal chain of thought should stay hidden"},
                        {"text": "**1. Nhịp thị trường:** Giữ kỷ luật quản trị rủi ro."},
                    ]
                }
            }
        ]
    }
    with patch("src.web.gemini_ai.requests.post", return_value=resp_ok):
        res = advisor.generate("snapshot", cache_key="thought-test", force=True)
        assert res["model"] == "gemini-3-flash-preview"
        assert "internal chain of thought" not in res["text"]
        assert "Nhịp thị trường" in res["text"]


def test_gemini_advisor_error_never_leaks_key() -> None:
    advisor = GeminiAdvisor(api_key="AQ.SUPER_SECRET_XYZ", models=("m-fail",))
    resp_fail = MagicMock(status_code=500, text="Bad key AQ.SUPER_SECRET_XYZ")
    with patch("src.web.gemini_ai.requests.post", return_value=resp_fail):
        try:
            advisor.generate("hi", cache_key="k")
            assert False, "Expected RuntimeError"
        except RuntimeError as exc:
            assert "AQ.SUPER_SECRET_XYZ" not in str(exc)
            assert "[REDACTED]" in str(exc)


def test_telegram_ai_command_routing() -> None:
    seen: list[str | None] = []

    def fake_ai(sym: str | None) -> str:
        seen.append(sym)
        return f"AI:{sym or 'MARKET'}"

    poller = TelegramBotPoller(
        notifier=TelegramNotifier(bot_token="x", chat_id="1"),
        state_provider=lambda: {"updated_at_local": "2026-12-18 10:00:00", "summaries": []},
        ai_handler=fake_ai,
    )
    assert poller.handle_command("/ai") == "AI:MARKET"
    assert poller.handle_command("/ai ant") == "AI:ANT"
    assert "/ai ANT" in poller.handle_command("/help")
    assert seen == [None, "ANT"]


def test_web_ai_endpoints_and_scheduled_briefing(tmp_path) -> None:
    store = OrdersStore(db_path=tmp_path / "orders.db")
    svc = MarketStateService(orders_store=store, enable_background=False)
    svc.gemini = GeminiAdvisor(api_key="AQ.MOCK_KEY", models=("gemini-3.5-flash-lite",))

    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "**1. Nhịp thị trường:** Tích cực."}]}}]
    }

    auth = WebAuthManager(config_path=tmp_path / "auth.json")
    app = create_app(service=svc, enable_background=False, auth_manager=auth)
    client = TestClient(app)

    status_res = client.get("/api/ai/status")
    assert status_res.status_code == 200
    assert status_res.json()["configured"] is True

    with patch("src.web.gemini_ai.requests.post", return_value=mock_resp):
        res = client.post("/api/ai/analyze", json={"force": True})
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        assert body["model"] == "gemini-3.5-flash-lite"
        assert "Nhịp thị trường" in body["text"]

    # Scheduled briefing fires once at 08:02 GMT+7 and skips repeat at 08:07 GMT+7
    svc.telegram = MagicMock(is_configured=True)
    if not svc.summaries:
        svc.summaries = [object()]  # type: ignore[list-item]
    with (
        patch.object(svc, "build_gemini_prompt", return_value="Mock market snapshot"),
        patch("src.web.gemini_ai.requests.post", return_value=mock_resp),
    ):
        tz = ZoneInfo("Asia/Bangkok")
        fired1 = svc._maybe_send_scheduled_ai_briefing(datetime(2026, 12, 18, 8, 2, tzinfo=tz))
        fired2 = svc._maybe_send_scheduled_ai_briefing(datetime(2026, 12, 18, 8, 7, tzinfo=tz))
        fired_evening = svc._maybe_send_scheduled_ai_briefing(datetime(2026, 12, 18, 20, 31, tzinfo=tz))
        assert fired1 is True
        assert fired2 is False
        assert fired_evening is True
        assert svc.telegram.send_message.call_count == 2
