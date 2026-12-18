"""Telegram Bot notifier, order alert deduplicator, and 2-way command poller."""

from __future__ import annotations

import html
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import requests

from src.config import ROOT_DIR
from src.models import (
    ActiveOrderStatus,
    AssetSummary,
    MarketSentimentSnapshot,
    ShortTimeframeSummary,
    TimeframeSnapshot,
)
from src.web.bot_strategy import get_symbol_strategy_profile

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org/bot{token}/{method}"


def _fmt_num(val: float | None, dec: int = 2, prefix: str = "", suffix: str = "") -> str:
    if val is None:
        return "N/A"
    return f"{prefix}{val:,.{dec}f}{suffix}"


def _esc(text: Any) -> str:
    return html.escape(str(text or ""))


def _rating_badge(rating: str) -> str:
    r = rating.upper()
    if "STRONG LONG" in r:
        return "🟢🟢"
    if "MILD LONG" in r:
        return "🟢"
    if "STRONG SHORT" in r:
        return "🔴🔴"
    if "MILD SHORT" in r:
        return "🔴"
    return "🟡"


@dataclass
class AlertDecision:
    """Represents a deduplicated order alert ready to send to Telegram."""

    order_key: str
    level: str
    message: str
    order_id: int = 0
    reply_markup: dict[str, Any] | None = None


def build_order_alert_keyboard(order_id: int, level: str) -> dict[str, Any] | None:
    """Build Telegram InlineKeyboardMarkup with confirmation buttons for order alerts."""
    if not order_id or int(order_id) <= 0:
        return None
    oid = int(order_id)
    lvl = str(level or "").upper()
    if lvl in {"HIT_SL", "NEAR_SL"}:
        return {
            "inline_keyboard": [
                [{"text": "✅ Đồng ý chốt/cắt lệnh", "callback_data": f"ord:close:{oid}"}],
                [{"text": "❌ Giữ nguyên", "callback_data": f"ord:keep:{oid}"}],
            ]
        }
    if lvl == "SOFT_SL_WARNING":
        return {
            "inline_keyboard": [
                [{"text": "✅ Đồng ý cắt Soft SL / Chốt lệnh", "callback_data": f"ord:soft:{oid}"}],
                [{"text": "❌ Giữ nguyên", "callback_data": f"ord:keep:{oid}"}],
            ]
        }
    if lvl == "HIT_TP1":
        return {
            "inline_keyboard": [
                [
                    {"text": "✅ Đồng ý chốt 50% TP1 + BE", "callback_data": f"ord:tp1:{oid}"},
                    {"text": "💰 Chốt hết 100%", "callback_data": f"ord:close:{oid}"},
                ],
                [{"text": "❌ Giữ nguyên", "callback_data": f"ord:keep:{oid}"}],
            ]
        }
    if lvl == "HIT_TP2":
        return {
            "inline_keyboard": [
                [{"text": "✅ Đồng ý chốt lời TP2", "callback_data": f"ord:close:{oid}"}],
                [{"text": "❌ Giữ tiếp", "callback_data": f"ord:keep:{oid}"}],
            ]
        }
    if lvl == "HIT_ENTRY":
        return {
            "inline_keyboard": [
                [
                    {"text": "✅ Đồng ý khớp lệnh", "callback_data": f"ord:fill:{oid}"},
                    {"text": "🗑️ Hủy lệnh chờ", "callback_data": f"ord:cancel:{oid}"},
                ]
            ]
        }
    return None


class AlertDeduplicator:
    """Prevents repeated Telegram spam for the same order alert within a cooldown window."""

    def __init__(self, cooldown_seconds: float = 1800.0) -> None:
        self.cooldown_seconds = max(60.0, float(cooldown_seconds))
        self._sent: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def classify_order_alert(order: ActiveOrderStatus) -> str | None:
        if order.live_price is None:
            return None
        if order.status == "Đang mở":
            already_tp1 = bool(getattr(order, "tp1_hit", False)) or ("TP1 đã chốt" in str(order.alert or ""))
            if order.dist_to_sl_pct is not None and order.dist_to_sl_pct <= 0.0:
                return "HIT_SL"
            if (not already_tp1) and order.dist_to_sl_pct is not None and order.dist_to_sl_pct <= 1.5:
                return "NEAR_SL"
            if order.dist_to_tp2_pct is not None and order.dist_to_tp2_pct <= 0.0:
                return "HIT_TP2"
            if (not already_tp1) and order.dist_to_tp1_pct is not None and order.dist_to_tp1_pct <= 0.0:
                return "HIT_TP1"
            return None
        if order.status == "Chờ khớp":
            if "chạm/vượt vùng Entry" in order.alert or "chạm vùng Entry" in order.alert:
                return "HIT_ENTRY"
        return None

    def evaluate(
        self,
        orders: list[ActiveOrderStatus],
        now_ts: float | None = None,
    ) -> list[AlertDecision]:
        now = time.time() if now_ts is None else now_ts
        decisions: list[AlertDecision] = []
        active_keys: set[str] = set()

        with self._lock:
            for order in orders:
                order_key = f"{order.row_num}:{order.symbol}:{order.direction}:{order.entry}"
                active_keys.add(order_key)
                level = self.classify_order_alert(order)
                if level is None:
                    self._sent.pop(order_key, None)
                    continue

                prev = self._sent.get(order_key)
                should_fire = (
                    prev is None
                    or prev[0] != level
                    or (now - prev[1]) >= self.cooldown_seconds
                )
                if should_fire:
                    self._sent[order_key] = (level, now)
                    decisions.append(
                        AlertDecision(
                            order_key=order_key,
                            level=level,
                            message=format_order_alert_html(order, level),
                            order_id=int(order.row_num),
                            reply_markup=build_order_alert_keyboard(int(order.row_num), level),
                        )
                    )

            for stale in list(self._sent.keys()):
                if stale not in active_keys:
                    self._sent.pop(stale, None)

        return decisions


def format_order_alert_html(order: ActiveOrderStatus, level: str) -> str:
    """Format an urgent single-order alert message in Telegram HTML."""
    headers = {
        "HIT_SL": "🚨 <b>CẢNH BÁO KHẨN: CHẠM / VƯỢT SL</b>",
        "NEAR_SL": "⚠️ <b>CẢNH BÁO: GIÁ SÁT VÙNG SL (&lt;= 1.5%)</b>",
        "HIT_TP1": "🎯 <b>TÍN HIỆU: CHẠM TP1 (Cân nhắc chốt 50% + dời BE)</b>",
        "HIT_TP2": "🏆 <b>TÍN HIỆU: ĐÃ CHẠM MỤC TIÊU TP2!</b>",
        "HIT_ENTRY": "🔔 <b>CHÚ Ý: GIÁ CHẠM VÙNG ENTRY CHỜ KHỚP</b>",
    }
    title = headers.get(level, "🔔 <b>CẢNH BÁO LỆNH</b>")
    dec = 0 if order.symbol == "FPT" else 2
    pnl_line = ""
    if order.status == "Đang mở":
        pnl_str = _fmt_num(order.unrealized_pnl_usd, 2, "$")
        r_str = f"{order.unrealized_r:+.2f}R" if order.unrealized_r is not None else "N/A"
        sl_str = f"{order.dist_to_sl_pct:.2f}%" if order.dist_to_sl_pct is not None else "N/A"
        pnl_line = f"\nPnL tạm tính: <b>{pnl_str} ({r_str})</b> | Cách SL: <b>{sl_str}</b>"

    return (
        f"{title}\n"
        f"Mã: <b>{_esc(order.symbol)}</b> (#{int(order.row_num)}) ({_esc(order.timeframe)}) — {_esc(order.direction)}\n"
        f"Trạng thái: {_esc(order.status)}\n"
        f"Giá Live: <b>{_fmt_num(order.live_price, dec)}</b> | Entry: {_fmt_num(order.entry, dec)} | SL: {_fmt_num(order.sl, dec)}\n"
        f"TP1: {_fmt_num(order.tp1, dec)} | TP2: {_fmt_num(order.tp2, dec)}"
        f"{pnl_line}\n"
        f"Ghi chú: {_esc(order.alert)}"
    )


def format_summary_html(
    summaries: list[AssetSummary],
    sentiment: MarketSentimentSnapshot | None,
    macro_snapshots: dict[str, dict[str, TimeframeSnapshot]],
    updated_at_local: str,
) -> str:
    """Format a compact multi-timeframe summary message for Telegram."""
    avg_score = round(sum(s.weighted_score for s in summaries) / len(summaries), 1) if summaries else 0.0
    lines = [
        f"📊 <b>TỔNG HỢP THỊ TRƯỜNG ({_esc(updated_at_local)} GMT+7)</b>",
        f"Điểm TB {len(summaries)} mã: <b>{avg_score:+.1f}</b>",
    ]
    if sentiment and sentiment.fear_greed_value is not None:
        btc_d = f" | BTC.D: {sentiment.btc_dominance_pct:.2f}%" if sentiment.btc_dominance_pct else ""
        lines.append(f"Fear &amp; Greed: <b>{sentiment.fear_greed_value} ({_esc(sentiment.fear_greed_label)})</b>{btc_d}")

    macro_parts = []
    for sym in ("DXY", "US10Y", "NASDAQ", "VNINDEX"):
        snap = (macro_snapshots.get(sym) or {}).get("1H") or (macro_snapshots.get(sym) or {}).get("1D")
        if snap:
            chg = f" ({snap.change_pct:+.2f}%)" if snap.change_pct is not None else ""
            macro_parts.append(f"{sym}: {snap.close:.2f}{chg}")
    if macro_parts:
        lines.append("Vĩ mô: " + " | ".join(macro_parts))

    lines.append("")
    for s in summaries:
        dec = 0 if s.currency == "VND" else 2
        chg1d = f"{s.change_1d_pct:+.2f}%" if s.change_1d_pct is not None else "N/A"
        lines.append(
            f"{_rating_badge(s.rating_5_tier)} <b>{_esc(s.symbol)}</b>: "
            f"<code>{_fmt_num(s.current_price, dec)}</code> ({chg1d}) | "
            f"Điểm <b>{s.weighted_score:+.1f}</b> [{_esc(s.rating_5_tier)}]"
        )
    return "\n".join(lines)


def format_bot_insight_html(bot_insight: dict[str, Any], updated_at_local: str) -> str:
    """Format Primary Call, $100/$50 Risk Governance, Circuit Breaker, Soft SL, and BTC DCA for Telegram."""
    gov = bot_insight.get("governance") or {}
    pc = bot_insight.get("primary_call")
    dca = bot_insight.get("btc_dca") or {}
    soft_sl = bot_insight.get("soft_sl_warnings") or []
    guards = bot_insight.get("active_guards") or []

    cb_limit = int(gov.get("circuit_breaker_limit") or 5)
    cb_cur = int(gov.get("consecutive_losses_today") or 0)
    cb_txt = (
        f"🛑 ĐANG NGẮT MẠCH 24H ({cb_cur}/{cb_limit} SL liên tiếp)"
        if gov.get("circuit_breaker_active")
        else f"✅ An toàn ({cb_cur}/{cb_limit} SL)"
    )
    lines = [
        f"🧠 <b>CHIẾN LƯỢC BOT ĐA KHUNG &amp; 15P-1H ({_esc(updated_at_local)} GMT+7)</b>",
        f"• Risk 4H hiện tại: <b>${gov.get('effective_4h_risk_usd', 100):.0f}/lệnh</b> ({_esc(gov.get('downscale_reason', ''))}) | 15p-1H: <b>${gov.get('effective_short_risk_usd', 50):.0f}</b>",
        f"• Circuit Breaker: {cb_txt} | Heat: ${gov.get('open_heat_usd', 0):.0f}/${gov.get('max_heat_usd', 1000):.0f}",
        "",
    ]
    if pc:
        pc_prof = get_symbol_strategy_profile(pc["symbol"])
        pc_pref = ", ".join(pc_prof.get("preferred") or ())
        lines.extend(
            [
                f"🎯 <b>KÈO CHỦ ĐẠO: {_esc(pc['direction'])} {_esc(pc['symbol'])}</b> ({_esc(pc['rating'])} {pc['weighted_score']:+.1f})",
                f"   Vào lệnh: {_esc(pc['entry_text'])}",
                f"   SL: <code>{pc['sl']}</code> ({pc['sl_pct']:.1f}%) | TP1: <code>{pc['tp1']}</code> | TP2: <code>{pc['tp2']}</code>",
                f"   Flip Trigger: {_esc(pc['flip_trigger'])}",
                f"   Chiến thuật {_esc(pc['symbol'])}: Ưu tiên <b>{_esc(pc_pref)}</b> · {_esc(pc_prof.get('note', ''))}",
            ]
        )
    else:
        lines.append("⏸️ <b>Kèo chủ đạo:</b> Hiện bộ lọc đang chặn kèo đuổi / chờ cấu trúc rõ hơn.")
    if soft_sl:
        lines.append("")
        for w in soft_sl[:3]:
            lines.append(f"⚠️ <b>Soft SL {_esc(w['symbol'])} #{w['order_id']}:</b> {_esc(w['reason'])}")
    if dca.get("message"):
        lines.append(f"\n💎 <b>Spot DCA BTC:</b> {_esc(dca['message'])}")
    us_dca = bot_insight.get("us_equity_dca") or {}
    us_zones = us_dca.get("active_zones") or []
    us_watch = us_dca.get("watchlist") or []
    if us_zones:
        lines.append("\n🇺🇸 <b>Tích sản / DCA Cổ phiếu Mỹ (-15% đến -30% từ đỉnh):</b>")
        for z in us_zones[:5]:
            rev_tag = " ✅ Đảo chiều/RSI thấp" if z.get("confirmed_reversal") else ""
            lines.append(
                f"  • <code>{z['symbol']}</code> ${z['price']} (-{z['discount_pct']:.1f}% vs đỉnh ${z['peak_52w']}) "
                f"— {_esc(z['tier'])} ({z['alloc_pct']}%){rev_tag}"
            )
    elif us_watch:
        watch_str = ", ".join(f"{w['symbol']} (-{w['discount_pct']:.1f}%)" for w in us_watch[:4])
        lines.append(f"\n🇺🇸 <b>DCA Cổ phiếu Mỹ (-15%..-30%):</b> Chờ thêm ({_esc(watch_str)})")
    elif us_dca.get("summary_note"):
        lines.append(f"\n🇺🇸 <b>DCA Cổ phiếu Mỹ (-15%..-30%):</b> {_esc(us_dca['summary_note'])}")
    if guards:
        lines.append("\n🛡️ <b>Bộ lọc kích hoạt:</b> " + ", ".join(f"{g['symbol']}" for g in guards[:6]))
    scale_watch = bot_insight.get("candle_scale_in_watch") or []
    if scale_watch:
        lines.append("\n🕯️ <b>Theo dõi nạp 40% cụm nến (Core 60%):</b>")
        for w in scale_watch[:4]:
            st_lbl = f"🔥 ĐẠT: {w['trigger_label']}" if w.get("triggered") else "⏳ Chờ 1D Marubozu Vol>1.3x / 4H Cluster"
            lines.append(f"  • <code>{w['symbol']}</code> ({w['direction']}): {st_lbl}")
    five = bot_insight.get("five_strategy_signals") or []
    if five:
        lines.append("\n⚡ <b>Tín hiệu 7 phương thức tối ưu đang khớp điều kiện:</b>")
        for s in five[:6]:
            tf_txt = s.get("timeframe_note") or s.get("timeframe", "4H")
            rk_txt = f" | Risk ${s['risk_usd']:.0f}" if s.get("risk_usd") else ""
            prof = get_symbol_strategy_profile(s["symbol"])
            pref_txt = ", ".join(s.get("tactic_preferred") or prof.get("preferred") or ())
            tactic_note = s.get("tactic_note") or prof.get("note") or ""
            lines.append(
                f"• <b>[{_esc(s['strategy'])}] {_esc(s['symbol'])}</b> ({_esc(s['direction'])} · {_esc(tf_txt)}{rk_txt}) @ <code>{s['entry']}</code> | SL {s['sl']} | TP1 {s['tp1']}\n"
                f"   Ưu tiên: {_esc(pref_txt)} · {_esc(tactic_note)}"
            )
    alloc = bot_insight.get("portfolio_allocation") or {}
    if alloc.get("tiers"):
        lines.append(
            f"\n💰 <b>Phân bổ vốn ${alloc.get('total_capital_usd', 10000):,.0f} (Đòn bẩy {alloc.get('leverage_range', '2x-3x')})</b>\n"
            f"   Sức mua: <b>${alloc.get('max_notional_portfolio_usd', 22200):,.0f}</b> | Heat tối đa ${alloc.get('max_open_heat_usd', 1200):,.0f} | Dự phòng ${alloc.get('reserve_usd', 1500):,.0f}"
        )
        for t in alloc["tiers"]:
            rk = f"Risk ${t['risk_per_trade_usd']:.0f} ({t.get('leverage', '2.5x')})" if t.get("risk_per_trade_usd", 0) > 0 else "Spot/Đệm 1x"
            lines.append(f"• {t['pct']:.0f}% (<b>${t['budget_usd']:,.0f}</b>) {t['strategy']}: {rk}")
    return "\n".join(lines)


def format_strategy_leaderboard_html(perf: dict[str, Any], updated_at_local: str) -> str:
    """Format win-rate leaderboard across the 7 trading methods and timeframe breakdown for Telegram `/hieusuat`."""
    rows = perf.get("by_strategy") or []
    tf_rows = perf.get("by_timeframe") or []
    best = perf.get("best_strategy") or ""
    lines = [
        f"🏆 <b>THỐNG KÊ HIỆU SUẤT {len(rows) or 7} PHƯƠNG THỨC ({_esc(updated_at_local)} GMT+7)</b>",
        f"Tổng: {perf.get('closed_orders', 0)} đóng ({perf.get('wins', 0)}W-{perf.get('losses', 0)}L) | "
        f"Win Rate: <b>{perf.get('win_rate_pct', 0):.1f}%</b> | PnL: <b>${perf.get('net_pnl_usd', 0):+,.2f}</b>",
        "",
    ]
    for r in rows:
        crown = " 🏆 <b>TỐT NHẤT</b>" if best and r.get("strategy") == best else ""
        lines.append(
            f"• <b>{_esc(r.get('label'))}</b>{crown}\n"
            f"   Đóng: {r.get('closed_orders', 0)} ({r.get('wins', 0)}W-{r.get('losses', 0)}L) | Mở: {r.get('open_orders', 0)} | "
            f"WR: <b>{r.get('win_rate_pct', 0):.1f}%</b> | PF: {r.get('profit_factor', 0):.2f} | PnL: <b>${r.get('net_pnl_usd', 0):+.2f}</b>"
        )
    if tf_rows:
        lines.append("")
        lines.append("⏱️ <b>PHÂN BỔ THEO KHUNG THỜI GIAN SỬ DỤNG:</b>")
        for tr in tf_rows:
            lines.append(
                f"• <b>{_esc(tr.get('label'))}</b>: {tr.get('total_orders', 0)} lệnh "
                f"(Đóng {tr.get('closed_orders', 0)}: {tr.get('wins', 0)}W-{tr.get('losses', 0)}L | "
                f"WR {tr.get('win_rate_pct', 0):.1f}% | PnL <b>${tr.get('net_pnl_usd', 0):+.2f}</b>)"
            )
    return "\n".join(lines)


def format_short_tf_html(short_summaries: list[ShortTimeframeSummary], updated_at_local: str) -> str:
    """Format short-timeframe (15M-30M-1H) summary for Telegram."""
    lines = [f"⚡ <b>KHUNG NGẮN 15M-30M-1H ({_esc(updated_at_local)} GMT+7)</b>", ""]
    for s in short_summaries:
        dec = 0 if s.currency == "VND" else 2
        lines.append(
            f"{_rating_badge(s.short_rating)} <b>{_esc(s.symbol)}</b> <code>{_fmt_num(s.current_price, dec)}</code> | "
            f"Điểm <b>{s.short_weighted_score:+.1f}</b> (4H: {s.context_4h_score:+.1f}) | "
            f"RSI 15m/1H: {_fmt_num(s.rsi_15m, 0)}/{_fmt_num(s.rsi_1h, 0)}"
            if s.context_4h_score is not None
            else f"{_rating_badge(s.short_rating)} <b>{_esc(s.symbol)}</b> <code>{_fmt_num(s.current_price, dec)}</code> | "
            f"Điểm <b>{s.short_weighted_score:+.1f}</b>"
        )
    return "\n".join(lines)


def format_orders_html(orders: list[ActiveOrderStatus], updated_at_local: str) -> str:
    """Format open/pending orders and Portfolio Heat summary for Telegram."""
    if not orders:
        return f"📋 <b>LỆNH ĐANG MỞ &amp; CHỜ KHỚP</b> ({_esc(updated_at_local)})\nHiện không có lệnh đang mở hoặc chờ khớp."

    total_pnl = 0.0
    total_risk = 0.0
    open_notional = 0.0
    pending_notional = 0.0
    open_cnt = 0
    pending_cnt = 0
    lines = [f"📋 <b>LỆNH ĐANG MỞ &amp; CHỜ KHỚP ({_esc(updated_at_local)} GMT+7)</b>", ""]

    for o in orders:
        dec = 0 if o.symbol == "FPT" else 2
        if o.status == "Đang mở":
            open_cnt += 1
            open_notional += float(o.capital_usd or 0.0)
            if o.unrealized_pnl_usd is not None:
                total_pnl += o.unrealized_pnl_usd
            if o.capital_usd and o.entry > 0:
                total_risk += o.capital_usd * abs(o.entry - o.sl) / o.entry
            pnl_s = _fmt_num(o.unrealized_pnl_usd, 2, "$")
            r_s = f"{o.unrealized_r:+.2f}R" if o.unrealized_r is not None else "N/A"
            sl_s = f"{o.dist_to_sl_pct:.2f}%" if o.dist_to_sl_pct is not None else "N/A"
            icon = "⚠️" if ("SL" in o.alert) else ("🎯" if "TP" in o.alert else "📌")
            lines.append(
                f"{icon} <b>{_esc(o.symbol)}</b> ({_esc(o.timeframe)}) {_esc(o.direction)}\n"
                f"   Live: <code>{_fmt_num(o.live_price, dec)}</code> | Entry: {_fmt_num(o.entry, dec)} | SL: {_fmt_num(o.sl, dec)} (cách {sl_s})\n"
                f"   PnL: <b>{pnl_s} ({r_s})</b> | {_esc(o.alert)}"
            )
        else:
            pending_cnt += 1
            pending_notional += float(o.capital_usd or 0.0)
            lines.append(
                f"⏳ <b>{_esc(o.symbol)}</b> ({_esc(o.timeframe)}) {_esc(o.direction)} [Chờ khớp]\n"
                f"   Live: <code>{_fmt_num(o.live_price, dec)}</code> | Entry: {_fmt_num(o.entry, dec)} | SL: {_fmt_num(o.sl, dec)}\n"
                f"   {_esc(o.alert)}"
            )

    max_heat = max(100.0, float(os.getenv("MAX_PORTFOLIO_RISK_USD", "1000") or 1000.0))
    heat_pct = (total_risk / max_heat) * 100.0
    heat_badge = "🚨 VƯỢT HẠN MỨC" if total_risk > max_heat else "✅ AN TOÀN"
    lines.append("")
    lines.append(
        f"🔥 <b>Portfolio Heat:</b> ${total_risk:,.2f} / ${max_heat:,.0f} ({heat_pct:.1f}% — {heat_badge})\n"
        f"💼 <b>Tổng vị thế mở:</b> ${open_notional:,.0f} (Chờ: ${pending_notional:,.0f} | Tổng: ${open_notional + pending_notional:,.0f})\n"
        f"💰 <b>Tổng PnL mở:</b> ${total_pnl:+,.2f} | Mở: {open_cnt} | Chờ: {pending_cnt}"
    )
    return "\n".join(lines)


def format_asset_detail_html(
    summary: AssetSummary,
    short_summary: ShortTimeframeSummary | None,
    snaps: dict[str, TimeframeSnapshot],
    updated_at_local: str,
) -> str:
    """Format detailed single-asset report for `/gia <SYMBOL>`."""
    dec = 0 if summary.currency == "VND" else 2
    ref_snap = snaps.get("15M") or snaps.get("1H") or snaps.get("4H")
    market_state = ref_snap.market_state if ref_snap else "N/A"
    chg1h = f"{summary.change_1h_pct:+.2f}%" if summary.change_1h_pct is not None else "N/A"
    chg1d = f"{summary.change_1d_pct:+.2f}%" if summary.change_1d_pct is not None else "N/A"

    lines = [
        f"{_rating_badge(summary.rating_5_tier)} <b>{_esc(summary.symbol)} — {_esc(summary.name)}</b>",
        f"Giá Live: <b><code>{_fmt_num(summary.current_price, dec)}</code> {_esc(summary.currency)}</b> | Phiên: <b>{_esc(market_state)}</b>",
        f"1H: {chg1h} | 1D: {chg1d} | Cập nhật: {_esc(updated_at_local)}",
        "",
        f"📈 <b>Hội tụ đa khung:</b> <b>{summary.weighted_score:+.1f} ({_esc(summary.rating_5_tier)})</b>",
        f"   1M: {_fmt_num(summary.score_1m, 1)} | 1W: {_fmt_num(summary.score_1w, 1)} | 1D: {_fmt_num(summary.score_1d, 1)} | 4H: {_fmt_num(summary.score_4h, 1)} | 1H: {_fmt_num(summary.score_1h, 1)}",
        f"   RSI 4H/1D: {_fmt_num(summary.rsi_4h, 1)} / {_fmt_num(summary.rsi_1d, 1)} | EMA20(4H): {_fmt_num(summary.ema20_4h, dec)}",
        f"   Hỗ trợ / Kháng cự: <code>{_fmt_num(summary.support_near, dec)}</code> / <code>{_fmt_num(summary.resistance_near, dec)}</code>",
        f"   Risk $100 -> SL: {_fmt_num(summary.suggested_sl_pct, 2, suffix='%')} | Vốn: {_fmt_num(summary.suggested_position_usd, 2, '$')} | TP1: {_fmt_num(summary.tp1_price, dec)} | TP2: {_fmt_num(summary.tp2_price, dec)}",
    ]
    if short_summary:
        lines.extend(
            [
                "",
                f"⚡ <b>Khung ngắn (15M/30M/1H):</b> <b>{short_summary.short_weighted_score:+.1f} ({_esc(short_summary.short_rating)})</b>",
                f"   15M: {_fmt_num(short_summary.score_15m, 1)} | 30M: {_fmt_num(short_summary.score_30m, 1)} | 1H: {_fmt_num(short_summary.score_1h, 1)}",
                f"   S1/R1 (1H): <code>{_fmt_num(short_summary.s1_1h, dec)}</code> / <code>{_fmt_num(short_summary.r1_1h, dec)}</code> | Tín hiệu: {_esc(short_summary.short_signal)}",
            ]
        )
    prof = get_symbol_strategy_profile(summary.symbol, summary.category)
    pref_txt = ", ".join(prof.get("preferred") or ())
    blocked_txt = ", ".join(prof.get("blocked") or ())
    lines.extend(
        [
            "",
            f"🎯 <b>Chiến thuật Bot ({_esc(summary.symbol)}):</b> Ưu tiên <b>{_esc(pref_txt)}</b>"
            + (f" | Chặn: {_esc(blocked_txt)}" if blocked_txt else ""),
            f"   {_esc(prof.get('note', ''))}",
        ]
    )
    lines.append(f"🔔 Cảnh báo: {_esc(summary.alerts)}")
    return "\n".join(lines)


def format_year_end_review_html(review: dict[str, Any]) -> str:
    """Format 2026 Year-End performance review and 2027 regime outlook for Telegram."""
    kpi = review.get("kpi") or {}
    by_strat = review.get("by_strategy") or []
    by_tf = review.get("by_timeframe") or []
    winners = review.get("top_winners") or []
    losers = review.get("top_losers") or []
    reg = review.get("regime_2027") or {}

    lines = [
        f"🎆 <b>TỔNG KẾT GIAO DỊCH NĂM 2026 &amp; TRIỂN VỌNG 2027</b> ({_esc(review.get('generated_at', ''))} GMT+7)",
        "",
        "📊 <b>KPI TỔNG HỢP 2026:</b>",
        f"• Tổng lệnh: <b>{kpi.get('total_orders', 0)}</b> (Đóng: {kpi.get('closed_orders', 0)} | "
        f"<b>{kpi.get('wins', 0)}W-{kpi.get('losses', 0)}L</b>)",
        f"• Win Rate: <b>{kpi.get('win_rate_pct', 0):.1f}%</b> | Profit Factor: <b>{kpi.get('profit_factor', 0):.2f}</b>",
        f"• Net PnL: <b>${kpi.get('net_pnl_usd', 0):+,.2f}</b> | Expectancy: <b>${kpi.get('expectancy_usd', 0):+.2f}/lệnh</b> | "
        f"Max DD: <b>${kpi.get('max_drawdown_usd', 0):,.2f}</b>",
    ]
    if kpi.get("best_strategy"):
        lines.append(f"• Phương thức tốt nhất: 🏆 <b>{_esc(kpi['best_strategy'])}</b>")

    if by_strat:
        lines.append("\n🏅 <b>XẾP HẠNG PHƯƠNG THỨC 2026:</b>")
        for r in by_strat[:7]:
            if not (r.get("total_orders") or r.get("closed_orders")):
                continue
            lines.append(
                f"• <b>{_esc(r.get('label') or r.get('strategy'))}</b>: "
                f"{r.get('wins', 0)}W-{r.get('losses', 0)}L (WR {r.get('win_rate_pct', 0):.1f}%, PF {r.get('profit_factor', 0):.2f}) | "
                f"PnL <b>${r.get('net_pnl_usd', 0):+.2f}</b>"
            )

    if by_tf:
        tf_active = [t for t in by_tf if t.get("total_orders")]
        if tf_active:
            lines.append("\n⏱️ <b>THEO KHUNG THỜI GIAN:</b>")
            for t in tf_active:
                lines.append(
                    f"• {_esc(t.get('label'))}: {t.get('closed_orders', 0)} đóng ({t.get('wins', 0)}W-{t.get('losses', 0)}L) | "
                    f"PnL <b>${t.get('net_pnl_usd', 0):+.2f}</b>"
                )

    if winners:
        lines.append("\n🚀 <b>TOP MÃ SINH LỜI TỐT NHẤT:</b>")
        for w in winners:
            lines.append(
                f"• <b>{_esc(w.get('symbol'))}</b>: <b>${w.get('net_pnl_usd', 0):+.2f}</b> "
                f"({w.get('wins', 0)}W-{w.get('losses', 0)}L, WR {w.get('win_rate_pct', 0):.1f}%)"
            )

    if losers:
        lines.append("\n⚠️ <b>TOP MÃ CẦN RÚT KINH NGHIỆM:</b>")
        for l_row in losers:
            lines.append(
                f"• <b>{_esc(l_row.get('symbol'))}</b>: <b>${l_row.get('net_pnl_usd', 0):+.2f}</b> "
                f"({l_row.get('wins', 0)}W-{l_row.get('losses', 0)}L, WR {l_row.get('win_rate_pct', 0):.1f}%)"
            )

    lines.extend(
        [
            "",
            f"🔮 <b>TRIỂN VỌNG &amp; KẾ HOẠCH 2027: {_esc(reg.get('outlook_title', ''))}</b>",
            f"• Phương thức ưu tiên 2027: <b>{_esc(', '.join(reg.get('recommended_strategies') or []))}</b>",
        ]
    )
    alloc = reg.get("recommended_2027_allocation") or {}
    if alloc:
        lines.append("• Phân bổ vốn đề xuất 2027:")
        for k, v in alloc.items():
            lines.append(f"   - <b>{_esc(k)}</b>: {_esc(v)}")
    actions = reg.get("action_items") or []
    if actions:
        lines.append("• Hành động trọng tâm:")
        for act in actions[:5]:
            lines.append(f"   ✓ {_esc(act)}")

    return "\n".join(lines)


class TelegramNotifier:
    """Thin HTTP client for sending Telegram Bot API messages."""

    def __init__(
        self,
        bot_token: str | None = None,
        chat_id: str | None = None,
        timeout: float = 15.0,
        subscriber_chat_ids_provider: Callable[[], list[str]] | None = None,
    ) -> None:
        self.bot_token = (bot_token if bot_token is not None else os.getenv("TELEGRAM_BOT_TOKEN", "")).strip()
        self.chat_id = (chat_id if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID", "")).strip()
        self.timeout = timeout
        self.subscriber_chat_ids_provider = subscriber_chat_ids_provider

    @property
    def is_configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    @property
    def has_token(self) -> bool:
        return bool(self.bot_token)

    def _call(self, method: str, payload: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
        if not self.bot_token:
            raise ValueError("Missing TELEGRAM_BOT_TOKEN")
        url = TELEGRAM_API_BASE.format(token=self.bot_token, method=method)
        resp = requests.post(url, json=payload or {}, timeout=timeout or self.timeout)
        resp.raise_for_status()
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram API error on {method}: {data}")
        return data

    def get_me(self) -> dict[str, Any]:
        return self._call("getMe")["result"]

    def send_message(
        self,
        text: str,
        chat_id: str | None = None,
        parse_mode: str = "HTML",
        disable_notification: bool = False,
        reply_markup: dict[str, Any] | None = None,
        broadcast: bool = True,
    ) -> dict[str, Any]:
        explicit_target = (chat_id or "").strip()
        target_chat = explicit_target or self.chat_id
        if not target_chat:
            raise ValueError("Missing TELEGRAM_CHAT_ID")
        # Telegram hard limit is 4096 chars per message.
        clipped = text if len(text) <= 4000 else text[:3980] + "\n... (đã rút gọn)"
        payload: dict[str, Any] = {
            "chat_id": target_chat,
            "text": clipped,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
            "disable_notification": disable_notification,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        primary_res = self._call("sendMessage", payload)

        # Broadcast clean read-only copy (no admin inline execution buttons) to approved Telegram subscribers
        if (not explicit_target) and broadcast and self.subscriber_chat_ids_provider is not None:
            try:
                sub_ids = list(self.subscriber_chat_ids_provider() or [])
            except Exception as exc:
                logger.debug("Subscriber chat IDs lookup failed: %s", exc)
                sub_ids = []
            for sub_cid in sub_ids:
                cid = str(sub_cid or "").strip()
                if not cid or cid == target_chat:
                    continue
                sub_payload: dict[str, Any] = {
                    "chat_id": cid,
                    "text": clipped,
                    "parse_mode": parse_mode,
                    "disable_web_page_preview": True,
                    "disable_notification": disable_notification,
                }
                try:
                    self._call("sendMessage", sub_payload)
                except Exception as exc:
                    logger.debug("Broadcast Telegram message to subscriber %s failed: %s", cid, exc)

        return primary_res

    def send_chat_action(self, chat_id: str | None = None, action: str = "typing") -> dict[str, Any]:
        target_chat = (chat_id or self.chat_id).strip()
        if not target_chat:
            return {"ok": False}
        return self._call("sendChatAction", {"chat_id": target_chat, "action": action}, timeout=5.0)

    def answer_callback_query(
        self,
        callback_query_id: str,
        text: str = "",
        show_alert: bool = False,
    ) -> dict[str, Any]:
        if not callback_query_id:
            return {"ok": False}
        return self._call(
            "answerCallbackQuery",
            {
                "callback_query_id": callback_query_id,
                "text": str(text or "")[:190],
                "show_alert": bool(show_alert),
            },
        )

    def edit_message_reply_markup(
        self,
        chat_id: str | int,
        message_id: int,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": int(message_id),
            "reply_markup": reply_markup if reply_markup is not None else {"inline_keyboard": []},
        }
        return self._call("editMessageReplyMarkup", payload)


class TelegramBotPoller:
    """Long-polling background listener for 2-way Telegram commands and inline button callbacks."""

    def __init__(
        self,
        notifier: TelegramNotifier,
        state_provider: Callable[[], dict[str, Any]],
        allowed_chat_ids: set[str] | None = None,
        action_handler: Callable[[str], dict[str, Any]] | None = None,
        ai_handler: Callable[[str | None], str] | None = None,
        subscriber_lookup: Callable[[str], dict[str, Any] | None] | None = None,
    ) -> None:
        self.notifier = notifier
        self.state_provider = state_provider
        self.action_handler = action_handler
        self.ai_handler = ai_handler
        self.subscriber_lookup = subscriber_lookup
        raw_allowed = os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "").strip()
        parsed_allowed = {c.strip() for c in raw_allowed.split(",") if c.strip()}
        if notifier.chat_id:
            parsed_allowed.add(notifier.chat_id)
        self.allowed_chat_ids: set[str] = allowed_chat_ids if allowed_chat_ids is not None else parsed_allowed
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._offset = 0
        self.bot_username: str | None = None
        self.last_error: str | None = None

    def start(self) -> bool:
        if not self.notifier.has_token:
            logger.info("TelegramBotPoller disabled (TELEGRAM_BOT_TOKEN not set).")
            return False
        if self._thread and self._thread.is_alive():
            return True
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="telegram-poller", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def handle_command(self, text: str) -> str:
        """Pure command router (easy to unit-test without network)."""
        parts = text.strip().split()
        if not parts:
            return ""
        cmd = parts[0].split("@")[0].lower()
        arg = parts[1].upper() if len(parts) > 1 else ""

        state = self.state_provider()
        updated = str(state.get("updated_at_local") or "Đang tải...")
        summaries: list[AssetSummary] = state.get("summaries") or []
        short_summaries: list[ShortTimeframeSummary] = state.get("short_summaries") or []
        orders: list[ActiveOrderStatus] = state.get("active_orders") or []
        sentiment: MarketSentimentSnapshot | None = state.get("sentiment")
        macro_snapshots: dict[str, dict[str, TimeframeSnapshot]] = state.get("macro_snapshots") or {}
        asset_snapshots: dict[str, dict[str, TimeframeSnapshot]] = state.get("asset_snapshots") or {}

        if cmd in {"/start", "/help"}:
            return (
                "🤖 <b>Trợ lý Trading Desk 24/7</b>\n\n"
                "Các lệnh hỗ trợ:\n"
                "• <code>/ai</code> — Gemini AI phân tích toàn thị trường &amp; rà soát lệnh đang mở\n"
                "• <code>/ai ANT</code> (hoặc BTC, NVDA, XAU...) — Gemini AI soi chuyên sâu 1 mã\n"
                f"• <code>/tomtat</code> — Bảng điểm hội tụ {len(summaries) or 61} mã + Vĩ mô\n"
                "• <code>/chienluoc</code> — Kèo chủ đạo, 7 phương thức, Risk $100/$50 &amp; Spot DCA\n"
                "• <code>/hieusuat</code> — Bảng xếp hạng PnL &amp; Win Rate 7 phương thức\n"
                "• <code>/tongket</code> — Tổng kết 2026 &amp; Triển vọng chiến lược 2027\n"
                "• <code>/gia ANT</code> (hoặc BTC, NVDA, TSM, XAU, FPT...) — Chi tiết kỹ thuật 1 mã\n"
                "• <code>/khungngan</code> — Tín hiệu khung 15M-30M-1H\n"
                "• <code>/lenh</code> — Theo dõi lệnh đang mở, PnL &amp; Portfolio Heat\n"
                "• <code>/id</code> — Xem Chat ID hiện tại"
            )
        if cmd in {"/ai", "/gemini", "/phantich"}:
            if self.ai_handler is None:
                return "⚠️ Tính năng phân tích Gemini AI chưa được kết nối."
            return self.ai_handler(arg or None)
        if cmd in {"/tomtat", "/summary"}:
            if not summaries:
                return "⏳ Hệ thống đang thu thập dữ liệu lần đầu, vui lòng thử lại sau vài giây."
            return format_summary_html(summaries, sentiment, macro_snapshots, updated)
        if cmd in {"/chienluoc", "/bot", "/strategy"}:
            bi = state.get("bot_insight")
            if not bi:
                return "⏳ Hệ thống đang khởi tạo chiến lược bot, vui lòng thử lại sau vài giây."
            return format_bot_insight_html(bi, updated)
        if cmd in {"/hieusuat", "/stats", "/winrate"}:
            perf = state.get("performance")
            if not perf:
                return "⏳ Chưa có dữ liệu hiệu suất."
            return format_strategy_leaderboard_html(perf, updated)
        if cmd in {"/tongket", "/tongket2026", "/2027", "/review"}:
            rev = state.get("year_end_review")
            if not rev:
                return "⏳ Chưa có dữ liệu tổng kết 2026."
            return format_year_end_review_html(rev)
        if cmd in {"/khungngan", "/short"}:
            if not short_summaries:
                return "⏳ Chưa có dữ liệu khung ngắn, vui lòng thử lại sau vài giây."
            return format_short_tf_html(short_summaries, updated)
        if cmd in {"/lenh", "/orders"}:
            return format_orders_html(orders, updated)
        if cmd in {"/gia", "/price", "/p"}:
            if not arg:
                syms = ", ".join(s.symbol for s in summaries) or "BTC, NVDA, ANT"
                return f"Vui lòng nhập mã cần xem, ví dụ: <code>/gia ANT</code>\nDanh sách: {syms}"
            match = next((s for s in summaries if s.symbol.upper() == arg), None)
            if not match:
                return f"Không tìm thấy mã <b>{_esc(arg)}</b> trong danh sách theo dõi."
            short_match = next((s for s in short_summaries if s.symbol.upper() == arg), None)
            return format_asset_detail_html(match, short_match, asset_snapshots.get(match.symbol, {}), updated)
        return "Lệnh không nhận diện được. Nhắn <code>/help</code> để xem danh sách lệnh."

    def handle_callback(self, callback_data: str) -> dict[str, Any]:
        """Handle inline button callback data cleanly (testable without network)."""
        if self.action_handler is None:
            return {
                "ok": False,
                "toast": "Chức năng xử lý nút chưa được kết nối.",
                "show_alert": True,
                "clear_buttons": False,
            }
        try:
            return self.action_handler(str(callback_data or "").strip())
        except Exception as exc:
            logger.warning("Telegram callback handler error: %s", exc)
            return {
                "ok": False,
                "toast": f"Lỗi xử lý lệnh: {exc}",
                "show_alert": True,
                "clear_buttons": False,
            }

    def _persist_paired_chat_id(self, chat_id: str) -> None:
        env_path: Path = ROOT_DIR / ".env"
        if not env_path.exists():
            return
        try:
            lines = env_path.read_text(encoding="utf-8").splitlines()
            filtered = [
                ln
                for ln in lines
                if not ln.strip().startswith("TELEGRAM_CHAT_ID=")
                and not ln.strip().startswith("TELEGRAM_ALLOWED_CHAT_IDS=")
            ]
            filtered.append(f"TELEGRAM_CHAT_ID={chat_id}")
            filtered.append(f"TELEGRAM_ALLOWED_CHAT_IDS={chat_id}")
            env_path.write_text("\n".join(filtered) + "\n", encoding="utf-8")
        except Exception as exc:
            logger.debug("Could not persist paired TELEGRAM_CHAT_ID to .env: %s", exc)

    def _run_loop(self) -> None:
        try:
            me = self.notifier.get_me()
            self.bot_username = me.get("username")
            logger.info("TelegramBotPoller connected as @%s", self.bot_username)
        except Exception as exc:
            self.last_error = str(exc)
            logger.warning("TelegramBotPoller getMe failed: %s", exc)

        while not self._stop_event.is_set():
            try:
                data = self.notifier._call(
                    "getUpdates",
                    {
                        "offset": self._offset,
                        "timeout": 20,
                        "allowed_updates": ["message", "callback_query"],
                    },
                    timeout=28.0,
                )
                self.last_error = None
                for upd in data.get("result") or []:
                    self._offset = max(self._offset, int(upd.get("update_id", 0)) + 1)

                    cq = upd.get("callback_query")
                    if cq:
                        cq_id = str(cq.get("id") or "")
                        cq_data = str(cq.get("data") or "").strip()
                        cq_msg = cq.get("message") or {}
                        cq_chat_obj = cq_msg.get("chat") or {}
                        cq_chat_id = str(cq_chat_obj.get("id") or (cq.get("from") or {}).get("id") or "")
                        cq_msg_id = cq_msg.get("message_id")
                        if self.allowed_chat_ids and cq_chat_id not in self.allowed_chat_ids:
                            logger.info("Ignored Telegram callback from unauthorized chat_id=%s", cq_chat_id)
                            try:
                                self.notifier.answer_callback_query(
                                    cq_id, "⛔ Chat chưa được cấp quyền thao tác.", show_alert=True
                                )
                            except Exception:
                                pass
                            continue
                        res = self.handle_callback(cq_data)
                        try:
                            self.notifier.answer_callback_query(
                                cq_id,
                                text=str(res.get("toast") or "Đã xử lý"),
                                show_alert=bool(res.get("show_alert", False)),
                            )
                        except Exception as exc:
                            logger.debug("Failed answering callback query: %s", exc)
                        if res.get("clear_buttons") and cq_chat_id and cq_msg_id:
                            try:
                                self.notifier.edit_message_reply_markup(cq_chat_id, int(cq_msg_id), None)
                            except Exception as exc:
                                logger.debug("Failed clearing inline keyboard: %s", exc)
                        if res.get("reply_html") and cq_chat_id:
                            try:
                                self.notifier.send_message(str(res["reply_html"]), chat_id=cq_chat_id)
                            except Exception as exc:
                                logger.warning("Failed sending callback confirmation message: %s", exc)
                        continue

                    msg = upd.get("message") or {}
                    text = str(msg.get("text") or "").strip()
                    chat_obj = msg.get("chat") or {}
                    chat_id = str(chat_obj.get("id") or "")
                    if not text or not chat_id:
                        continue
                    # First-run auto-pairing when TELEGRAM_CHAT_ID is not yet configured
                    if not self.notifier.chat_id and not self.allowed_chat_ids and chat_obj.get("type") == "private":
                        self.notifier.chat_id = chat_id
                        self.allowed_chat_ids.add(chat_id)
                        self._persist_paired_chat_id(chat_id)
                        logger.info("Auto-paired Telegram owner chat_id=%s", chat_id)
                        self.notifier.send_message(
                            f"✅ <b>Đã ghép nối tự động Chat ID <code>{_esc(chat_id)}</code>!</b>\n"
                            "Từ giờ hệ thống sẽ tự gửi cảnh báo SL/TP/Entry tức thời về khung chat này.",
                            chat_id=chat_id,
                        )
                    if text.lower().startswith("/id"):
                        self.notifier.send_message(
                            f"🆔 Chat ID của bạn là: <code>{_esc(chat_id)}</code>\n"
                            "Hãy sao chép mã này dán vào ô <b>Telegram Chat ID</b> khi đăng ký tài khoản trên web để nhận thông báo sau khi được duyệt.",
                            chat_id=chat_id,
                        )
                        continue
                    is_owner = (not self.allowed_chat_ids) or (chat_id in self.allowed_chat_ids)
                    sub_user = self.subscriber_lookup(chat_id) if (not is_owner and self.subscriber_lookup) else None
                    if not is_owner and not sub_user:
                        if text.lower().startswith("/start"):
                            self.notifier.send_message(
                                f"👋 <b>Chào mừng bạn tới Trading Desk 24/7 Bot!</b>\n\n"
                                f"🆔 Telegram Chat ID của bạn là: <code>{_esc(chat_id)}</code>\n\n"
                                "Hãy dán mã Chat ID này vào form <b>Đăng ký tài khoản</b> trên website. "
                                "Ngay khi quản trị viên phê duyệt, bot sẽ tự động gửi tín hiệu, báo cáo AI và mở quyền tra cứu lệnh tại đây.",
                                chat_id=chat_id,
                            )
                        else:
                            logger.info("Ignored Telegram command from unauthorized chat_id=%s", chat_id)
                        continue
                    if text.startswith("/"):
                        if text.lower().split()[0].split("@")[0] in {"/ai", "/gemini", "/phantich"}:
                            try:
                                self.notifier.send_chat_action(chat_id=chat_id, action="typing")
                            except Exception:
                                pass
                        reply = self.handle_command(text)
                        if reply:
                            self.notifier.send_message(reply, chat_id=chat_id)
            except Exception as exc:
                self.last_error = str(exc)
                logger.debug("Telegram polling error: %s", exc)
                self._stop_event.wait(5.0)
