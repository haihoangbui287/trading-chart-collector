"""Pure pandas/numpy technical indicator and candlestick structure engine."""

from __future__ import annotations

import numpy as np
import pandas as pd

from src.config import AssetConfig
from src.models import OHLCVSeries, TimeframeSnapshot


def _wilder_rma(values: pd.Series, period: int) -> pd.Series:
    """Compute Wilder's Moving Average (RMA) seeded by initial SMA (matches TradingView)."""
    arr = values.to_numpy(dtype=float)
    out = np.full(len(arr), np.nan, dtype=float)

    valid_idx = np.flatnonzero(~np.isnan(arr))
    if len(valid_idx) < period:
        return pd.Series(out, index=values.index)

    first_valid = int(valid_idx[0])
    seed_end = first_valid + period
    if seed_end > len(arr):
        return pd.Series(out, index=values.index)

    seed_slice = arr[first_valid:seed_end]
    if np.isnan(seed_slice).any():
        return pd.Series(out, index=values.index)

    out[seed_end - 1] = float(np.mean(seed_slice))
    alpha = 1.0 / period
    for i in range(seed_end, len(arr)):
        if np.isnan(arr[i]):
            out[i] = out[i - 1]
        else:
            out[i] = out[i - 1] * (1.0 - alpha) + arr[i] * alpha
    return pd.Series(out, index=values.index)


def compute_rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """Compute Wilder RSI(14)."""
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = _wilder_rma(gain, period)
    avg_loss = _wilder_rma(loss, period)

    rsi = pd.Series(np.nan, index=close.index, dtype=float)
    both_zero = (avg_gain == 0) & (avg_loss == 0)
    only_gain = (avg_loss == 0) & (avg_gain > 0)
    normal = avg_loss > 0

    rsi[both_zero] = 50.0
    rsi[only_gain] = 100.0
    rs = avg_gain[normal] / avg_loss[normal]
    rsi[normal] = 100.0 - (100.0 / (1.0 + rs))
    return rsi


def compute_stoch_rsi(
    rsi: pd.Series,
    rsi_period: int = 14,
    k_period: int = 3,
    d_period: int = 3,
) -> tuple[pd.Series, pd.Series]:
    """Compute Stochastic RSI K and D (0..100)."""
    min_rsi = rsi.rolling(rsi_period, min_periods=rsi_period).min()
    max_rsi = rsi.rolling(rsi_period, min_periods=rsi_period).max()
    denom = (max_rsi - min_rsi).replace(0.0, np.nan)
    stoch = ((rsi - min_rsi) / denom) * 100.0
    k = stoch.rolling(k_period, min_periods=k_period).mean()
    d = k.rolling(d_period, min_periods=d_period).mean()
    return k, d


def compute_atr_and_adx(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    period: int = 14,
) -> tuple[pd.Series, pd.Series, pd.Series, pd.Series]:
    """Compute Wilder ATR(14), ADX(14), +DI(14), and -DI(14)."""
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)

    up_move = high.diff()
    down_move = -low.diff()
    plus_dm = pd.Series(
        np.where((up_move > down_move) & (up_move > 0), up_move, 0.0),
        index=high.index,
        dtype=float,
    )
    minus_dm = pd.Series(
        np.where((down_move > up_move) & (down_move > 0), down_move, 0.0),
        index=low.index,
        dtype=float,
    )

    atr = _wilder_rma(tr, period)
    plus_rma = _wilder_rma(plus_dm, period)
    minus_rma = _wilder_rma(minus_dm, period)

    safe_atr = atr.replace(0.0, np.nan)
    plus_di = 100.0 * (plus_rma / safe_atr)
    minus_di = 100.0 * (minus_rma / safe_atr)
    di_sum = (plus_di + minus_di).replace(0.0, np.nan)
    dx = 100.0 * (plus_di - minus_di).abs() / di_sum
    adx = _wilder_rma(dx, period)
    return atr, adx, plus_di, minus_di


def compute_trama(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    length: int = 99,
) -> tuple[pd.Series, pd.Series]:
    """Compute LuxAlgo Trend Regularity Adaptive Moving Average (TRAMA) and tc factor."""
    n = len(close)
    if n == 0:
        empty = pd.Series(dtype=float, index=close.index)
        return empty, empty

    eff_len = max(2, min(length, n))
    min_reg = max(2, min(eff_len, 20))

    hh = (high.rolling(eff_len, min_periods=2).max().diff() > 0).astype(float)
    ll = (low.rolling(eff_len, min_periods=2).min().diff() < 0).astype(float)
    event = ((hh > 0) | (ll > 0)).astype(float)

    reg = event.rolling(eff_len, min_periods=min_reg).mean()
    tc = (reg**2).fillna(0.0)

    src_arr = close.to_numpy(dtype=float)
    tc_arr = tc.to_numpy(dtype=float)
    ama = np.full(n, np.nan, dtype=float)
    for i in range(n):
        if np.isnan(src_arr[i]):
            ama[i] = ama[i - 1] if i > 0 else np.nan
        elif i == 0 or np.isnan(ama[i - 1]):
            ama[i] = src_arr[i]
        else:
            ama[i] = ama[i - 1] + tc_arr[i] * (src_arr[i] - ama[i - 1])

    return pd.Series(ama, index=close.index, dtype=float), tc


def compute_volume_oscillator(
    volume: pd.Series,
    short_len: int = 5,
    long_len: int = 10,
) -> pd.Series:
    """Compute LuxAlgo Volume Oscillator (%) = 100 * (EMA_short - EMA_long) / EMA_long."""
    if volume.empty or float(volume.fillna(0.0).max()) <= 0.0:
        return pd.Series(np.nan, index=volume.index, dtype=float)
    ema_short = volume.ewm(span=short_len, adjust=False, min_periods=short_len).mean()
    ema_long = volume.ewm(span=long_len, adjust=False, min_periods=long_len).mean()
    denom = ema_long.replace(0.0, np.nan)
    return 100.0 * (ema_short - ema_long) / denom


def _classify_trama_state(
    close: float,
    trama_series: pd.Series,
    tc_series: pd.Series,
) -> str:
    """Classify price position and TRAMA slope/flatness."""
    trama_val = _safe_float(trama_series.iloc[-1]) if not trama_series.empty else None
    if trama_val is None or trama_val <= 0:
        return "N/A"
    valid = trama_series.dropna()
    slope_pct = 0.0
    if len(valid) >= 4 and float(valid.iloc[-4]) > 0:
        slope_pct = ((float(valid.iloc[-1]) - float(valid.iloc[-4])) / float(valid.iloc[-4])) * 100.0
    tc_val = _safe_float(tc_series.iloc[-1]) or 0.0
    if tc_val < 0.01 and abs(slope_pct) < 0.08:
        return "TRAMA Đi ngang (Sideway)"
    if close > trama_val:
        return "Trên TRAMA (Tăng)" if slope_pct >= 0 else "Trên TRAMA (Hồi)"
    return "Dưới TRAMA (Giảm)" if slope_pct <= 0 else "Dưới TRAMA (Chỉnh)"


def compute_sr_with_breaks(
    df: pd.DataFrame,
    left_bars: int = 15,
    right_bars: int = 15,
    vol_thresh: float = 20.0,
) -> tuple[float | None, float | None, float | None, str]:
    """Compute LuxAlgo Support & Resistance Levels with Volume-filtered Breaks."""
    n = len(df)
    if n < 10:
        return None, None, None, "Thiếu dữ liệu S/R"

    eff_left = left_bars
    eff_right = right_bars
    if n < left_bars + right_bars + 10:
        eff_left = max(3, (n - 5) // 4)
        eff_right = eff_left

    highs = df["high"].to_numpy(dtype=float)
    lows = df["low"].to_numpy(dtype=float)
    closes = df["close"].to_numpy(dtype=float)
    vol_osc_series = df["vol_osc_pct"] if "vol_osc_pct" in df.columns else compute_volume_oscillator(df["volume"])
    vol_osc = _safe_float(vol_osc_series.iloc[-1]) if not vol_osc_series.empty else None

    res_arr = np.full(n, np.nan, dtype=float)
    sup_arr = np.full(n, np.nan, dtype=float)
    cur_res = np.nan
    cur_sup = np.nan

    for confirm_idx in range(eff_left + eff_right, n):
        p = confirm_idx - eff_right
        left_h = highs[p - eff_left : p]
        right_h = highs[p + 1 : confirm_idx + 1]
        left_l = lows[p - eff_left : p]
        right_l = lows[p + 1 : confirm_idx + 1]
        if (
            not np.isnan(highs[p])
            and highs[p] > float(np.nanmax(left_h))
            and highs[p] >= float(np.nanmax(right_h))
        ):
            cur_res = highs[p]
        if (
            not np.isnan(lows[p])
            and lows[p] < float(np.nanmin(left_l))
            and lows[p] <= float(np.nanmin(right_l))
        ):
            cur_sup = lows[p]
        res_arr[confirm_idx] = cur_res
        sup_arr[confirm_idx] = cur_sup

    latest_res = _safe_float(res_arr[-1])
    latest_sup = _safe_float(sup_arr[-1])
    curr_close = float(closes[-1])
    curr_high = float(highs[-1])
    curr_low = float(lows[-1])
    prev_close = float(closes[-2]) if n >= 2 else curr_close
    prev_res = _safe_float(res_arr[-2]) if n >= 2 else latest_res
    prev_sup = _safe_float(sup_arr[-2]) if n >= 2 else latest_sup

    vol_ok = vol_osc is not None and vol_osc > vol_thresh
    signal = "Trong biên S/R"

    if latest_res is not None:
        just_broke_up = curr_close > latest_res and (prev_res is None or prev_close <= prev_res)
        wick_fakeout_up = curr_high > latest_res and curr_close <= latest_res
        if just_broke_up:
            signal = "Break Resistance (Vol Xác nhận)" if vol_ok else "Break Resistance (Vol yếu)"
        elif wick_fakeout_up:
            signal = "Fakeout Kháng cự (Rút râu)"
        elif curr_close > latest_res:
            signal = "Trên Kháng cự S/R"

    if signal == "Trong biên S/R" and latest_sup is not None:
        just_broke_dn = curr_close < latest_sup and (prev_sup is None or prev_close >= prev_sup)
        wick_fakeout_dn = curr_low < latest_sup and curr_close >= latest_sup
        if just_broke_dn:
            signal = "Break Support (Vol Xác nhận)" if vol_ok else "Break Support (Vol yếu)"
        elif wick_fakeout_dn:
            signal = "Fakeout Hỗ trợ (Rút chân)"
        elif curr_close < latest_sup:
            signal = "Dưới Hỗ trợ S/R"

    return latest_res, latest_sup, vol_osc, signal


def detect_candle_pattern(curr: pd.Series, prev: pd.Series | None) -> str:
    """Identify concise single/two-bar candlestick pattern."""
    o = float(curr["open"])
    h = float(curr["high"])
    l = float(curr["low"])
    c = float(curr["close"])
    rng = h - l
    if rng <= 0:
        return "Flat"

    body = abs(c - o)
    upper_wick = h - max(o, c)
    lower_wick = min(o, c) - l
    body_ratio = body / rng

    if prev is not None:
        po = float(prev["open"])
        ph = float(prev["high"])
        pl = float(prev["low"])
        pc = float(prev["close"])
        if pc < po and c > o and c >= po and o <= pc and body > abs(pc - po):
            return "Bullish Engulfing"
        if pc > po and c < o and o >= pc and c <= po and body > abs(pc - po):
            return "Bearish Engulfing"
        if h <= ph and l >= pl:
            return "Inside Bar"

    if lower_wick >= max(body * 2.0, rng * 0.55) and upper_wick <= rng * 0.25:
        return "Pinbar Bull (Rút chân)"
    if upper_wick >= max(body * 2.0, rng * 0.55) and lower_wick <= rng * 0.25:
        return "Shooting Star (Rút đầu)"
    if body_ratio <= 0.12:
        return "Doji"
    if body_ratio >= 0.80 and upper_wick <= rng * 0.12 and lower_wick <= rng * 0.12:
        return "Marubozu Bull" if c > o else "Marubozu Bear"
    if body_ratio >= 0.72:
        return "Strong Bull" if c > o else "Strong Bear"
    return "Bull Candle" if c > o else "Bear Candle"


def _classify_ma_alignment(
    close: float,
    ema20: float | None,
    ema50: float | None,
    ema200: float | None,
) -> str:
    if ema20 is None or ema50 is None:
        return "Thiếu dữ liệu MA"
    if ema200 is not None:
        if close > ema20 > ema50 > ema200:
            return "Bullish Stack (Giá > EMA20 > 50 > 200)"
        if close < ema20 < ema50 < ema200:
            return "Bearish Stack (Giá < EMA20 < 50 < 200)"
    if close > ema20 and ema20 > ema50:
        return "Tăng ngắn hạn (Giá > EMA20 > EMA50)"
    if close < ema20 and ema20 < ema50:
        return "Giảm ngắn hạn (Giá < EMA20 < EMA50)"
    if close > ema20:
        return "Hồi trên EMA20"
    if close < ema20:
        return "Dưới EMA20"
    return "Đi ngang (Sideway)"


def _classify_rsi(rsi: float | None) -> str:
    if rsi is None:
        return "N/A"
    if rsi >= 70.0:
        return "Quá mua (>=70)"
    if rsi >= 55.0:
        return "Tích cực (55-70)"
    if rsi > 45.0:
        return "Trung tính (45-55)"
    if rsi > 30.0:
        return "Suy yếu (30-45)"
    return "Quá bán (<=30)"


def _classify_macd(
    macd: float | None,
    signal: float | None,
    hist: float | None,
    prev_hist: float | None,
) -> str:
    if macd is None or signal is None or hist is None:
        return "N/A"
    if prev_hist is not None:
        if prev_hist <= 0 and hist > 0:
            return "Bullish Cross (Cắt lên)"
        if prev_hist >= 0 and hist < 0:
            return "Bearish Cross (Cắt xuống)"
        if hist > 0:
            return "Dương mở rộng" if hist > prev_hist else "Dương thu hẹp"
        return "Âm mở rộng" if hist < prev_hist else "Âm thu hẹp"
    return "Trên Signal" if macd > signal else "Dưới Signal"


def _classify_structure(df: pd.DataFrame) -> str:
    if len(df) < 12:
        return "Ít nến"
    close = float(df["close"].iloc[-1])
    prev_high_20 = float(df["high"].iloc[-21:-1].max()) if len(df) >= 21 else float(df["high"].iloc[:-1].max())
    prev_low_20 = float(df["low"].iloc[-21:-1].min()) if len(df) >= 21 else float(df["low"].iloc[:-1].min())
    if close > prev_high_20:
        return "Breakout Đỉnh 20 nến"
    if close < prev_low_20:
        return "Breakdown Đáy 20 nến"

    # Split last 12 bars into two halves to detect HH/HL vs LH/LL progression.
    first_half = df.iloc[-12:-6]
    second_half = df.iloc[-6:]
    h1, l1 = float(first_half["high"].max()), float(first_half["low"].min())
    h2, l2 = float(second_half["high"].max()), float(second_half["low"].min())
    if h2 > h1 and l2 > l1:
        return "HH/HL (Cấu trúc Tăng)"
    if h2 < h1 and l2 < l1:
        return "LH/LL (Cấu trúc Giảm)"
    return "Sideway / Tích lũy"


def _safe_float(val: object) -> float | None:
    if val is None or pd.isna(val):
        return None
    f = float(val)
    return None if np.isnan(f) or np.isinf(f) else f


def enrich_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    """Add all indicator columns onto a copy of an OHLCV DataFrame."""
    work = df.copy()
    close = work["close"]
    high = work["high"]
    low = work["low"]
    volume = work["volume"]

    work["ema7"] = close.ewm(span=7, adjust=False, min_periods=7).mean()
    work["ema20"] = close.ewm(span=20, adjust=False, min_periods=20).mean()
    work["ema50"] = close.ewm(span=50, adjust=False, min_periods=50).mean()
    work["ema200"] = close.ewm(span=200, adjust=False, min_periods=200).mean()
    work["sma20"] = close.rolling(20, min_periods=20).mean()

    work["rsi14"] = compute_rsi(close, 14)
    work["stoch_k"], work["stoch_d"] = compute_stoch_rsi(work["rsi14"])

    ema12 = close.ewm(span=12, adjust=False, min_periods=12).mean()
    ema26 = close.ewm(span=26, adjust=False, min_periods=26).mean()
    work["macd"] = ema12 - ema26
    work["macd_signal"] = work["macd"].ewm(span=9, adjust=False, min_periods=9).mean()
    work["macd_hist"] = work["macd"] - work["macd_signal"]

    bb_mid = work["sma20"]
    bb_std = close.rolling(20, min_periods=20).std(ddof=0)
    work["bb_mid"] = bb_mid
    work["bb_upper"] = bb_mid + 2.0 * bb_std
    work["bb_lower"] = bb_mid - 2.0 * bb_std
    work["bb_width_pct"] = ((work["bb_upper"] - work["bb_lower"]) / bb_mid.replace(0.0, np.nan)) * 100.0
    bb_span = (work["bb_upper"] - work["bb_lower"]).replace(0.0, np.nan)
    work["bb_pct_b"] = (close - work["bb_lower"]) / bb_span

    work["atr14"], work["adx14"], work["plus_di"], work["minus_di"] = compute_atr_and_adx(high, low, close, 14)
    work["atr_pct"] = (work["atr14"] / close.replace(0.0, np.nan)) * 100.0

    vol_sma20 = volume.rolling(20, min_periods=5).mean()
    work["vol_ratio"] = np.where((volume > 0) & (vol_sma20 > 0), volume / vol_sma20, np.nan)

    trama_series, _ = compute_trama(high, low, close, length=99)
    work["trama"] = trama_series
    work["vol_osc_pct"] = compute_volume_oscillator(volume, short_len=5, long_len=10)

    patterns: list[str] = []
    for i in range(len(work)):
        prev_row = work.iloc[i - 1] if i > 0 else None
        patterns.append(detect_candle_pattern(work.iloc[i], prev_row))
    work["candle_pattern"] = patterns
    return work


def compute_timeframe_score(
    close: float,
    ema20: float | None,
    ema50: float | None,
    ema200: float | None,
    rsi14: float | None,
    rsi14_prev: float | None,
    macd_hist: float | None,
    prev_macd_hist: float | None,
    adx14: float | None,
    plus_di: float | None,
    minus_di: float | None,
    bb_pct_b: float | None,
    structure: str,
    vol_ratio: float | None,
    candle_bullish: bool,
    trama_state: str = "",
    sr_break_signal: str = "",
) -> float:
    """Compute a deterministic [-10, +10] score for one timeframe."""
    score = 0.0

    # 1. Trend vs Moving Averages (max +-4.0)
    if ema20 is not None:
        score += 1.2 if close > ema20 else -1.2
    if ema50 is not None:
        score += 1.2 if close > ema50 else -1.2
    if ema200 is not None:
        score += 1.0 if close > ema200 else -1.0
    if ema20 is not None and ema50 is not None:
        score += 0.6 if ema20 > ema50 else -0.6

    # 2. Momentum: RSI + MACD Histogram (max +-3.0)
    if rsi14 is not None:
        if rsi14 >= 60:
            score += 1.5
        elif rsi14 >= 52:
            score += 0.8
        elif rsi14 <= 40:
            score -= 1.5
        elif rsi14 <= 48:
            score -= 0.8
        if rsi14_prev is not None:
            if rsi14 - rsi14_prev >= 2.0:
                score += 0.3
            elif rsi14 - rsi14_prev <= -2.0:
                score -= 0.3

    if macd_hist is not None:
        if macd_hist > 0:
            score += 1.2 if (prev_macd_hist is None or macd_hist >= prev_macd_hist) else 0.6
        elif macd_hist < 0:
            score -= 1.2 if (prev_macd_hist is None or macd_hist <= prev_macd_hist) else 0.6

    # 3. Structure & Bollinger Position (max +-2.0)
    if "Breakout" in structure or "HH/HL" in structure:
        score += 1.3
    elif "Breakdown" in structure or "LH/LL" in structure:
        score -= 1.3

    if bb_pct_b is not None:
        if bb_pct_b >= 0.8:
            score += 0.7
        elif bb_pct_b <= 0.2:
            score -= 0.7
        elif bb_pct_b > 0.55:
            score += 0.3
        elif bb_pct_b < 0.45:
            score -= 0.3

    # 4. ADX Direction & Volume Confirmation (max +-1.0)
    if adx14 is not None and plus_di is not None and minus_di is not None and adx14 >= 18.0:
        score += 0.6 if plus_di > minus_di else -0.6

    if vol_ratio is not None and vol_ratio >= 1.3:
        score += 0.4 if candle_bullish else -0.4

    # 5. LuxAlgo TRAMA & S/R with Breaks confirmation / fakeout filter
    if trama_state == "Trên TRAMA (Tăng)":
        score += 0.7
    elif trama_state == "Trên TRAMA (Hồi)":
        score += 0.3
    elif trama_state == "Dưới TRAMA (Giảm)":
        score -= 0.7
    elif trama_state == "Dưới TRAMA (Chỉnh)":
        score -= 0.3

    if sr_break_signal == "Break Resistance (Vol Xác nhận)":
        score += 1.0
    elif sr_break_signal == "Break Resistance (Vol yếu)":
        score += 0.3
    elif sr_break_signal == "Fakeout Kháng cự (Rút râu)":
        score -= 0.9
    elif sr_break_signal == "Break Support (Vol Xác nhận)":
        score -= 1.0
    elif sr_break_signal == "Break Support (Vol yếu)":
        score -= 0.3
    elif sr_break_signal == "Fakeout Hỗ trợ (Rút chân)":
        score += 0.9

    if trama_state == "TRAMA Đi ngang (Sideway)":
        score *= 0.75

    return round(max(-10.0, min(10.0, score)), 1)


def analyze_series(
    asset: AssetConfig,
    series: OHLCVSeries,
    tz_name: str = "Asia/Bangkok",
) -> TimeframeSnapshot:
    """Compute full technical indicators, pivots, patterns, and TF score for an OHLCVSeries."""
    work = enrich_dataframe(series.df)
    last = work.iloc[-1]
    prev = work.iloc[-2] if len(work) >= 2 else None

    close = float(last["close"])
    open_p = float(last["open"])
    high_p = float(last["high"])
    low_p = float(last["low"])
    prev_close = float(prev["close"]) if prev is not None else None
    change_pct = ((close - prev_close) / prev_close) * 100.0 if (prev_close and prev_close != 0) else None

    ema20 = _safe_float(last["ema20"])
    ema50 = _safe_float(last["ema50"])
    ema200 = _safe_float(last["ema200"])
    pct_vs_ema20 = ((close - ema20) / ema20) * 100.0 if ema20 else None
    pct_vs_ema50 = ((close - ema50) / ema50) * 100.0 if ema50 else None
    pct_vs_ema200 = ((close - ema200) / ema200) * 100.0 if ema200 else None

    rsi14 = _safe_float(last["rsi14"])
    rsi14_prev = _safe_float(prev["rsi14"]) if prev is not None else None
    macd = _safe_float(last["macd"])
    macd_sig = _safe_float(last["macd_signal"])
    macd_hist = _safe_float(last["macd_hist"])
    prev_macd_hist = _safe_float(prev["macd_hist"]) if prev is not None else None

    # Floor pivots calculated from the latest completed bar so levels stay anchored.
    closed_rows = work[work["is_closed"]]
    pivot_ref = closed_rows.iloc[-1] if not closed_rows.empty else (prev if prev is not None else last)
    ph = float(pivot_ref["high"])
    pl = float(pivot_ref["low"])
    pc = float(pivot_ref["close"])
    pivot = (ph + pl + pc) / 3.0
    r1 = 2.0 * pivot - pl
    s1 = 2.0 * pivot - ph
    r2 = pivot + (ph - pl)
    s2 = pivot - (ph - pl)

    swing_h20 = _safe_float(work["high"].tail(20).max())
    swing_l20 = _safe_float(work["low"].tail(20).min())
    swing_h50 = _safe_float(work["high"].tail(50).max())
    swing_l50 = _safe_float(work["low"].tail(50).min())

    ma_alignment = _classify_ma_alignment(close, ema20, ema50, ema200)
    rsi_status = _classify_rsi(rsi14)
    macd_state = _classify_macd(macd, macd_sig, macd_hist, prev_macd_hist)
    structure = _classify_structure(work)
    vol_ratio = _safe_float(last["vol_ratio"])
    adx14 = _safe_float(last["adx14"])
    plus_di = _safe_float(last["plus_di"])
    minus_di = _safe_float(last["minus_di"])
    bb_pct_b = _safe_float(last["bb_pct_b"])

    trama_series, tc_series = compute_trama(work["high"], work["low"], work["close"], length=99)
    trama_val = _safe_float(trama_series.iloc[-1]) if not trama_series.empty else None
    trama_state = _classify_trama_state(close, trama_series, tc_series)
    sr_res, sr_sup, vol_osc_pct, sr_break_sig = compute_sr_with_breaks(work)

    tf_score = compute_timeframe_score(
        close=close,
        ema20=ema20,
        ema50=ema50,
        ema200=ema200,
        rsi14=rsi14,
        rsi14_prev=rsi14_prev,
        macd_hist=macd_hist,
        prev_macd_hist=prev_macd_hist,
        adx14=adx14,
        plus_di=plus_di,
        minus_di=minus_di,
        bb_pct_b=bb_pct_b,
        structure=structure,
        vol_ratio=vol_ratio,
        candle_bullish=(close >= open_p),
        trama_state=trama_state,
        sr_break_signal=sr_break_sig,
    )

    candle_time_local = pd.Timestamp(last["open_time"]).tz_convert(tz_name).strftime("%Y-%m-%d %H:%M")
    candle_status = "Đã đóng" if bool(last["is_closed"]) else "Đang chạy"

    last_closed_close: float | None = None
    last_closed_rsi14: float | None = None
    last_closed_time_local = ""
    if not closed_rows.empty:
        lc = closed_rows.iloc[-1]
        last_closed_close = float(lc["close"])
        last_closed_rsi14 = _safe_float(lc["rsi14"])
        last_closed_time_local = pd.Timestamp(lc["open_time"]).tz_convert(tz_name).strftime("%Y-%m-%d %H:%M")

    sig_parts = [structure, f"MACD: {macd_state}"]
    if sr_break_sig not in {"Trong biên S/R", "Thiếu dữ liệu S/R"}:
        sig_parts.append(sr_break_sig)
    if vol_ratio is not None and vol_ratio >= 1.5:
        sig_parts.append(f"Vol đột biến {vol_ratio:.1f}x")
    if rsi14 is not None and (rsi14 <= 30 or rsi14 >= 70):
        sig_parts.append(f"RSI {rsi14:.1f}")
    signal_summary = " | ".join(sig_parts)

    return TimeframeSnapshot(
        symbol=asset.symbol,
        name=asset.name,
        category=asset.category,
        currency=asset.currency,
        timeframe=series.timeframe,
        source=series.source,
        market_state=series.market_state,
        candle_time_local=candle_time_local,
        candle_status=candle_status,
        open=open_p,
        high=high_p,
        low=low_p,
        close=close,
        prev_close=prev_close,
        change_pct=change_pct,
        volume=float(last["volume"]),
        vol_ratio=vol_ratio,
        ema7=_safe_float(last["ema7"]),
        ema20=ema20,
        ema50=ema50,
        ema200=ema200,
        sma20=_safe_float(last["sma20"]),
        pct_vs_ema20=pct_vs_ema20,
        pct_vs_ema50=pct_vs_ema50,
        pct_vs_ema200=pct_vs_ema200,
        ma_alignment=ma_alignment,
        rsi14=rsi14,
        rsi14_prev=rsi14_prev,
        rsi_status=rsi_status,
        stoch_k=_safe_float(last["stoch_k"]),
        stoch_d=_safe_float(last["stoch_d"]),
        macd=macd,
        macd_signal=macd_sig,
        macd_hist=macd_hist,
        macd_state=macd_state,
        bb_upper=_safe_float(last["bb_upper"]),
        bb_mid=_safe_float(last["bb_mid"]),
        bb_lower=_safe_float(last["bb_lower"]),
        bb_width_pct=_safe_float(last["bb_width_pct"]),
        bb_pct_b=bb_pct_b,
        atr14=_safe_float(last["atr14"]),
        atr_pct=_safe_float(last["atr_pct"]),
        adx14=adx14,
        plus_di=plus_di,
        minus_di=minus_di,
        pivot=pivot,
        r1=r1,
        s1=s1,
        r2=r2,
        s2=s2,
        swing_high_20=swing_h20,
        swing_low_20=swing_l20,
        swing_high_50=swing_h50,
        swing_low_50=swing_l50,
        candle_pattern=str(last["candle_pattern"]),
        structure=structure,
        tf_score=tf_score,
        signal_summary=signal_summary,
        last_closed_close=last_closed_close,
        last_closed_rsi14=last_closed_rsi14,
        last_closed_time_local=last_closed_time_local,
        trama=trama_val,
        trama_state=trama_state,
        sr_resistance=sr_res,
        sr_support=sr_sup,
        vol_osc_pct=vol_osc_pct,
        sr_break_signal=sr_break_sig,
        history_df=work,
    )
