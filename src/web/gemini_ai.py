"""Gemini Free Tier API client for live web market analysis and Telegram AI briefings."""

from __future__ import annotations

import html
import logging
import os
import re
import threading
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger(__name__)

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

DEFAULT_MODEL_CHAIN: tuple[str, ...] = (
    "gemini-3-flash-preview",
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3.1-flash-lite",
)

MARKET_SYSTEM_INSTRUCTION = (
    "Bạn là chuyên gia phân tích giao dịch định lượng thực chiến (Crypto, Cổ phiếu Mỹ, Vàng XAUT & Cổ phiếu VN) "
    "cho hệ thống Trading Desk 24/7.\n"
    "Nguyên tắc bắt buộc:\n"
    "1. Chỉ sử dụng đúng số liệu sống (giá, Volume, điểm hội tụ, RSI, SL/TP, lệnh đang mở) được cung cấp — TUYỆT ĐỐI không bịa số.\n"
    "2. Tuân thủ kỷ luật quản trị rủi ro: Risk cố định $100 (khung 4H/1D) hoặc $50 (khung ngắn 15p–1H), R:R >= 2.0.\n"
    "3. Trả lời bằng tiếng Việt ngắn gọn, súc tích, đi thẳng vào hành động (dùng gạch đầu dòng, in đậm ý chính).\n"
    "4. Kết cấu chuẩn 4 phần ngắn:\n"
    "   - **1. Nhịp thị trường & Vĩ mô:** 2–3 dòng tóm tắt xu hướng chung, dòng tiền và tâm lý.\n"
    "   - **2. Soát các lệnh đang mở:** Nêu rõ lệnh nào đang đẹp (giữ/dời SL về BE), lệnh nào rủi ro cần canh chốt/cắt sớm.\n"
    "   - **3. Top 1–2 kèo sáng nhất (hoặc đứng ngoài):** Ghi rõ chiều, vùng Entry, SL, TP1 và lý do kỹ thuật.\n"
    "   - **4. Cảnh báo kỷ luật:** 1–2 dòng lưu ý Portfolio Heat / Circuit Breaker / rủi ro đảo chiều."
)

ASSET_SYSTEM_INSTRUCTION = (
    "Bạn là chuyên gia phân tích kỹ thuật đa khung cho Trading Desk 24/7.\n"
    "Chỉ dùng đúng dữ liệu được cung cấp, KHÔNG bịa giá hay tin tức. Trả lời tiếng Việt ngắn gọn, súc tích (~150–250 từ) theo 4 mục:\n"
    "1. **Cấu trúc đa khung (1W/1D/4H/1H/15M):** Đồng thuận hay phân kỳ? Dòng tiền Volume thế nào?\n"
    "2. **Mốc kỹ thuật trọng yếu:** Hỗ trợ, Kháng cự, EMA20/50, RSI.\n"
    "3. **Trạng thái lệnh hiện tại** (nếu đang có lệnh mở/chờ) hoặc **Kịch bản hành động:** Long / Short / Đứng ngoài, vùng Entry – SL – TP1 rõ ràng.\n"
    "4. **Rủi ro cần tránh:** 1–2 câu ngắn gọn."
)


def _redact_key(text: str, api_key: str) -> str:
    if api_key and api_key in text:
        return text.replace(api_key, "[REDACTED]")
    return text


def markdown_to_telegram_html(md: str) -> str:
    """Convert lightweight Gemini Markdown into Telegram-safe HTML."""
    escaped = html.escape(str(md or "").strip())
    # Headings like ### Title -> bold line
    escaped = re.sub(r"^#{1,4}\s+(.+)$", r"<b>\1</b>", escaped, flags=re.MULTILINE)
    # Inline code `...`
    escaped = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", escaped)
    # Bold **...**
    escaped = re.sub(r"\*\*([^\n*]+?)\*\*", r"<b>\1</b>", escaped)
    # Clean markdown bullet "* " -> "• "
    escaped = re.sub(r"^\s*[\*\-]\s+", "• ", escaped, flags=re.MULTILINE)
    return escaped


class GeminiAdvisor:
    """Thread-safe Gemini Free Tier client with model fallback, short TTL cache, and daily quota tracking."""

    def __init__(
        self,
        api_key: str | None = None,
        models: list[str] | tuple[str, ...] | None = None,
        timezone_name: str = "Asia/Bangkok",
        timeout: float = 20.0,
        cache_ttl_sec: float = 180.0,
    ) -> None:
        self._explicit_key = api_key
        self.timezone_name = timezone_name
        self.timeout = timeout
        self.cache_ttl_sec = max(0.0, float(cache_ttl_sec))
        self._explicit_models = tuple(models) if models else None

        self._lock = threading.Lock()
        self._cache: dict[str, dict[str, Any]] = {}
        self._day_key: str = ""
        self._calls_today: int = 0
        self._last_model: str = ""
        self._last_generated_at: str = ""
        self._last_error: str = ""

    @property
    def api_key(self) -> str:
        if self._explicit_key is not None:
            return self._explicit_key.strip()
        return os.getenv("GEMINI_API_KEY", "").strip()

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)

    @property
    def model_chain(self) -> tuple[str, ...]:
        if self._explicit_models:
            return self._explicit_models
        env_raw = os.getenv("GEMINI_MODEL", "").strip()
        if env_raw:
            custom = [m.strip() for m in env_raw.split(",") if m.strip()]
            merged: list[str] = []
            for m in (*custom, *DEFAULT_MODEL_CHAIN):
                if m not in merged:
                    merged.append(m)
            return tuple(merged)
        return DEFAULT_MODEL_CHAIN

    def _now_local(self) -> datetime:
        return datetime.now(ZoneInfo(self.timezone_name))

    def _bump_usage_locked(self, model_name: str, ts_str: str) -> None:
        today = ts_str[:10]
        if self._day_key != today:
            self._day_key = today
            self._calls_today = 0
        self._calls_today += 1
        self._last_model = model_name
        self._last_generated_at = ts_str
        self._last_error = ""

    def get_status(self) -> dict[str, Any]:
        now_day = self._now_local().strftime("%Y-%m-%d")
        with self._lock:
            calls_today = self._calls_today if self._day_key == now_day else 0
            return {
                "configured": self.is_configured,
                "primary_model": self.model_chain[0] if self.model_chain else "",
                "fallback_models": list(self.model_chain),
                "calls_today": calls_today,
                "last_model": self._last_model,
                "last_generated_at": self._last_generated_at,
                "last_error": self._last_error,
            }

    def _call_model(
        self,
        model: str,
        prompt: str,
        system_instruction: str,
        max_output_tokens: int = 1200,
        temperature: float = 0.3,
    ) -> str:
        key = self.api_key
        if not key:
            raise ValueError("Chưa cấu hình GEMINI_API_KEY trong file .env trên máy chủ.")

        url = GEMINI_API_BASE.format(model=model)
        payload: dict[str, Any] = {
            "system_instruction": {"parts": [{"text": system_instruction}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_output_tokens,
            },
        }
        # Prefer x-goog-api-key header so keys stay out of query strings/logs;
        # fall back to query param only if Google rejects header auth for AQ.* keys.
        resp = requests.post(
            url,
            headers={"Content-Type": "application/json", "x-goog-api-key": key},
            json=payload,
            timeout=self.timeout,
        )
        if resp.status_code in (400, 401, 403):
            resp_q = requests.post(
                f"{url}?key={key}",
                headers={"Content-Type": "application/json"},
                json=payload,
                timeout=self.timeout,
            )
            if resp_q.status_code == 200 or resp_q.status_code in (404, 429, 503):
                resp = resp_q

        if resp.status_code != 200:
            snippet = _redact_key(resp.text[:260].replace("\n", " "), key)
            raise RuntimeError(f"HTTP {resp.status_code} ({model}): {snippet}")

        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            raise RuntimeError(f"Gemini không trả về nội dung ({model}).")
        parts = (candidates[0].get("content") or {}).get("parts") or []
        visible_parts = [str(p.get("text") or "") for p in parts if not p.get("thought") and p.get("text")]
        if not visible_parts:
            visible_parts = [str(p.get("text") or "") for p in parts if p.get("text")]
        text = "".join(visible_parts).strip()
        if not text:
            raise RuntimeError(f"Phản hồi Gemini trống ({model}).")
        return text

    def generate(
        self,
        prompt: str,
        *,
        cache_key: str,
        system_instruction: str = MARKET_SYSTEM_INSTRUCTION,
        max_output_tokens: int = 1200,
        force: bool = False,
        cache_ttl_sec: float | None = None,
    ) -> dict[str, Any]:
        """Generate analysis with short TTL cache and automatic model fallback."""
        if not self.is_configured:
            raise ValueError("Chưa cấu hình GEMINI_API_KEY trên máy chủ.")

        ttl = self.cache_ttl_sec if cache_ttl_sec is None else max(0.0, float(cache_ttl_sec))
        now_ts = time.time()
        if not force and ttl > 0:
            with self._lock:
                cached = self._cache.get(cache_key)
                if cached and (now_ts - float(cached.get("_ts", 0.0))) < ttl:
                    out = dict(cached)
                    out.pop("_ts", None)
                    out["cached"] = True
                    return out

        errors: list[str] = []
        for model in self.model_chain:
            try:
                text = self._call_model(
                    model=model,
                    prompt=prompt,
                    system_instruction=system_instruction,
                    max_output_tokens=max_output_tokens,
                )
                ts_str = self._now_local().strftime("%Y-%m-%d %H:%M:%S")
                with self._lock:
                    self._bump_usage_locked(model, ts_str)
                    calls_today = self._calls_today
                    result = {
                        "ok": True,
                        "text": text,
                        "model": model,
                        "generated_at": ts_str,
                        "cached": False,
                        "calls_today": calls_today,
                    }
                    self._cache[cache_key] = {**result, "_ts": time.time()}
                return result
            except Exception as exc:
                err_msg = _redact_key(str(exc), self.api_key)
                logger.warning("Gemini model %s failed: %s", model, err_msg)
                errors.append(err_msg)

        summary_err = " | ".join(errors[:3])
        with self._lock:
            self._last_error = summary_err
        raise RuntimeError(f"Tất cả model Gemini đều lỗi hoặc quá tải: {summary_err}")
