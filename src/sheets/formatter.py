"""Build Google Sheets payloads for the 4 automated market-chart tabs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pandas as pd

from src.config import AppConfig, AssetConfig
from src.indicators.scoring import rate_5_tier
from src.models import (
    ActiveOrderStatus,
    AssetPerformanceRow,
    AssetSummary,
    ClosedTradeSummary,
    CryptoDerivativesSnapshot,
    MarketSentimentSnapshot,
    ShortTimeframeSummary,
    TimeframeSnapshot,
    TradingPerformanceSummary,
)


def _r(val: float | None, decimals: int = 2) -> float | str:
    if val is None or pd.isna(val):
        return ""
    return round(float(val), decimals)


def _fmt_price(val: float | None, decimals: int = 2) -> float | str:
    return _r(val, decimals)


def _parse_sheet_number(raw: Any) -> float | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    s = str(raw).strip().replace("$", "").replace("đ", "").replace(" ", "")
    if not s:
        return None
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        parts = s.split(",")
        if len(parts) == 2 and len(parts[1]) <= 2:
            s = s.replace(",", ".")
        else:
            s = s.replace(",", "")
    try:
        return float(s)
    except ValueError:
        return None


def _parse_sheet_datetime(raw: Any) -> str:
    if raw is None or raw == "":
        return ""
    if isinstance(raw, (int, float)):
        # Google Sheets / Excel serial days from 1899-12-30
        dt = datetime(1899, 12, 30, tzinfo=timezone.utc) + timedelta(days=float(raw))
        return dt.strftime("%Y-%m-%d %H:%M")
    return str(raw)


def _match_symbol(raw_asset: str, price_map: dict[str, float]) -> str:
    token = raw_asset.strip().upper().split(" ")[0]
    if token in price_map:
        return token
    for sym in price_map:
        if sym in raw_asset.upper():
            return sym
    return token


def evaluate_active_orders(
    journal_rows: list[list[Any]],
    live_prices: dict[str, float],
) -> list[ActiveOrderStatus]:
    """Compare open/pending orders from 'Nhat ky Lenh' against current live prices."""
    results: list[ActiveOrderStatus] = []
    for offset, row in enumerate(journal_rows):
        if len(row) < 13:
            continue
        status = str(row[12]).strip()
        if status not in {"Đang mở", "Chờ khớp"}:
            continue

        raw_sym = str(row[1]).strip()
        sym = _match_symbol(raw_sym, live_prices)
        direction = str(row[4]).strip()
        entry = _parse_sheet_number(row[5])
        sl = _parse_sheet_number(row[6])
        tp2 = _parse_sheet_number(row[7])
        capital = _parse_sheet_number(row[8]) if len(row) > 8 else None
        tp1 = _parse_sheet_number(row[13]) if len(row) > 13 else None
        if entry is None or sl is None:
            continue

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

                if dist_sl is not None and dist_sl <= 0:
                    alert = "CẢNH BÁO: Giá đã chạm/vượt SL!"
                elif dist_sl is not None and dist_sl <= 1.5:
                    alert = f"Cảnh báo: Chỉ cách SL {dist_sl:.2f}%"
                elif dist_tp1 is not None and dist_tp1 <= 0:
                    alert = "TÍN HIỆU: Đã chạm vùng TP1 (Cân nhắc chốt 50% + BE)"
                elif dist_tp2 is not None and dist_tp2 <= 0:
                    alert = "TÍN HIỆU: Đã chạm vùng TP2!"
            else:  # Chờ khớp
                if (is_short and live >= entry) or ((not is_short) and live <= entry):
                    alert = "CHÚ Ý: Giá hiện tại đã chạm/vượt vùng Entry chờ khớp!"
                else:
                    alert = f"Cách Entry {abs(dist_entry):.2f}%"

        results.append(
            ActiveOrderStatus(
                row_num=6 + offset,
                order_time=_parse_sheet_datetime(row[0]),
                symbol=sym,
                timeframe=str(row[2]).strip(),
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


def summarize_trading_performance(journal_rows: list[list[Any]]) -> TradingPerformanceSummary:
    """Aggregate closed/open/pending trading stats from 'Nhat ky Lenh' rows."""
    excluded = {"Ví dụ", "Đã hủy", ""}
    closed_trades: list[ClosedTradeSummary] = []
    by_asset_acc: dict[str, dict[str, Any]] = {}
    total_orders = 0
    open_orders = 0
    pending_orders = 0

    def ensure_bucket(sym: str) -> dict[str, Any]:
        if sym not in by_asset_acc:
            by_asset_acc[sym] = {
                "total": 0,
                "closed": 0,
                "open": 0,
                "pending": 0,
                "wins": 0,
                "losses": 0,
                "net_pnl": 0.0,
            }
        return by_asset_acc[sym]

    for row in journal_rows:
        if len(row) < 13:
            continue
        raw_sym = str(row[1] or "").strip()
        status = str(row[12] or "").strip()
        if not raw_sym or status in excluded:
            continue
        sym = raw_sym.upper().split(" ")[0]
        bucket = ensure_bucket(sym)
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

        pnl = _parse_sheet_number(row[11]) if len(row) > 11 else None
        if pnl is None:
            continue
        bucket["closed"] += 1
        bucket["net_pnl"] += pnl
        if pnl > 0:
            bucket["wins"] += 1
        elif pnl < 0:
            bucket["losses"] += 1

        closed_trades.append(
            ClosedTradeSummary(
                order_time=_parse_sheet_datetime(row[0]),
                symbol=sym,
                timeframe=str(row[2] or "").strip(),
                direction=str(row[4] or "").strip(),
                entry=_parse_sheet_number(row[5]),
                exit_price=_parse_sheet_number(row[10]) if len(row) > 10 else None,
                pnl_usd=pnl,
                status=status,
                note=str(row[14] or "").strip() if len(row) > 14 else "",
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
        recent_closed=list(reversed(closed_trades[-6:])),
    )


def build_short_timeframe_rows(
    config: AppConfig,
    short_summaries: list[ShortTimeframeSummary],
    macro_snapshots: dict[str, dict[str, TimeframeSnapshot]],
    updated_at_local: str,
) -> list[list[Any]]:
    """Build rows for the dedicated 'Khung ngan 15p-30p-1H' intraday tab."""
    avg_short = (
        round(sum(s.short_weighted_score for s in short_summaries) / len(short_summaries), 1)
        if short_summaries
        else 0.0
    )

    def macro_short(sym: str) -> str:
        tf_map = macro_snapshots.get(sym, {})
        s15 = tf_map.get("15M")
        s1h = tf_map.get("1H") or tf_map.get("1D")
        ref = s15 or s1h
        if ref is None:
            return "N/A"
        chg = f" ({ref.change_pct:+.2f}%)" if ref.change_pct is not None else ""
        return f"{ref.close:.2f}{chg}"

    rows: list[list[Any]] = [
        [
            "PHÂN TÍCH ĐỒ THỊ KHUNG NGẮN 15 PHÚT - 30 PHÚT - 1 GIỜ (SCALPING / INTRADAY AI FEED)",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            f"Cập nhật: {updated_at_local} GMT+7",
        ],
        [
            f"Điểm TB Khung ngắn: {avg_short:+.1f} ({rate_5_tier(avg_short)}) | Rủi ro mẫu khung ngắn: ${int(config.short_fixed_risk_usd)}/lệnh",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            f"Vĩ mô 15p/1H -> DXY: {macro_short('DXY')} | US10Y: {macro_short('US10Y')} | NASDAQ: {macro_short('NASDAQ')} | VNINDEX: {macro_short('VNINDEX')}",
        ],
        [],
        ["BẢNG CHỈ BÁO & ĐIỂM VÀO LỆNH KHUNG NGẮN (15M 30% + 30M 30% + 1H 40%)"],
        [
            "Tài sản",
            "Đơn vị",
            "Giá Hiện tại",
            "15M %",
            "30M %",
            "1H %",
            "15M (30%)",
            "30M (30%)",
            "1H (40%)",
            "Điểm Khung ngắn",
            "Xếp hạng Ngắn hạn",
            "Ngữ cảnh 4H",
            "RSI 15M",
            "RSI 30M",
            "RSI 1H",
            "EMA20 (15M)",
            "EMA20 (30M)",
            "EMA20 (1H)",
            "MACD 15M",
            "MACD 30M",
            "MACD 1H",
            "ATR 15M %",
            "ATR 1H %",
            "S1 (1H)",
            "R1 (1H)",
            "Swing Low 15M",
            "Swing High 15M",
            "SL Gợi ý %",
            f"Vốn Risk ${int(config.short_fixed_risk_usd)}",
            "TP1 (1.5R)",
            "TP2 (2.5R)",
            "Tín hiệu Khung ngắn",
            "Nguồn",
            "TRAMA (1H)",
            "LuxAlgo S/R & TRAMA",
        ],
    ]

    dec_by_sym = {a.symbol: a.price_decimals for a in config.assets}
    for s in short_summaries:
        dec = dec_by_sym.get(s.symbol, 2)
        rows.append(
            [
                s.symbol,
                s.currency,
                _fmt_price(s.current_price, dec),
                _r(s.chg_15m_pct, 2),
                _r(s.chg_30m_pct, 2),
                _r(s.chg_1h_pct, 2),
                _r(s.score_15m, 1),
                _r(s.score_30m, 1),
                _r(s.score_1h, 1),
                _r(s.short_weighted_score, 1),
                s.short_rating,
                _r(s.context_4h_score, 1),
                _r(s.rsi_15m, 1),
                _r(s.rsi_30m, 1),
                _r(s.rsi_1h, 1),
                _fmt_price(s.ema20_15m, dec),
                _fmt_price(s.ema20_30m, dec),
                _fmt_price(s.ema20_1h, dec),
                s.macd_15m_state,
                s.macd_30m_state,
                s.macd_1h_state,
                _r(s.atr_15m_pct, 2),
                _r(s.atr_1h_pct, 2),
                _fmt_price(s.s1_1h, dec),
                _fmt_price(s.r1_1h, dec),
                _fmt_price(s.swing_low_15m, dec),
                _fmt_price(s.swing_high_15m, dec),
                _r(s.short_sl_pct, 2),
                _r(s.short_pos_usd, 2),
                _fmt_price(s.short_tp1, dec),
                _fmt_price(s.short_tp2, dec),
                s.short_signal,
                s.source_summary,
                _fmt_price(s.trama_1h, dec),
                s.sr_break_15m_1h,
            ]
        )
    return rows


def build_indicators_rows(
    all_assets: tuple[AssetConfig, ...],
    snapshots_by_symbol: dict[str, dict[str, TimeframeSnapshot]],
    updated_at_local: str,
) -> list[list[Any]]:
    """Build rows for the 'Du lieu Do thi' tab."""
    header = [
        "Tài sản",
        "Nhóm",
        "Đơn vị",
        "Khung TG",
        "Thời gian nến (GMT+7)",
        "Trạng thái nến",
        "Phiên / Sàn",
        "Open",
        "High",
        "Low",
        "Close",
        "Thay đổi %",
        "Volume",
        "Vol Ratio (vs SMA20)",
        "EMA7",
        "EMA20",
        "EMA50",
        "EMA200",
        "% vs EMA20",
        "% vs EMA50",
        "% vs EMA200",
        "Xếp lớp MA",
        "RSI(14)",
        "Trạng thái RSI",
        "StochRSI K",
        "StochRSI D",
        "MACD",
        "MACD Signal",
        "MACD Hist",
        "Trạng thái MACD",
        "BB Upper",
        "BB Mid",
        "BB Lower",
        "BB Width %",
        "BB %B",
        "ATR(14)",
        "ATR %",
        "ADX(14)",
        "+DI(14)",
        "-DI(14)",
        "Pivot",
        "R1",
        "S1",
        "R2",
        "S2",
        "Swing High 20",
        "Swing Low 20",
        "Mẫu hình nến",
        "Cấu trúc giá",
        "Điểm Khung (-10..+10)",
        "Tín hiệu Nhanh",
        "Nến đã đóng gần nhất",
        "Close đã đóng",
        "RSI14 đã đóng",
        "TRAMA(99)",
        "TRAMA Trạng thái",
        "S/R Kháng cự (LuxAlgo)",
        "S/R Hỗ trợ (LuxAlgo)",
        "Vol Osc % (5/10)",
        "S/R Breaks (LuxAlgo)",
        "Nguồn dữ liệu",
        "Cập nhật lúc (GMT+7)",
    ]

    rows: list[list[Any]] = [header]
    for asset in all_assets:
        tf_map = snapshots_by_symbol.get(asset.symbol, {})
        dec = asset.price_decimals
        for tf in asset.timeframes:
            snap = tf_map.get(tf)
            if snap is None:
                continue
            rows.append(
                [
                    snap.symbol,
                    snap.category,
                    snap.currency,
                    snap.timeframe,
                    snap.candle_time_local,
                    snap.candle_status,
                    snap.market_state,
                    _fmt_price(snap.open, dec),
                    _fmt_price(snap.high, dec),
                    _fmt_price(snap.low, dec),
                    _fmt_price(snap.close, dec),
                    _r(snap.change_pct, 2),
                    _r(snap.volume, 2),
                    _r(snap.vol_ratio, 2),
                    _fmt_price(snap.ema7, dec),
                    _fmt_price(snap.ema20, dec),
                    _fmt_price(snap.ema50, dec),
                    _fmt_price(snap.ema200, dec),
                    _r(snap.pct_vs_ema20, 2),
                    _r(snap.pct_vs_ema50, 2),
                    _r(snap.pct_vs_ema200, 2),
                    snap.ma_alignment,
                    _r(snap.rsi14, 2),
                    snap.rsi_status,
                    _r(snap.stoch_k, 1),
                    _r(snap.stoch_d, 1),
                    _r(snap.macd, 4 if dec >= 2 else 2),
                    _r(snap.macd_signal, 4 if dec >= 2 else 2),
                    _r(snap.macd_hist, 4 if dec >= 2 else 2),
                    snap.macd_state,
                    _fmt_price(snap.bb_upper, dec),
                    _fmt_price(snap.bb_mid, dec),
                    _fmt_price(snap.bb_lower, dec),
                    _r(snap.bb_width_pct, 2),
                    _r(snap.bb_pct_b, 2),
                    _fmt_price(snap.atr14, dec),
                    _r(snap.atr_pct, 2),
                    _r(snap.adx14, 1),
                    _r(snap.plus_di, 1),
                    _r(snap.minus_di, 1),
                    _fmt_price(snap.pivot, dec),
                    _fmt_price(snap.r1, dec),
                    _fmt_price(snap.s1, dec),
                    _fmt_price(snap.r2, dec),
                    _fmt_price(snap.s2, dec),
                    _fmt_price(snap.swing_high_20, dec),
                    _fmt_price(snap.swing_low_20, dec),
                    snap.candle_pattern,
                    snap.structure,
                    _r(snap.tf_score, 1),
                    snap.signal_summary,
                    snap.last_closed_time_local,
                    _fmt_price(snap.last_closed_close, dec),
                    _r(snap.last_closed_rsi14, 2),
                    _fmt_price(snap.trama, dec),
                    snap.trama_state,
                    _fmt_price(snap.sr_resistance, dec),
                    _fmt_price(snap.sr_support, dec),
                    _r(snap.vol_osc_pct, 2),
                    snap.sr_break_signal,
                    snap.source,
                    updated_at_local,
                ]
            )
    return rows


def build_candles_history_rows(
    config: AppConfig,
    snapshots_by_symbol: dict[str, dict[str, TimeframeSnapshot]],
    updated_at_local: str,
) -> list[list[Any]]:
    """Build recent OHLCV candlestick sequence rows for the 'Nen Lich su' tab."""
    header = [
        "Tài sản",
        "Khung TG",
        "Thứ tự (0=Mới nhất)",
        "Thời gian mở (GMT+7)",
        "Trạng thái",
        "Open",
        "High",
        "Low",
        "Close",
        "Thay đổi %",
        "Volume",
        "Vol Ratio",
        "EMA20",
        "EMA50",
        "RSI(14)",
        "Mẫu hình nến",
        "Cập nhật lúc (GMT+7)",
    ]
    rows: list[list[Any]] = [header]

    def append_asset_bars(asset: AssetConfig, bar_limits: dict[str, int]) -> None:
        tf_map = snapshots_by_symbol.get(asset.symbol, {})
        dec = asset.price_decimals
        for tf, limit in bar_limits.items():
            snap = tf_map.get(tf)
            if snap is None or snap.history_df is None or snap.history_df.empty:
                continue
            hist = snap.history_df.copy()
            hist["chg_pct"] = hist["close"].pct_change() * 100.0
            tail = hist.tail(limit).iloc[::-1]  # newest first so Gemini reads top-down
            for bar_idx, (_, bar) in enumerate(tail.iterrows()):
                open_local = pd.Timestamp(bar["open_time"]).tz_convert(config.timezone).strftime("%Y-%m-%d %H:%M")
                rows.append(
                    [
                        asset.symbol,
                        tf,
                        bar_idx,
                        open_local,
                        "Đã đóng" if bool(bar["is_closed"]) else "Đang chạy",
                        _fmt_price(bar["open"], dec),
                        _fmt_price(bar["high"], dec),
                        _fmt_price(bar["low"], dec),
                        _fmt_price(bar["close"], dec),
                        _r(bar["chg_pct"], 2),
                        _r(bar["volume"], 2),
                        _r(bar["vol_ratio"], 2),
                        _fmt_price(bar["ema20"], dec),
                        _fmt_price(bar["ema50"], dec),
                        _r(bar["rsi14"], 2),
                        str(bar["candle_pattern"]),
                        updated_at_local,
                    ]
                )

    for asset in config.assets:
        append_asset_bars(asset, config.history_bars_export)
    for macro in config.macro_assets:
        append_asset_bars(macro, config.macro_history_bars_export)
    return rows


def build_macro_derivatives_rows(
    config: AppConfig,
    derivatives: list[CryptoDerivativesSnapshot],
    sentiment: MarketSentimentSnapshot,
    macro_snapshots: dict[str, dict[str, TimeframeSnapshot]],
    updated_at_local: str,
) -> list[list[Any]]:
    """Build rows for the 'Vi mo & Derivatives' tab."""
    rows: list[list[Any]] = [
        ["DỮ LIỆU VĨ MÔ, PHÁI SINH CRYPTO & TÂM LÝ THỊ TRƯỜNG", "", "", "", "", "", "", "", "", "", f"Cập nhật: {updated_at_local}"],
        [],
        ["1. TÂM LÝ THỊ TRƯỜNG CRYPTO (SENTIMENT & DOMINANCE)"],
        ["Chỉ số", "Giá trị", "Phân loại / Đơn vị", "Nguồn", "Ghi chú"],
        [
            "Crypto Fear & Greed Index",
            sentiment.fear_greed_value if sentiment.fear_greed_value is not None else "",
            sentiment.fear_greed_label,
            sentiment.source,
            "0-24: Extreme Fear | 25-49: Fear | 50-74: Greed | 75-100: Extreme Greed",
        ],
        ["BTC Dominance (%)", _r(sentiment.btc_dominance_pct, 2), "%", sentiment.source, "Tỷ trọng vốn hóa Bitcoin"],
        ["ETH Dominance (%)", _r(sentiment.eth_dominance_pct, 2), "%", sentiment.source, "Tỷ trọng vốn hóa Ethereum"],
        ["Tổng Vốn hóa Crypto ($B)", _r(sentiment.total_mcap_usd_b, 2), "Tỷ USD", sentiment.source, "Toàn thị trường"],
        [],
        ["2. DỮ LIỆU PHÁI SINH CRYPTO PERPETUAL (FUNDING RATE, OI, LONG/SHORT, TAKER)"],
        [
            "Tài sản",
            "Mark Price",
            "Index Price",
            "Basis %",
            "Funding Rate (8h %)",
            "Funding Năm (%)",
            "Open Interest (Coins)",
            "Open Interest ($M)",
            "Long/Short Ratio",
            "Taker Buy/Sell Ratio",
            "Nhận định Phái sinh",
            "Nguồn",
        ],
    ]
    for d in derivatives:
        oi_m = (d.open_interest_usd / 1_000_000.0) if d.open_interest_usd is not None else None
        rows.append(
            [
                d.symbol,
                _r(d.mark_price, 2),
                _r(d.index_price, 2),
                _r(d.basis_pct, 3),
                _r(d.funding_rate_pct, 4),
                _r(d.annualized_funding_pct, 2),
                _r(d.open_interest_coins, 2),
                _r(oi_m, 2),
                _r(d.long_short_ratio, 2),
                _r(d.taker_buy_sell_ratio, 2),
                d.sentiment_note,
                d.source,
            ]
        )

    rows.extend(
        [
            [],
            ["3. CHỈ SỐ VĨ MÔ & THỊ TRƯỜNG CHUNG (DXY, US10Y, NASDAQ, SP500, VIX, VNINDEX)"],
            [
                "Chỉ số",
                "Tên",
                "Khung TG",
                "Thời gian (GMT+7)",
                "Giá trị",
                "Thay đổi %",
                "EMA20",
                "EMA50",
                "RSI(14)",
                "Cấu trúc",
                "Điểm (-10..+10)",
                "Nguồn",
            ],
        ]
    )
    for macro in config.macro_assets:
        tf_map = macro_snapshots.get(macro.symbol, {})
        dec = macro.price_decimals
        for tf in macro.timeframes:
            snap = tf_map.get(tf)
            if snap is None:
                continue
            rows.append(
                [
                    snap.symbol,
                    snap.name,
                    snap.timeframe,
                    snap.candle_time_local,
                    _fmt_price(snap.close, dec),
                    _r(snap.change_pct, 2),
                    _fmt_price(snap.ema20, dec),
                    _fmt_price(snap.ema50, dec),
                    _r(snap.rsi14, 2),
                    snap.structure,
                    _r(snap.tf_score, 1),
                    snap.source,
                ]
            )
    return rows


def build_gemini_summary_rows(
    config: AppConfig,
    summaries: list[AssetSummary],
    macro_snapshots: dict[str, dict[str, TimeframeSnapshot]],
    sentiment: MarketSentimentSnapshot,
    active_orders: list[ActiveOrderStatus],
    errors: list[str],
    updated_at_local: str,
    performance: TradingPerformanceSummary | None = None,
) -> list[list[Any]]:
    """Build the single-glance executive sheet 'Tom tat Gemini'."""
    avg_score = round(sum(s.weighted_score for s in summaries) / len(summaries), 1) if summaries else 0.0
    overall_rating = rate_5_tier(avg_score)

    def macro_str(sym: str) -> str:
        tf_map = macro_snapshots.get(sym, {})
        snap = tf_map.get("1H") or tf_map.get("1D")
        if snap is None:
            return "N/A"
        chg = f" ({snap.change_pct:+.2f}%)" if snap.change_pct is not None else ""
        return f"{snap.close:.2f}{chg}"

    rows: list[list[Any]] = [
        [
            "TỔNG HỢP DỮ LIỆU ĐỒ THỊ 24/24 CHO GEMINI (MULTI-TIMEFRAME TRADING FEED)",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            f"Cập nhật: {updated_at_local} GMT+7",
        ],
        [
            f"Trạng thái hệ thống: {len(summaries)}/{len(config.assets)} tài sản OK | Điểm TB: {avg_score:+.1f} ({overall_rating})",
            "",
            "",
            "",
            "",
            "",
            "",
            f"Fear & Greed: {sentiment.fear_greed_value or 'N/A'} ({sentiment.fear_greed_label}) | BTC.D: {sentiment.btc_dominance_pct:.2f}%"
            if sentiment.btc_dominance_pct
            else f"Fear & Greed: {sentiment.fear_greed_value or 'N/A'} ({sentiment.fear_greed_label})",
            "",
            "",
            "",
            "",
            "",
            f"DXY: {macro_str('DXY')} | US10Y: {macro_str('US10Y')} | NASDAQ: {macro_str('NASDAQ')} | VNINDEX: {macro_str('VNINDEX')}",
        ],
        [],
        ["1. MA TRẬN ĐIỂM HỘI TỤ TỰ ĐỘNG & CHỈ BÁO ĐỒ THỊ (Cập nhật hàng giờ)"],
        [
            "Tài sản",
            "Đơn vị",
            "Giá Hiện tại",
            "1H %",
            "1D %",
            "1M (20%)",
            "1W (30%)",
            "1D (30%)",
            "4H (20%)",
            "1H Score",
            "Điểm Hội tụ",
            "Xếp hạng 5 bậc",
            "Tín hiệu Trigger 1H",
            "RSI 4H",
            "RSI 1D",
            "EMA20 (4H)",
            "EMA50 (4H)",
            "ATR 4H %",
            "Hỗ trợ gần",
            "Kháng cự gần",
            f"SL Gợi ý %",
            f"Vốn Risk ${int(config.fixed_risk_usd)}",
            "TP1 (1.5R)",
            "TP2 (2.5R)",
            "Cảnh báo Đồ thị",
            "Nguồn",
        ],
    ]

    dec_by_sym = {a.symbol: a.price_decimals for a in config.assets}
    for s in summaries:
        dec = dec_by_sym.get(s.symbol, 2)
        rows.append(
            [
                s.symbol,
                s.currency,
                _fmt_price(s.current_price, dec),
                _r(s.change_1h_pct, 2),
                _r(s.change_1d_pct, 2),
                _r(s.score_1m, 1),
                _r(s.score_1w, 1),
                _r(s.score_1d, 1),
                _r(s.score_4h, 1),
                _r(s.score_1h, 1),
                _r(s.weighted_score, 1),
                s.rating_5_tier,
                s.trigger_1h,
                _r(s.rsi_4h, 1),
                _r(s.rsi_1d, 1),
                _fmt_price(s.ema20_4h, dec),
                _fmt_price(s.ema50_4h, dec),
                _r(s.atr_4h_pct, 2),
                _fmt_price(s.support_near, dec),
                _fmt_price(s.resistance_near, dec),
                _r(s.suggested_sl_pct, 2),
                _r(s.suggested_position_usd, 2),
                _fmt_price(s.tp1_price, dec),
                _fmt_price(s.tp2_price, dec),
                s.alerts,
                s.source_summary,
            ]
        )

    rows.extend(
        [
            [],
            ["2. GIÁM SÁT LỆNH ĐANG MỞ & CHỜ KHỚP (Tự động đối chiếu từ tab 'Nhat ky Lenh')"],
            [
                "Dòng",
                "Ngày giờ lệnh",
                "Tài sản",
                "Khung",
                "Chiều",
                "Trạng thái",
                "Entry",
                "SL",
                "TP1",
                "TP2",
                "Vốn ($)",
                "Giá Live",
                "PnL Tạm tính ($)",
                "R Tạm tính",
                "% Cách Entry",
                "% Cách SL",
                "% Cách TP1",
                "% Cách TP2",
                "Cảnh báo Lệnh",
            ],
        ]
    )
    if active_orders:
        for o in active_orders:
            dec = dec_by_sym.get(o.symbol, 2)
            rows.append(
                [
                    o.row_num,
                    o.order_time,
                    o.symbol,
                    o.timeframe,
                    o.direction,
                    o.status,
                    _fmt_price(o.entry, dec),
                    _fmt_price(o.sl, dec),
                    _fmt_price(o.tp1, dec),
                    _fmt_price(o.tp2, dec),
                    _r(o.capital_usd, 2),
                    _fmt_price(o.live_price, dec),
                    _r(o.unrealized_pnl_usd, 2),
                    _r(o.unrealized_r, 2),
                    _r(o.dist_to_entry_pct, 2),
                    _r(o.dist_to_sl_pct, 2),
                    _r(o.dist_to_tp1_pct, 2),
                    _r(o.dist_to_tp2_pct, 2),
                    o.alert,
                ]
            )
    else:
        rows.append(["Không có lệnh Đang mở / Chờ khớp hoặc chưa đọc được 'Nhat ky Lenh'"])

    if performance is not None:
        rows.extend(
            [
                [],
                ["3. TỔNG HỢP KẾT QUẢ GIAO DỊCH (Đối chiếu từ 'Nhat ky Lenh')"],
                [
                    "Tổng lệnh",
                    "Đã đóng",
                    "Đang mở",
                    "Chờ khớp",
                    "Thắng",
                    "Thua",
                    "Win Rate %",
                    "Lãi/Lỗ Ròng ($)",
                    "Tổng Lãi ($)",
                    "Tổng Lỗ ($)",
                    "Profit Factor",
                    "PnL TB/lệnh ($)",
                ],
                [
                    performance.total_orders,
                    performance.closed_orders,
                    performance.open_orders,
                    performance.pending_orders,
                    performance.wins,
                    performance.losses,
                    _r(performance.win_rate_pct, 1),
                    _r(performance.net_pnl_usd, 2),
                    _r(performance.gross_profit_usd, 2),
                    _r(performance.gross_loss_usd, 2),
                    _r(performance.profit_factor, 2),
                    _r(performance.avg_pnl_usd, 2),
                ],
                [
                    "Tài sản",
                    "Tổng lệnh",
                    "Đã đóng",
                    "Đang mở",
                    "Chờ khớp",
                    "Thắng",
                    "Thua",
                    "Win Rate %",
                    "Lãi/Lỗ Ròng ($)",
                ],
            ]
        )
        for arow in performance.by_asset:
            rows.append(
                [
                    arow.symbol,
                    arow.total_orders,
                    arow.closed_orders,
                    arow.open_orders,
                    arow.pending_orders,
                    arow.wins,
                    arow.losses,
                    _r(arow.win_rate_pct, 1),
                    _r(arow.net_pnl_usd, 2),
                ]
            )
        if performance.recent_closed:
            rows.extend(
                [
                    ["Lịch sử đóng gần nhất", "Tài sản", "Khung", "Chiều", "Entry", "Exit", "PnL ($)", "Trạng thái", "Ghi chú"],
                ]
            )
            for ct in performance.recent_closed:
                dec = dec_by_sym.get(ct.symbol, 2)
                rows.append(
                    [
                        ct.order_time,
                        ct.symbol,
                        ct.timeframe,
                        ct.direction,
                        _fmt_price(ct.entry, dec),
                        _fmt_price(ct.exit_price, dec),
                        _r(ct.pnl_usd, 2),
                        ct.status,
                        ct.note,
                    ]
                )

    rows.extend([[], ["4. NHẬT KÝ CHẠY HỆ THỐNG"]])
    if errors:
        for err in errors:
            rows.append(["LỖI", err])
    else:
        rows.append(["OK", f"Thu thập đầy đủ dữ liệu đồ thị lúc {updated_at_local} GMT+7 không có lỗi."])

    return rows
