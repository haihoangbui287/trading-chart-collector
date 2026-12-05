"""Multi-timeframe confluence scoring, 1H triggers, and $100 fixed-risk sizing."""

from __future__ import annotations

from src.config import AssetConfig
from src.models import AssetSummary, TimeframeSnapshot


def rate_5_tier(score: float) -> str:
    """Map confluence score [-10..+10] to the 5-tier rating used in the workbook."""
    if score >= 5.5:
        return "STRONG LONG"
    if score >= 1.5:
        return "MILD LONG"
    if score > -1.5:
        return "NEUTRAL / HOLD"
    if score > -5.5:
        return "MILD SHORT"
    return "STRONG SHORT"


def _build_1h_trigger(snap_1h: TimeframeSnapshot | None, snap_4h: TimeframeSnapshot | None) -> str:
    if snap_1h is None:
        return "Thiếu dữ liệu 1H"
    notes: list[str] = []
    if snap_1h.macd_state in {"Bullish Cross (Cắt lên)", "Bearish Cross (Cắt xuống)"}:
        notes.append(f"MACD 1H {snap_1h.macd_state}")
    if snap_1h.vol_ratio is not None and snap_1h.vol_ratio >= 1.5:
        notes.append(f"Vol 1H {snap_1h.vol_ratio:.1f}x")
    if snap_1h.rsi14 is not None:
        if snap_1h.rsi14 <= 30.0:
            notes.append(f"RSI 1H quá bán ({snap_1h.rsi14:.1f})")
        elif snap_1h.rsi14 >= 70.0:
            notes.append(f"RSI 1H quá mua ({snap_1h.rsi14:.1f})")
    if "Breakout" in snap_1h.structure or "Breakdown" in snap_1h.structure:
        notes.append(snap_1h.structure)
    if snap_1h.candle_pattern not in {"Bull Candle", "Bear Candle", "Flat"}:
        notes.append(snap_1h.candle_pattern)

    if snap_4h is not None and snap_4h.ema20 is not None:
        if snap_1h.close > snap_4h.ema20 and snap_4h.tf_score < 0:
            notes.append("Đang test vượt EMA20 4H")
        elif snap_1h.close < snap_4h.ema20 and snap_4h.tf_score > 0:
            notes.append("Đang test dưới EMA20 4H")

    return " | ".join(notes) if notes else f"1H {snap_1h.structure} (RSI {snap_1h.rsi14:.1f})" if snap_1h.rsi14 else "Bình thường"


def summarize_asset(
    asset: AssetConfig,
    snapshots: dict[str, TimeframeSnapshot],
    weights: dict[str, float],
    fixed_risk_usd: float = 100.0,
) -> AssetSummary:
    """Combine timeframe snapshots into one multi-timeframe summary row."""
    score_1m = snapshots["1M"].tf_score if "1M" in snapshots else None
    score_1w = snapshots["1W"].tf_score if "1W" in snapshots else None
    score_1d = snapshots["1D"].tf_score if "1D" in snapshots else None
    score_4h = snapshots["4H"].tf_score if "4H" in snapshots else None
    score_1h = snapshots["1H"].tf_score if "1H" in snapshots else None

    weighted_num = 0.0
    weighted_den = 0.0
    for tf, w in weights.items():
        if tf in snapshots:
            weighted_num += w * snapshots[tf].tf_score
            weighted_den += w
    weighted_score = round(weighted_num / weighted_den, 1) if weighted_den > 0 else 0.0
    rating = rate_5_tier(weighted_score)

    ref = snapshots.get("1H") or snapshots.get("4H") or snapshots.get("1D") or next(iter(snapshots.values()))
    snap_1h = snapshots.get("1H")
    snap_4h = snapshots.get("4H")
    snap_1d = snapshots.get("1D")

    current_price = ref.close
    change_1h_pct = snap_1h.change_pct if snap_1h else None
    change_1d_pct = snap_1d.change_pct if snap_1d else None

    # Support / Resistance anchored to 4H swings & 1D pivots (ignore ultra-narrow after-hours 4H pivots).
    use_4h_pivot = (
        snap_4h is not None
        and snap_4h.r1 is not None
        and snap_4h.s1 is not None
        and snap_4h.atr14 is not None
        and (snap_4h.r1 - snap_4h.s1) >= 0.6 * snap_4h.atr14
    )
    support_candidates = [
        v
        for v in (
            snap_4h.swing_low_20 if snap_4h else None,
            snap_4h.s1 if use_4h_pivot else None,
            snap_1d.s1 if snap_1d else None,
            snap_1d.swing_low_20 if snap_1d else None,
        )
        if v is not None and v <= current_price
    ]
    resistance_candidates = [
        v
        for v in (
            snap_4h.swing_high_20 if snap_4h else None,
            snap_4h.r1 if use_4h_pivot else None,
            snap_1d.r1 if snap_1d else None,
            snap_1d.swing_high_20 if snap_1d else None,
        )
        if v is not None and v >= current_price
    ]
    support_near = max(support_candidates) if support_candidates else (snap_4h.swing_low_20 if snap_4h else None)
    resistance_near = min(resistance_candidates) if resistance_candidates else (snap_4h.swing_high_20 if snap_4h else None)

    atr_ref = snap_4h if (snap_4h and snap_4h.atr_pct) else snap_1d
    atr_pct = atr_ref.atr_pct if atr_ref else None
    suggested_sl_pct: float | None = None
    suggested_pos_usd: float | None = None
    tp1_price: float | None = None
    tp2_price: float | None = None

    if atr_pct is not None and atr_pct > 0:
        # 1.5x ATR(4H) floor 1.5%..12% avoids oversized leverage on calm bars.
        sl_pct = max(1.5, min(12.0, 1.5 * atr_pct))
        suggested_sl_pct = round(sl_pct, 2)
        if asset.currency == "USD":
            suggested_pos_usd = round(fixed_risk_usd / (sl_pct / 100.0), 2)
        sl_ratio = sl_pct / 100.0
        if weighted_score >= 0:
            tp1_price = round(current_price * (1.0 + 1.5 * sl_ratio), asset.price_decimals)
            tp2_price = round(current_price * (1.0 + 2.5 * sl_ratio), asset.price_decimals)
        else:
            tp1_price = round(current_price * (1.0 - 1.5 * sl_ratio), asset.price_decimals)
            tp2_price = round(current_price * (1.0 - 2.5 * sl_ratio), asset.price_decimals)

    alerts: list[str] = []
    if snap_4h and snap_4h.bb_width_pct is not None and snap_4h.bb_width_pct < 3.5:
        alerts.append("BB 4H siết chặt (Sắp có biến động mạnh)")
    if snap_1d and snap_1d.rsi14 is not None:
        if snap_1d.rsi14 <= 30:
            alerts.append(f"RSI 1D quá bán ({snap_1d.rsi14:.1f})")
        elif snap_1d.rsi14 >= 70:
            alerts.append(f"RSI 1D quá mua ({snap_1d.rsi14:.1f})")
    if snap_1h and snap_1h.vol_ratio is not None and snap_1h.vol_ratio >= 1.8:
        alerts.append(f"Volume 1H bùng nổ ({snap_1h.vol_ratio:.1f}x)")
    if snap_4h and snap_4h.adx14 is not None and snap_4h.adx14 >= 28:
        alerts.append(f"Xu hướng 4H mạnh (ADX {snap_4h.adx14:.1f})")

    sources = sorted({s.source for s in snapshots.values()})
    return AssetSummary(
        symbol=asset.symbol,
        name=asset.name,
        category=asset.category,
        currency=asset.currency,
        current_price=current_price,
        change_1h_pct=change_1h_pct,
        change_1d_pct=change_1d_pct,
        score_1m=score_1m,
        score_1w=score_1w,
        score_1d=score_1d,
        score_4h=score_4h,
        score_1h=score_1h,
        weighted_score=weighted_score,
        rating_5_tier=rating,
        trigger_1h=_build_1h_trigger(snap_1h, snap_4h),
        rsi_4h=snap_4h.rsi14 if snap_4h else None,
        rsi_1d=snap_1d.rsi14 if snap_1d else None,
        ema20_4h=snap_4h.ema20 if snap_4h else None,
        ema50_4h=snap_4h.ema50 if snap_4h else None,
        atr_4h_pct=snap_4h.atr_pct if snap_4h else None,
        support_near=support_near,
        resistance_near=resistance_near,
        suggested_sl_pct=suggested_sl_pct,
        suggested_position_usd=suggested_pos_usd,
        tp1_price=tp1_price,
        tp2_price=tp2_price,
        alerts=" | ".join(alerts) if alerts else "Ổn định",
        source_summary=", ".join(sources),
    )
