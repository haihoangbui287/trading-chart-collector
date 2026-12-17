import unittest
from datetime import datetime, timezone

import pandas as pd

from src.collectors.base import normalize_ohlcv_rows
from src.collectors.equities_macro import (
    _detect_yahoo_market_state,
    get_us_23x5_session_state,
    is_us_23x5_overnight_window,
    merge_nasdaq_daily_bar,
    merge_yahoo_and_nasdaq_intraday,
    parse_nasdaq_chart_points,
)


class TestUS23x5Equities(unittest.TestCase):
    def test_us_23x5_overnight_window_boundaries(self) -> None:
        # Sun 21:00 EST (Mon 02:00 UTC / Mon 09:00 GMT+7) -> Overnight ON
        self.assertTrue(is_us_23x5_overnight_window(datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)))
        self.assertEqual(get_us_23x5_session_state(datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)), "OVERNIGHT (23/5)")
        # Mon 03:20 EST (Mon 08:20 UTC / Mon 15:20 GMT+7) -> Overnight ON
        self.assertTrue(is_us_23x5_overnight_window(datetime(2026, 12, 7, 8, 20, tzinfo=timezone.utc)))
        # Mon 04:00 EST (Mon 09:00 UTC / Mon 16:00 GMT+7) -> Pre-market, not Overnight
        self.assertFalse(is_us_23x5_overnight_window(datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)))
        self.assertEqual(get_us_23x5_session_state(datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)), "PRE")
        # Mon 20:30 EST (Tue 01:30 UTC / Tue 08:30 GMT+7) -> Daily 1h maintenance break
        self.assertFalse(is_us_23x5_overnight_window(datetime(2026, 12, 8, 1, 30, tzinfo=timezone.utc)))
        self.assertEqual(get_us_23x5_session_state(datetime(2026, 12, 8, 1, 30, tzinfo=timezone.utc)), "CLOSED")
        # Sat 10:00 EST -> Weekend closed
        self.assertFalse(is_us_23x5_overnight_window(datetime(2026, 12, 5, 15, 0, tzinfo=timezone.utc)))
        self.assertEqual(get_us_23x5_session_state(datetime(2026, 12, 5, 15, 0, tzinfo=timezone.utc)), "CLOSED")

    def test_detect_market_state_overnight_for_us_stocks(self) -> None:
        now_overnight = datetime(2026, 12, 7, 8, 20, tzinfo=timezone.utc).timestamp()
        state = _detect_yahoo_market_state(
            meta={"marketState": None, "currentTradingPeriod": {}},
            now_sec=now_overnight,
            is_us_stock=True,
            has_live_overnight=True,
        )
        self.assertEqual(state, "OVERNIGHT (23/5)")

        # Macro index during the same hour without 23/5 remains CLOSED
        macro_state = _detect_yahoo_market_state(
            meta={"marketState": None, "currentTradingPeriod": {}},
            now_sec=now_overnight,
            is_us_stock=False,
            has_live_overnight=False,
        )
        self.assertEqual(macro_state, "CLOSED")

    def test_parse_nasdaq_chart_points_fixes_ny_wall_clock_epoch(self) -> None:
        # 1796590800000 ms = 2026-12-06 21:00:00 if interpreted as UTC, representing 9:00 PM EST (= 02:00 UTC Dec 7)
        payload = {
            "data": {
                "chart": [
                    {"x": 1796590800000, "y": 136.05, "w": 500.0, "z": {"time": "9:00 PM"}},
                    {"x": 1796590860000, "y": 137.10, "w": 120.0, "z": {"time": "9:01 PM"}},
                    {"x": 1796591700000, "y": 136.80, "w": 80.0, "z": {"time": "9:15 PM"}},
                ]
            }
        }
        pts = parse_nasdaq_chart_points(payload, now_utc=datetime(2026, 12, 7, 8, 30, tzinfo=timezone.utc))
        self.assertEqual(len(pts), 3)
        self.assertEqual(pts["timestamp"].iloc[0], pd.Timestamp("2026-12-07 02:00:00+00:00"))
        self.assertEqual(pts["timestamp"].iloc[-1], pd.Timestamp("2026-12-07 02:15:00+00:00"))
        self.assertAlmostEqual(float(pts["volume"].sum()), 700.0)

    def test_merge_intraday_and_daily_bars_preserves_yahoo_and_adds_overnight(self) -> None:
        df_yahoo_15m = normalize_ohlcv_rows(
            [
                {
                    "open_time": pd.Timestamp("2026-12-05 00:45:00+00:00"),
                    "close_time": pd.Timestamp("2026-12-05 00:59:59+00:00"),
                    "open": 134.0,
                    "high": 134.2,
                    "low": 133.5,
                    "close": 133.63,
                    "volume": 10000.0,
                    "is_closed": True,
                }
            ]
        )
        pts = pd.DataFrame(
            [
                {"timestamp": pd.Timestamp("2026-12-07 02:00:00+00:00"), "price": 136.05, "volume": 500.0},
                {"timestamp": pd.Timestamp("2026-12-07 02:05:00+00:00"), "price": 137.20, "volume": 200.0},
                {"timestamp": pd.Timestamp("2026-12-07 02:15:00+00:00"), "price": 136.70, "volume": 150.0},
            ]
        )
        now_ts = pd.Timestamp("2026-12-07 02:20:00+00:00")
        merged_15m, did_merge = merge_yahoo_and_nasdaq_intraday(df_yahoo_15m, pts, "15M", now_utc=now_ts)
        self.assertTrue(did_merge)
        self.assertEqual(len(merged_15m), 3)
        self.assertTrue(bool(merged_15m.iloc[1]["is_closed"]))
        self.assertFalse(bool(merged_15m.iloc[2]["is_closed"]))
        self.assertAlmostEqual(float(merged_15m.iloc[1]["high"]), 137.20)

        df_yahoo_1d = normalize_ohlcv_rows(
            [
                {
                    "open_time": pd.Timestamp("2026-12-04 14:30:00+00:00"),
                    "close_time": pd.Timestamp("2026-12-05 14:29:59+00:00"),
                    "open": 140.05,
                    "high": 141.18,
                    "low": 136.51,
                    "close": 138.81,
                    "volume": 341870600.0,
                    "is_closed": True,
                }
            ]
        )
        merged_1d, did_1d = merge_nasdaq_daily_bar(df_yahoo_1d, pts)
        self.assertTrue(did_1d)
        self.assertEqual(len(merged_1d), 2)
        self.assertFalse(bool(merged_1d.iloc[-1]["is_closed"]))
        self.assertAlmostEqual(float(merged_1d.iloc[-1]["close"]), 136.70)

        # Once Yahoo already has Monday Dec 7 regular 1D bar, do not append duplicate
        df_yahoo_with_mon = normalize_ohlcv_rows(
            [
                df_yahoo_1d.iloc[0].to_dict(),
                {
                    "open_time": pd.Timestamp("2026-12-07 14:30:00+00:00"),
                    "close_time": pd.Timestamp("2026-12-08 14:29:59+00:00"),
                    "open": 136.8,
                    "high": 139.0,
                    "low": 136.0,
                    "close": 138.5,
                    "volume": 5000000.0,
                    "is_closed": False,
                },
            ]
        )
        no_dup_1d, did_dup = merge_nasdaq_daily_bar(df_yahoo_with_mon, pts)
        self.assertFalse(did_dup)
        self.assertEqual(len(no_dup_1d), 2)


if __name__ == "__main__":
    unittest.main()
