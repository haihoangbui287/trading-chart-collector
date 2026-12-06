import unittest

from src.config import AssetConfig
from src.indicators.scoring import rate_5_tier, summarize_asset, summarize_short_timeframe
from src.models import TimeframeSnapshot


def _snap(tf: str, score: float, close: float = 100.0, atr_pct: float = 2.0) -> TimeframeSnapshot:
    return TimeframeSnapshot(
        symbol="BTC",
        name="Bitcoin",
        category="crypto",
        currency="USD",
        timeframe=tf,
        source="Test",
        market_state="24/7",
        candle_time_local="2026-12-05 14:00",
        candle_status="Đã đóng",
        open=close,
        high=close * 1.01,
        low=close * 0.99,
        close=close,
        prev_close=close * 0.995,
        change_pct=0.5,
        volume=1000.0,
        vol_ratio=1.1,
        ema7=close * 0.99,
        ema20=close * 0.98,
        ema50=close * 0.96,
        ema200=close * 0.92,
        sma20=close * 0.98,
        pct_vs_ema20=2.0,
        pct_vs_ema50=4.0,
        pct_vs_ema200=8.0,
        ma_alignment="Bullish Stack",
        rsi14=55.0,
        rsi14_prev=53.0,
        rsi_status="Tích cực",
        stoch_k=60.0,
        stoch_d=55.0,
        macd=1.2,
        macd_signal=0.8,
        macd_hist=0.4,
        macd_state="Dương mở rộng",
        bb_upper=close * 1.03,
        bb_mid=close,
        bb_lower=close * 0.97,
        bb_width_pct=6.0,
        bb_pct_b=0.65,
        atr14=close * (atr_pct / 100.0),
        atr_pct=atr_pct,
        adx14=24.0,
        plus_di=28.0,
        minus_di=14.0,
        pivot=close,
        r1=close * 1.02,
        s1=close * 0.98,
        r2=close * 1.04,
        s2=close * 0.96,
        swing_high_20=close * 1.03,
        swing_low_20=close * 0.97,
        swing_high_50=close * 1.06,
        swing_low_50=close * 0.94,
        candle_pattern="Bull Candle",
        structure="HH/HL (Cấu trúc Tăng)",
        tf_score=score,
        signal_summary="Test",
    )


class TestScoring(unittest.TestCase):
    def test_rating_thresholds(self) -> None:
        self.assertEqual(rate_5_tier(7.0), "STRONG LONG")
        self.assertEqual(rate_5_tier(3.0), "MILD LONG")
        self.assertEqual(rate_5_tier(0.0), "NEUTRAL / HOLD")
        self.assertEqual(rate_5_tier(-3.0), "MILD SHORT")
        self.assertEqual(rate_5_tier(-7.0), "STRONG SHORT")

    def test_weighted_confluence_and_fixed_risk_sizing(self) -> None:
        asset = AssetConfig(
            symbol="BTC",
            name="Bitcoin",
            category="crypto",
            currency="USD",
            timeframes=("1H", "4H", "1D", "1W", "1M"),
            price_decimals=2,
        )
        snaps = {
            "1M": _snap("1M", -8.0, close=45000.0),
            "1W": _snap("1W", -9.0, close=45000.0),
            "1D": _snap("1D", -9.0, close=45000.0),
            "4H": _snap("4H", -7.0, close=45000.0, atr_pct=2.0),
            "1H": _snap("1H", -4.0, close=45000.0),
        }
        weights = {"1M": 0.20, "1W": 0.30, "1D": 0.30, "4H": 0.20}
        summary = summarize_asset(asset, snaps, weights, fixed_risk_usd=100.0)
        # 0.2*(-8) + 0.3*(-9) + 0.3*(-9) + 0.2*(-7) = -1.6 - 2.7 - 2.7 - 1.4 = -8.4
        self.assertAlmostEqual(summary.weighted_score, -8.4, places=1)
        self.assertEqual(summary.rating_5_tier, "STRONG SHORT")
        # SL = 1.5 * 2.0% = 3.0% -> Position = $100 / 0.03 = $3333.33
        self.assertAlmostEqual(summary.suggested_sl_pct, 3.0, places=2)
        self.assertAlmostEqual(summary.suggested_position_usd, 3333.33, places=1)
        self.assertLess(summary.tp1_price, 45000.0)
        self.assertLess(summary.tp2_price, summary.tp1_price)

    def test_ignores_narrow_after_hours_4h_pivot(self) -> None:
        asset = AssetConfig(
            symbol="NVDA",
            name="NVIDIA",
            category="us_stock",
            currency="USD",
            timeframes=("1H", "4H", "1D"),
            price_decimals=2,
        )
        snap_4h = _snap("4H", -5.0, close=134.0, atr_pct=3.5)
        snap_4h.s1 = 133.9
        snap_4h.r1 = 134.1  # Ultra-narrow 0.2 span vs ATR 4.69 -> should be ignored
        snap_4h.swing_low_20 = 131.0
        snap_4h.swing_high_20 = 148.0
        snap_1d = _snap("1D", -4.0, close=134.0, atr_pct=4.0)
        snap_1d.s1 = 130.0
        snap_1d.r1 = 144.0
        snap_1d.swing_low_20 = 128.0
        snap_1d.swing_high_20 = 152.0

        summary = summarize_asset(asset, {"4H": snap_4h, "1D": snap_1d}, {"1D": 0.6, "4H": 0.4})
        self.assertEqual(summary.support_near, 131.0)
        self.assertEqual(summary.resistance_near, 144.0)

    def test_summarize_short_timeframe_15m_30m_1h(self) -> None:
        asset = AssetConfig(
            symbol="BTC",
            name="Bitcoin",
            category="crypto",
            currency="USD",
            timeframes=("15M", "30M", "1H", "4H"),
            price_decimals=2,
        )
        snaps = {
            "15M": _snap("15M", 7.5, close=44000.0, atr_pct=0.8),
            "30M": _snap("30M", 6.5, close=44000.0, atr_pct=1.0),
            "1H": _snap("1H", 6.0, close=44000.0, atr_pct=1.2),
            "4H": _snap("4H", -3.0, close=44000.0, atr_pct=2.0),
        }
        short_sum = summarize_short_timeframe(
            asset,
            snaps,
            {"1H": 0.40, "30M": 0.30, "15M": 0.30},
            short_fixed_risk_usd=50.0,
        )
        # 0.4*(6.0) + 0.3*(6.5) + 0.3*(7.5) = 2.4 + 1.95 + 2.25 = 6.6
        self.assertAlmostEqual(short_sum.short_weighted_score, 6.6, places=1)
        self.assertEqual(short_sum.short_rating, "STRONG LONG")
        self.assertAlmostEqual(short_sum.context_4h_score, -3.0, places=1)
        # SL = 1.0 * atr_1h (1.2%) = 1.2% -> $50 / 0.012 = $4166.67
        self.assertAlmostEqual(short_sum.short_sl_pct, 1.2, places=2)
        self.assertAlmostEqual(short_sum.short_pos_usd, 4166.67, places=1)
        self.assertGreater(short_sum.short_tp1, 44000.0)
        self.assertGreater(short_sum.short_tp2, short_sum.short_tp1)
        self.assertEqual(short_sum.short_signal, "Hồi ngắn ngược trend 4H")

        snaps_aligned = {**snaps, "4H": _snap("4H", 4.0, close=44000.0, atr_pct=2.0)}
        aligned_sum = summarize_short_timeframe(
            asset,
            snaps_aligned,
            {"1H": 0.40, "30M": 0.30, "15M": 0.30},
            short_fixed_risk_usd=50.0,
        )
        self.assertEqual(aligned_sum.short_signal, "Đồng pha 15p-1H-4H")


if __name__ == "__main__":
    unittest.main()
