import unittest
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

from src.collectors.base import normalize_ohlcv_rows
from src.config import AssetConfig
from src.indicators.technical import (
    analyze_series,
    compute_atr_and_adx,
    compute_rsi,
    compute_sr_with_breaks,
    compute_trama,
    detect_candle_pattern,
)
from src.models import OHLCVSeries


def _make_trend_df(bars: int = 240, start_price: float = 100.0, step: float = 0.5) -> pd.DataFrame:
    base_time = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    rows = []
    price = start_price
    for i in range(bars):
        o = price
        c = price + step
        h = max(o, c) + 0.8
        l = min(o, c) - 0.6
        t0 = base_time + timedelta(hours=i)
        t1 = t0 + timedelta(hours=1) - timedelta(seconds=1)
        rows.append(
            {
                "open_time": t0,
                "close_time": t1,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": 1000.0 + (i % 10) * 100.0,
                "is_closed": i < bars - 1,
            }
        )
        price = c
    return normalize_ohlcv_rows(rows)


class TestTechnicalIndicators(unittest.TestCase):
    def test_rsi_monotone_up_reaches_100_and_down_near_0(self) -> None:
        up = pd.Series([float(i) for i in range(1, 40)])
        rsi_up = compute_rsi(up, 14)
        self.assertTrue(np.isnan(rsi_up.iloc[13]))
        self.assertAlmostEqual(float(rsi_up.iloc[-1]), 100.0, places=4)

        down = pd.Series([100.0 - float(i) for i in range(40)])
        rsi_down = compute_rsi(down, 14)
        self.assertAlmostEqual(float(rsi_down.iloc[-1]), 0.0, places=4)

        flat = pd.Series([50.0] * 30)
        rsi_flat = compute_rsi(flat, 14)
        self.assertAlmostEqual(float(rsi_flat.iloc[-1]), 50.0, places=4)

    def test_atr_and_adx_positive_on_trend(self) -> None:
        df = _make_trend_df(120, start_price=100.0, step=0.6)
        atr, adx, plus_di, minus_di = compute_atr_and_adx(df["high"], df["low"], df["close"], 14)
        self.assertGreater(float(atr.iloc[-1]), 0.0)
        self.assertGreater(float(adx.iloc[-1]), 20.0)
        self.assertGreater(float(plus_di.iloc[-1]), float(minus_di.iloc[-1]))

    def test_candle_patterns(self) -> None:
        prev = pd.Series({"open": 105.0, "high": 106.0, "low": 99.0, "close": 100.0})
        curr_engulf = pd.Series({"open": 99.5, "high": 107.0, "low": 99.0, "close": 106.5})
        self.assertEqual(detect_candle_pattern(curr_engulf, prev), "Bullish Engulfing")

        pinbar = pd.Series({"open": 100.0, "high": 101.0, "low": 90.0, "close": 100.8})
        self.assertEqual(detect_candle_pattern(pinbar, None), "Pinbar Bull (Rút chân)")

    def test_analyze_series_bullish_uptrend_and_zero_volume_safe(self) -> None:
        df = _make_trend_df(240, start_price=100.0, step=0.4)
        df["volume"] = 0.0  # Simulate macro index like US10Y/DXY with zero volume
        asset = AssetConfig(
            symbol="TEST",
            name="Test Asset",
            category="macro_yahoo",
            currency="PTS",
            timeframes=("1H",),
        )
        series = OHLCVSeries(symbol="TEST", timeframe="1H", source="UnitTest", df=df)
        snap = analyze_series(asset, series)
        self.assertIsNone(snap.vol_ratio)
        self.assertEqual(snap.candle_status, "Đang chạy")
        self.assertGreater(snap.tf_score, 4.0)
        self.assertIsNotNone(snap.ema200)
        self.assertIsNotNone(snap.pivot)
        self.assertIsNotNone(snap.last_closed_close)
        self.assertIsNotNone(snap.trama)
        self.assertIn("TRAMA", snap.trama_state)

    def test_trama_tracks_trend_and_flattens_on_sideways(self) -> None:
        df_trend = _make_trend_df(160, start_price=100.0, step=0.5)
        ama_t, tc_t = compute_trama(df_trend["high"], df_trend["low"], df_trend["close"], length=99)
        self.assertGreater(float(tc_t.iloc[-1]), 0.5)
        self.assertGreater(float(ama_t.iloc[-1]), 140.0)

        # Flat sideways range (identical high/low/close after initial bars) -> tc drops to 0
        df_flat = _make_trend_df(160, start_price=100.0, step=0.0)
        df_flat["high"] = 101.0
        df_flat["low"] = 99.0
        df_flat["close"] = 100.0
        ama_f, tc_f = compute_trama(df_flat["high"], df_flat["low"], df_flat["close"], length=50)
        self.assertAlmostEqual(float(tc_f.iloc[-1]), 0.0, places=6)
        self.assertAlmostEqual(float(ama_f.iloc[-1]), 100.0, places=4)

    def test_sr_with_breaks_detects_volume_confirmed_breakout_and_fakeout(self) -> None:
        df = _make_trend_df(60, start_price=100.0, step=0.0)
        df["high"] = 101.0
        df["low"] = 99.0
        df["close"] = 100.0
        df["volume"] = 1000.0
        # Confirmed pivot high at index 20 (15 left + 15 right -> confirmed by index 35)
        df.loc[20, "high"] = 110.0
        df.loc[20, "close"] = 108.0
        # Confirmed pivot low at index 25
        df.loc[25, "low"] = 90.0
        df.loc[25, "close"] = 92.0

        # Case 1: Breakout above 110 with strong volume surge
        df_brk = df.copy()
        df_brk.loc[59, "close"] = 112.0
        df_brk.loc[59, "high"] = 113.0
        df_brk.loc[59, "volume"] = 5000.0
        res, sup, vol_osc, sig = compute_sr_with_breaks(df_brk, left_bars=15, right_bars=15, vol_thresh=20.0)
        self.assertAlmostEqual(res, 110.0, places=2)
        self.assertAlmostEqual(sup, 90.0, places=2)
        self.assertGreater(vol_osc, 20.0)
        self.assertEqual(sig, "Break Resistance (Vol Xác nhận)")

        # Case 2: Wick sweeps above 110 and closes back inside -> Fakeout
        df_fake = df.copy()
        df_fake.loc[59, "high"] = 112.0
        df_fake.loc[59, "close"] = 109.0
        _, _, _, sig_fake = compute_sr_with_breaks(df_fake, left_bars=15, right_bars=15, vol_thresh=20.0)
        self.assertEqual(sig_fake, "Fakeout Kháng cự (Rút râu)")


if __name__ == "__main__":
    unittest.main()
