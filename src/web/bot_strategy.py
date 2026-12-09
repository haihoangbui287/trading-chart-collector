"""Trading Bot strategy engine implementing Long/Short Multi-TF & 15M-30M-1H skills."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from src.models import (
    ActiveOrderStatus,
    AssetSummary,
    CryptoDerivativesSnapshot,
    ShortTimeframeSummary,
    TradingPerformanceSummary,
)

CORRELATED_CRYPTO_BASKET = {"BTC", "ETH", "BNB"}

BTC_DCA_ZONES: tuple[tuple[float, str, int], ...] = (
    (30500.0, "Đáy chu kỳ sâu (-75% Bear)", 30),
    (35000.0, "Pivot S2 1D ($35,000)", 20),
    (37000.0, "Balanced Price On-chain ($37,000)", 30),
    (39200.0, "Pivot S2 1M ($39,200)", 25),
    (40500.0, "Pivot S1 1D ($40,500)", 25),
)

_REVERSAL_BULL_PATTERNS = {"Bullish Engulfing", "Bullish Pinbar", "Hammer"}
_REVERSAL_BEAR_PATTERNS = {"Bearish Engulfing", "Bearish Pinbar", "Shooting Star"}


@dataclass
class PortfolioGovernance:
    open_heat_usd: float
    max_heat_usd: float
    base_4h_risk_usd: float
    effective_4h_risk_usd: float
    effective_short_risk_usd: float
    downscaled_to_50: bool
    downscale_reason: str
    consecutive_losses_today: int
    circuit_breaker_active: bool
    active_correlated_directions: set[str] = field(default_factory=set)
    latest_reflection: str = ""


@dataclass
class AssetFilterReport:
    symbol: str
    absorption_long: bool = False
    rejection_short: bool = False
    short_squeeze_guard: bool = False
    rsi_1d_oversold: bool = False
    at_hard_res_rejection: bool = False
    block_short: bool = False
    block_long_chase: bool = False
    soft_sl_short: bool = False
    soft_sl_long: bool = False
    reasons: list[str] = field(default_factory=list)


def _get_tf_field(snap_or_dict: Any, key: str, default: Any = None) -> Any:
    if snap_or_dict is None:
        return default
    if isinstance(snap_or_dict, dict):
        return snap_or_dict.get(key, default)
    return getattr(snap_or_dict, key, default)


def _get_tf_candles(snap_or_dict: Any, limit: int = 30) -> list[dict[str, float | bool]]:
    if snap_or_dict is None:
        return []
    if isinstance(snap_or_dict, dict):
        raw = snap_or_dict.get("candles") or []
        return [c for c in raw[-limit:] if c.get("low") is not None and c.get("high") is not None]
    hist = getattr(snap_or_dict, "history_df", None)
    if hist is None or hist.empty:
        return []
    rows = []
    for _, row in hist.tail(limit).iterrows():
        rows.append(
            {
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row["volume"]),
                "is_closed": bool(row.get("is_closed", True)),
            }
        )
    return rows


def _extract_event_timestamp(order: dict[str, Any], default_date: str) -> str:
    note = str(order.get("note") or "")
    m = re.search(r"lúc\s+(\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2}(?::\d{2})?)?)", note)
    if m:
        ts = m.group(1)
        return ts if len(ts) >= 16 else f"{ts} 00:00"
    ot = str(order.get("order_time") or "")
    return ot if len(ot) >= 16 else (f"{ot[:10]} 00:00" if len(ot) >= 10 else f"{default_date} 00:00")


def _recent_window_stats(all_orders: list[dict[str, Any]], window: int = 10) -> tuple[int, float, float]:
    closed = [
        o for o in all_orders
        if o.get("status") in {"Chốt lời", "Cắt lỗ", "Đóng tay"} and o.get("pnl_usd") is not None
    ]
    sample = closed[:window]  # list_orders is newest-first
    if not sample:
        return 0, 0.0, 0.0
    wins = sum(1 for o in sample if float(o["pnl_usd"]) > 0)
    gp = sum(float(o["pnl_usd"]) for o in sample if float(o["pnl_usd"]) > 0)
    gl = sum(float(o["pnl_usd"]) for o in sample if float(o["pnl_usd"]) < 0)
    wr = (wins / len(sample)) * 100.0
    pf = (gp / abs(gl)) if gl < 0 else (99.99 if gp > 0 else 0.0)
    return len(sample), wr, pf


def assess_portfolio_context(
    perf: TradingPerformanceSummary,
    all_orders: list[dict[str, Any]],
    active_orders: list[ActiveOrderStatus],
    base_4h_risk: float = 100.0,
    base_short_risk: float = 50.0,
    tz_name: str = "Asia/Bangkok",
    cb_reset_at: str = "",
) -> PortfolioGovernance:
    """Evaluate Portfolio Heat, dynamic $100->$50 risk scaling, Circuit Breaker, and correlation locks."""
    today_str = datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d")
    open_heat = sum(
        (o.capital_usd * abs(o.entry - o.sl) / o.entry)
        for o in active_orders
        if o.status == "Đang mở" and o.capital_usd and o.entry > 0
    )

    corr_dirs: set[str] = set()
    for o in active_orders:
        if o.symbol in CORRELATED_CRYPTO_BASKET and o.status in {"Đang mở", "Chờ khớp"}:
            corr_dirs.add("SHORT" if "short" in o.direction.lower() else "LONG")

    # Consecutive losses on today's local date (respecting optional cb_reset_at cut-off)
    consec_losses_today = 0
    for o in all_orders:
        st = o.get("status")
        if st not in {"Cắt lỗ", "Chốt lời", "Đóng tay"} or o.get("pnl_usd") is None:
            continue
        ev_ts = _extract_event_timestamp(o, today_str)
        if ev_ts[:10] != today_str:
            break
        if cb_reset_at and ev_ts < cb_reset_at[:16]:
            break
        if float(o["pnl_usd"]) < 0:
            consec_losses_today += 1
        elif float(o["pnl_usd"]) > 0:
            break

    # Dynamic Drawdown Scaling ($100 -> $50)
    sample_n, rec_wr, rec_pf = _recent_window_stats(all_orders, window=10)
    downscaled = False
    reasons: list[str] = []
    if perf.closed_orders >= 3:
        if perf.net_pnl_usd <= -250.0:
            downscaled = True
            reasons.append(f"PnL ròng {perf.net_pnl_usd:+.0f}$ (Drawdown)")
        if sample_n >= 3 and (rec_wr < 35.0 or rec_pf < 1.0):
            # Recovery check: if latest 5+ trades already recovered above 40% WR & PF > 1.2
            if not (rec_wr >= 40.0 and rec_pf > 1.2):
                downscaled = True
                reasons.append(f"WinRate {rec_wr:.0f}% / PF {rec_pf:.2f}")

    effective_4h = min(base_4h_risk, 50.0) if downscaled else base_4h_risk
    latest_reflection = ""
    for o in all_orders:
        note = str(o.get("note") or "")
        if "Phản tư:" in note or o.get("status") in {"Cắt lỗ", "Chốt lời"}:
            latest_reflection = f"#{o['id']} {o['symbol']}: {note}"[:140]
            break

    return PortfolioGovernance(
        open_heat_usd=round(open_heat, 2),
        max_heat_usd=300.0,
        base_4h_risk_usd=base_4h_risk,
        effective_4h_risk_usd=round(effective_4h, 2),
        effective_short_risk_usd=round(base_short_risk, 2),
        downscaled_to_50=downscaled,
        downscale_reason=" | ".join(reasons) if reasons else "Chuẩn $100/lệnh",
        consecutive_losses_today=consec_losses_today,
        circuit_breaker_active=(consec_losses_today >= 2),
        active_correlated_directions=corr_dirs,
        latest_reflection=latest_reflection,
    )


def _detect_higher_low_absorption(candles: list[dict[str, float | bool]]) -> bool:
    """Detect >=3 support tests within ~1.8% band and ascending segment lows (Higher Lows)."""
    closed = [c for c in candles if c.get("is_closed", True)]
    if len(closed) < 12:
        closed = candles
    if len(closed) < 9:
        return False
    window = closed[-24:]
    min_low = min(float(c["low"]) for c in window)
    if min_low <= 0:
        return False
    touches = sum(1 for c in window if float(c["low"]) <= min_low * 1.012)
    step = len(window) // 3
    l1 = min(float(c["low"]) for c in window[:step])
    l2 = min(float(c["low"]) for c in window[step : 2 * step])
    l3 = min(float(c["low"]) for c in window[2 * step :])
    return touches >= 3 and (l3 > l1 * 1.001) and (l3 >= l2 * 0.999)


def _detect_lower_high_rejection(candles: list[dict[str, float | bool]]) -> bool:
    """Detect >=3 resistance tests without breakout and descending segment highs (Lower Highs)."""
    closed = [c for c in candles if c.get("is_closed", True)]
    if len(closed) < 12:
        closed = candles
    if len(closed) < 9:
        return False
    window = closed[-24:]
    max_high = max(float(c["high"]) for c in window)
    if max_high <= 0:
        return False
    touches = sum(1 for c in window if float(c["high"]) >= max_high * 0.988)
    step = len(window) // 3
    h1 = max(float(c["high"]) for c in window[:step])
    h2 = max(float(c["high"]) for c in window[step : 2 * step])
    h3 = max(float(c["high"]) for c in window[2 * step :])
    return touches >= 3 and (h3 < h1 * 0.999) and (h3 <= h2 * 1.001)


def evaluate_asset_filters(
    symbol: str,
    tf_map: dict[str, Any] | None,
    deriv: CryptoDerivativesSnapshot | None,
    summary: AssetSummary | None,
    short_summary: ShortTimeframeSummary | None,
) -> AssetFilterReport:
    """Evaluate Higher-Low Absorption, Lower-High Rejection, and Anti-Short-Squeeze guards."""
    report = AssetFilterReport(symbol=symbol)
    tf_map = tf_map or {}
    s15 = tf_map.get("15M")
    s1h = tf_map.get("1H")
    s4h = tf_map.get("4H")
    s1d = tf_map.get("1D")

    price = (summary.current_price if summary else None) or _get_tf_field(s1h, "close") or _get_tf_field(s4h, "close") or 0.0
    candles_1h = _get_tf_candles(s1h, limit=28)
    candles_4h = _get_tf_candles(s4h, limit=18)

    vol_4h = _get_tf_field(s4h, "vol_ratio")
    short_score = short_summary.short_weighted_score if short_summary else 0.0

    # 1. Higher-Low Absorption Filter
    hl_pattern = _detect_higher_low_absorption(candles_1h) or _detect_higher_low_absorption(candles_4h)
    if hl_pattern and (vol_4h is None or vol_4h < 0.7) and short_score >= 4.0:
        report.absorption_long = True
        report.reasons.append("Hấp thụ đáy (Higher Low >=3 lần, VolR 4H <0.7x, Khung ngắn >=+4)")

    # 2. Lower-High Resistance Rejection Filter
    lh_pattern = _detect_lower_high_rejection(candles_1h) or _detect_lower_high_rejection(candles_4h)
    rsi_4h = _get_tf_field(s4h, "rsi14")
    rsi_4h_prev = _get_tf_field(s4h, "rsi14_prev")
    bear_div = (rsi_4h is not None and rsi_4h_prev is not None and rsi_4h < rsi_4h_prev)
    p15 = str(_get_tf_field(s15, "candle_pattern", ""))
    p1h = str(_get_tf_field(s1h, "candle_pattern", ""))
    has_bear_rej_candle = p15 in _REVERSAL_BEAR_PATTERNS or p1h in _REVERSAL_BEAR_PATTERNS
    if lh_pattern and ((vol_4h is not None and vol_4h < 0.7) or bear_div or has_bear_rej_candle):
        report.rejection_short = True
        report.reasons.append("Từ chối kháng cự (Lower High >=3 lần, lực mua suy yếu)")

    # 3. RSI 1D < 25 & Rejection check at hard resistance
    rsi_1d = _get_tf_field(s1d, "last_closed_rsi14") or _get_tf_field(s1d, "rsi14") or (summary.rsi_1d if summary else None)
    if rsi_1d is not None and rsi_1d < 25.0:
        report.rsi_1d_oversold = True
        report.reasons.append(f"RSI 1D quá bán cực độ ({rsi_1d:.1f} < 25)")

    hard_res_levels = [
        _get_tf_field(s4h, "ema50"),
        _get_tf_field(s1h, "ema200"),
        _get_tf_field(s1d, "r1"),
    ]
    near_hard_res = any(
        lvl is not None and price > 0 and abs(price - float(lvl)) / price <= 0.012
        for lvl in hard_res_levels
    )
    if near_hard_res and has_bear_rej_candle:
        report.at_hard_res_rejection = True

    # 4. Anti-Short-Squeeze Guard (HH/HL + 15M VolR >= 1.4x, Funding < 0 / Taker Buy > 1.1)
    st15 = str(_get_tf_field(s15, "structure", ""))
    vr15 = _get_tf_field(s15, "vol_ratio")
    m15_impulse = ("HH/HL" in st15 or "Breakout" in st15) and (vr15 is not None and vr15 >= 1.4)
    perp_squeeze = bool(
        deriv is not None
        and (
            (deriv.funding_rate_pct is not None and deriv.funding_rate_pct < 0)
            or (deriv.basis_pct is not None and deriv.basis_pct < 0)
            or (deriv.taker_buy_sell_ratio is not None and deriv.taker_buy_sell_ratio > 1.1)
        )
    )
    if m15_impulse or (perp_squeeze and short_score >= 1.5):
        report.short_squeeze_guard = True
        report.reasons.append("Cảnh báo Short Squeeze (15M xung lực tăng / Funding-Basis âm / Taker Buy >1.1)")

    # 5. Soft SL triggers & Direction Locks
    m4h_macd = str(_get_tf_field(s4h, "macd_state", ""))
    p4h = str(_get_tf_field(s4h, "candle_pattern", ""))
    bull_4h_reversal = (p4h in _REVERSAL_BULL_PATTERNS) or ("Bullish Cross" in m4h_macd)
    bear_4h_reversal = (p4h in _REVERSAL_BEAR_PATTERNS) or ("Bearish Cross" in m4h_macd)

    report.block_short = bool(
        report.absorption_long
        or short_score >= 4.0
        or m15_impulse
        or (report.rsi_1d_oversold and not report.at_hard_res_rejection)
        or (perp_squeeze and short_score >= 1.5)
    )
    report.block_long_chase = bool(report.rejection_short)
    report.soft_sl_short = bool(
        report.absorption_long
        or m15_impulse
        or (bull_4h_reversal and short_score >= 1.5)
        or (perp_squeeze and short_score >= 4.0)
    )
    report.soft_sl_long = bool(
        report.rejection_short
        or (bear_4h_reversal and short_score <= -4.0)
    )
    return report


def compute_4h_bot_levels(
    entry_price: float,
    is_long: bool,
    atr_4h_pct: float | None,
    risk_usd: float,
    dec: int = 2,
) -> tuple[float, float, float, float, float]:
    """Compute 4H SL (>= 1.5x ATR 4H + 0.85% Liquidity Buffer), capital, TP1, TP2."""
    raw_atr = atr_4h_pct if (atr_4h_pct and atr_4h_pct > 0) else 2.0
    sl_pct = round(max(1.8, min(14.0, 1.5 * raw_atr + 0.85)), 2)
    sl_ratio = sl_pct / 100.0
    sl = round(entry_price * (1.0 - sl_ratio) if is_long else entry_price * (1.0 + sl_ratio), dec)
    tp1 = round(entry_price * (1.0 + 1.5 * sl_ratio) if is_long else entry_price * (1.0 - 1.5 * sl_ratio), dec)
    tp2 = round(entry_price * (1.0 + 2.5 * sl_ratio) if is_long else entry_price * (1.0 - 2.5 * sl_ratio), dec)
    capital = round(risk_usd / sl_ratio, 2)
    return sl_pct, sl, tp1, tp2, capital


def compute_short_tf_levels(
    entry_price: float,
    is_long: bool,
    atr_1h_pct: float | None,
    swing_15m: float | None,
    short_risk_usd: float,
    dec: int = 2,
) -> tuple[float, float, float, float, float]:
    """Mandatory 15M-30M-1H SL >= Max(1.5x ATR 1H, Swing 15M + 0.35% spread buffer)."""
    raw_atr_1h = atr_1h_pct if (atr_1h_pct and atr_1h_pct > 0) else 1.2
    sl_pct = max(1.5, 1.5 * raw_atr_1h)
    if swing_15m and entry_price > 0:
        if is_long and swing_15m < entry_price:
            swing_dist = ((entry_price - swing_15m) / entry_price) * 100.0 + 0.35
            sl_pct = max(sl_pct, swing_dist)
        elif (not is_long) and swing_15m > entry_price:
            swing_dist = ((swing_15m - entry_price) / entry_price) * 100.0 + 0.35
            sl_pct = max(sl_pct, swing_dist)
    sl_pct = round(min(8.0, sl_pct), 2)
    sl_ratio = sl_pct / 100.0
    sl = round(entry_price * (1.0 - sl_ratio) if is_long else entry_price * (1.0 + sl_ratio), dec)
    tp1 = round(entry_price * (1.0 + 1.5 * sl_ratio) if is_long else entry_price * (1.0 - 1.5 * sl_ratio), dec)
    tp2 = round(entry_price * (1.0 + 2.5 * sl_ratio) if is_long else entry_price * (1.0 - 2.5 * sl_ratio), dec)
    capital = round(short_risk_usd / sl_ratio, 2)
    return sl_pct, sl, tp1, tp2, capital


def pick_4h_entry_plan(
    summary: AssetSummary,
    tf_map: dict[str, Any] | None,
    live_price: float,
    is_long: bool,
    flt: AssetFilterReport,
) -> tuple[str, float, float | None, str]:
    """Decide between 30% Scout / 70% Limit EMA7 4H vs 100% Limit EMA7 4H (anti-chase)."""
    tf_map = tf_map or {}
    s4h = tf_map.get("4H")
    s1d = tf_map.get("1D")
    ema7_4h = _get_tf_field(s4h, "ema7") or summary.ema20_4h or live_price
    rsi_4h = summary.rsi_4h or _get_tf_field(s4h, "rsi14") or 50.0
    dec = 0 if summary.currency == "VND" else 2

    limit_target = float(ema7_4h)
    # If RSI 1D < 25 Short -> anchor Limit at stronger resistance (EMA50 4H / R1 1D)
    if (not is_long) and flt.rsi_1d_oversold:
        cand = [v for v in (_get_tf_field(s4h, "ema50"), _get_tf_field(s1d, "r1")) if v and float(v) >= live_price]
        if cand:
            limit_target = min(float(v) for v in cand)

    # Ensure Limit target sits on the favorable pullback side of live_price
    if is_long and limit_target >= live_price * 0.997:
        limit_target = round(live_price * 0.992, dec)
    elif (not is_long) and limit_target <= live_price * 1.003:
        limit_target = round(live_price * 1.008, dec)
    else:
        limit_target = round(limit_target, dec)

    stretch_pct = abs(live_price - float(ema7_4h)) / live_price * 100.0 if live_price > 0 else 0.0
    force_full_limit = (
        (is_long and (rsi_4h > 75.0 or stretch_pct >= 1.8))
        or ((not is_long) and (rsi_4h < 25.0 or flt.rsi_1d_oversold or stretch_pct >= 1.8))
    )
    if force_full_limit:
        return "LIMIT_100", limit_target, None, f"100% Limit hồi tại EMA7 4H/Cản ({limit_target:.{dec}f})"
    return (
        "SPLIT_30_70",
        round(live_price, dec),
        limit_target,
        f"30% Scout ({live_price:.{dec}f}) + 70% Limit EMA7 4H ({limit_target:.{dec}f})",
    )


def evaluate_btc_spot_dca(
    btc_price: float | None,
    btc_tf_map: dict[str, Any] | None,
) -> dict[str, Any]:
    """Check Spot DCA accumulation zones ($35k-$40.5k / $30.5k) and weekly reversal trigger."""
    if not btc_price or btc_price <= 0:
        return {"active": False, "zone_label": "Chưa có giá BTC", "btc_price": None, "weekly_reversal": False}
    tf_map = btc_tf_map or {}
    s1h = tf_map.get("1H")
    s4h = tf_map.get("4H")
    s1d = tf_map.get("1D")
    s1w = tf_map.get("1W")

    p1h = str(_get_tf_field(s1h, "candle_pattern", ""))
    p4h = str(_get_tf_field(s4h, "candle_pattern", ""))
    rsi_1d = _get_tf_field(s1d, "rsi14")
    weekly_close = _get_tf_field(s1w, "last_closed_close")
    weekly_rev = bool(weekly_close is not None and float(weekly_close) >= 49500.0)

    hit_zones = [(lvl, lbl, pct) for lvl, lbl, pct in BTC_DCA_ZONES if btc_price <= lvl]
    reversal_ok = (p1h in _REVERSAL_BULL_PATTERNS) or (p4h in _REVERSAL_BULL_PATTERNS) or (rsi_1d is not None and rsi_1d <= 15.0)
    if hit_zones:
        deepest = hit_zones[0]
        return {
            "active": True,
            "confirmed_reversal": reversal_ok,
            "btc_price": round(btc_price, 2),
            "zone_price": deepest[0],
            "zone_label": deepest[1],
            "alloc_pct": deepest[2],
            "weekly_reversal": weekly_rev,
            "message": (
                f"MUA SPOT DCA BTC ({deepest[2]}% vốn) tại vùng {deepest[1]}"
                + (" — Có nến rút chân/quá bán xác nhận!" if reversal_ok else " — Chờ nến đảo chiều 1H/4H để giải ngân.")
            ),
        }
    return {
        "active": False,
        "confirmed_reversal": False,
        "btc_price": round(btc_price, 2),
        "zone_price": None,
        "zone_label": "Ngoài vùng DCA ($35k-$40.5k)",
        "alloc_pct": 0,
        "weekly_reversal": weekly_rev,
        "message": (
            "Đóng nến Tuần trên $49,500: Xác nhận giữ 100% Spot!"
            if weekly_rev
            else f"BTC ${btc_price:,.0f} — Chờ vùng Spot DCA từ $40,500 trở xuống"
        ),
    }


def evaluate_pending_trailing(
    all_orders: list[dict[str, Any]],
    live_prices: dict[str, float],
    tf_maps: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Compute Dynamic Pending Trailing updates when EMA7 4H or S1/R1 1H shifts >= 1.5%."""
    proposals: list[dict[str, Any]] = []
    for o in all_orders:
        if o.get("status") != "Chờ khớp":
            continue
        sym = str(o["symbol"]).upper()
        live = float(live_prices.get(sym) or 0.0)
        if live <= 0:
            continue
        tf = str(o.get("timeframe") or "4H").upper()
        is_short = "short" in str(o.get("direction") or "").lower()
        old_entry = float(o["entry"])
        old_sl = float(o["sl"])
        old_cap = float(o["capital_usd"]) if o.get("capital_usd") else None
        if old_entry <= 0 or old_sl <= 0:
            continue

        tf_map = tf_maps.get(sym) or {}
        anchor: float | None = None
        anchor_name = ""
        if tf in {"15M", "30M", "1H"}:
            s1h = tf_map.get("1H")
            s15 = tf_map.get("15M")
            anchor = _get_tf_field(s1h, "r1" if is_short else "s1") or _get_tf_field(s15, "ema20")
            anchor_name = "R1 1H/EMA20 15M" if is_short else "S1 1H/EMA20 15M"
        else:
            s4h = tf_map.get("4H")
            anchor = _get_tf_field(s4h, "ema7")
            anchor_name = "EMA7 4H"

        if anchor is None or float(anchor) <= 0:
            continue
        new_entry = float(anchor)
        shift_pct = abs(new_entry - old_entry) / old_entry * 100.0
        if shift_pct < 1.5:
            continue

        # Must remain on valid Limit side of live price so it doesn't force an accidental market fill
        if is_short and new_entry <= live * 1.003:
            continue
        if (not is_short) and new_entry >= live * 0.997:
            continue

        # Only trail closer toward live price (don't drift further away)
        if abs(new_entry - live) >= abs(old_entry - live):
            continue

        sl_pct = abs(old_entry - old_sl) / old_entry
        dec = 0 if sym == "FPT" else 2
        new_entry = round(new_entry, dec)
        new_sl = round(new_entry * (1.0 + sl_pct) if is_short else new_entry * (1.0 - sl_pct), dec)
        new_tp1 = round(new_entry * (1.0 - 1.5 * sl_pct) if is_short else new_entry * (1.0 + 1.5 * sl_pct), dec)
        new_tp2 = round(new_entry * (1.0 - 2.5 * sl_pct) if is_short else new_entry * (1.0 + 2.5 * sl_pct), dec)
        proposals.append(
            {
                "order_id": int(o["id"]),
                "symbol": sym,
                "new_entry": new_entry,
                "new_sl": new_sl,
                "new_tp1": new_tp1,
                "new_tp2": new_tp2,
                "new_capital_usd": old_cap,
                "detail": (
                    f"Dời Limit theo {anchor_name} ({shift_pct:.1f}%): "
                    f"Entry {old_entry:.{dec}f} -> {new_entry:.{dec}f} | SL {new_sl:.{dec}f}"
                ),
            }
        )
    return proposals


def evaluate_open_soft_sl(
    active_orders: list[ActiveOrderStatus],
    filter_map: dict[str, AssetFilterReport],
) -> list[dict[str, Any]]:
    """Return Soft SL early-protection advisories for open trades facing counter-impulse."""
    warnings: list[dict[str, Any]] = []
    for o in active_orders:
        if o.status != "Đang mở":
            continue
        flt = filter_map.get(o.symbol)
        if not flt:
            continue
        is_short = "short" in o.direction.lower()
        if is_short and flt.soft_sl_short:
            warnings.append(
                {
                    "order_id": o.row_num,
                    "symbol": o.symbol,
                    "direction": "SHORT",
                    "level": "SOFT_SL_SHORT",
                    "reason": " | ".join(flt.reasons) or "Xung lực hồi ngược/Hấp thụ đáy đe dọa lệnh Short",
                    "action": "Đề xuất kích hoạt Soft SL sớm hoặc dời SL hòa vốn/hủy Short đuổi.",
                }
            )
        elif (not is_short) and flt.soft_sl_long:
            warnings.append(
                {
                    "order_id": o.row_num,
                    "symbol": o.symbol,
                    "direction": "LONG",
                    "level": "SOFT_SL_LONG",
                    "reason": " | ".join(flt.reasons) or "Từ chối kháng cự Lower High đe dọa lệnh Long",
                    "action": "Đề xuất kích hoạt Soft SL sớm hoặc chốt từng phần để bảo vệ vốn.",
                }
            )
    return warnings


def build_bot_insight(
    summaries: list[AssetSummary],
    short_summaries: list[ShortTimeframeSummary],
    derivatives: list[CryptoDerivativesSnapshot],
    tf_maps: dict[str, dict[str, Any]],
    live_prices: dict[str, float],
    perf: TradingPerformanceSummary,
    all_orders: list[dict[str, Any]],
    active_orders: list[ActiveOrderStatus],
    base_4h_risk: float = 100.0,
    base_short_risk: float = 50.0,
    tz_name: str = "Asia/Bangkok",
    cb_reset_at: str = "",
) -> dict[str, Any]:
    """Compute full live strategy snapshot (Primary Call, Governance, Guards, DCA)."""
    gov = assess_portfolio_context(
        perf=perf,
        all_orders=all_orders,
        active_orders=active_orders,
        base_4h_risk=base_4h_risk,
        base_short_risk=base_short_risk,
        tz_name=tz_name,
        cb_reset_at=cb_reset_at,
    )
    deriv_map = {d.symbol: d for d in derivatives}
    short_map = {s.symbol: s for s in short_summaries}
    filter_map: dict[str, AssetFilterReport] = {
        s.symbol: evaluate_asset_filters(
            symbol=s.symbol,
            tf_map=tf_maps.get(s.symbol),
            deriv=deriv_map.get(s.symbol),
            summary=s,
            short_summary=short_map.get(s.symbol),
        )
        for s in summaries
    }

    # Pick Single Primary Conviction Call among USD assets
    primary_call: dict[str, Any] | None = None
    best_score = -1.0
    for s in summaries:
        if s.currency != "USD":
            continue
        flt = filter_map[s.symbol]
        is_long = s.weighted_score >= 0
        if (not is_long) and flt.block_short:
            continue
        if is_long and flt.block_long_chase:
            continue
        # Rank strength: Leader for Long, Laggard (most negative) for Short
        strength = abs(s.weighted_score)
        if strength > best_score:
            best_score = strength
            price = float(live_prices.get(s.symbol) or s.current_price or 0.0)
            if price <= 0:
                continue
            dec = 0 if s.currency == "VND" else 2
            mode, entry1, entry2, entry_text = pick_4h_entry_plan(s, tf_maps.get(s.symbol), price, is_long, flt)
            sl_pct, sl_price, tp1, tp2, cap = compute_4h_bot_levels(
                entry_price=entry1,
                is_long=is_long,
                atr_4h_pct=s.atr_4h_pct,
                risk_usd=gov.effective_4h_risk_usd,
                dec=dec,
            )
            flip_dir = "SHORT" if is_long else "LONG"
            primary_call = {
                "symbol": s.symbol,
                "direction": "LONG" if is_long else "SHORT",
                "rating": s.rating_5_tier,
                "weighted_score": s.weighted_score,
                "entry_mode": mode,
                "entry_text": entry_text,
                "entry_primary": entry1,
                "entry_limit": entry2,
                "sl_pct": sl_pct,
                "sl": sl_price,
                "tp1": tp1,
                "tp2": tp2,
                "risk_usd": gov.effective_4h_risk_usd,
                "capital_usd": cap,
                "flip_trigger": f"Đóng nến 4H vượt/phá SL ({sl_price:.{dec}f}) -> hủy kèo & xét đảo {flip_dir}",
            }

    btc_price = live_prices.get("BTC") or next((s.current_price for s in summaries if s.symbol == "BTC"), None)
    btc_dca = evaluate_btc_spot_dca(btc_price, tf_maps.get("BTC"))
    soft_sl_warnings = evaluate_open_soft_sl(active_orders, filter_map)

    active_guards = [
        {"symbol": sym, "reasons": flt.reasons, "absorption": flt.absorption_long, "rejection": flt.rejection_short, "squeeze": flt.short_squeeze_guard}
        for sym, flt in filter_map.items()
        if flt.reasons
    ]

    return {
        "governance": {
            **asdict(gov),
            "active_correlated_directions": sorted(gov.active_correlated_directions),
        },
        "primary_call": primary_call,
        "btc_dca": btc_dca,
        "soft_sl_warnings": soft_sl_warnings,
        "active_guards": active_guards[:8],
    }
