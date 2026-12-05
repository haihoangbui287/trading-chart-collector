import unittest
from datetime import datetime, timedelta, timezone

import pandas as pd

from src.collectors.base import normalize_ohlcv_rows, resample_ohlcv
from src.collectors.vn_stocks import _parse_tradingview_ohlc


class TestResamplingAndNormalization(unittest.TestCase):
    def test_resample_1h_to_4h(self) -> None:
        t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        rows = []
        for i in range(8):
            o_t = t0 + timedelta(hours=i)
            rows.append(
                {
                    "open_time": o_t,
                    "close_time": o_t + timedelta(hours=1) - timedelta(seconds=1),
                    "open": 100.0 + i,
                    "high": 110.0 + i,
                    "low": 95.0 + i,
                    "close": 101.0 + i,
                    "volume": 10.0,
                    "is_closed": True,
                }
            )
        df_1h = normalize_ohlcv_rows(rows)
        df_4h = resample_ohlcv(df_1h, "4H", now_utc=pd.Timestamp(datetime(2026, 12, 2, tzinfo=timezone.utc)))
        self.assertEqual(len(df_4h), 2)
        self.assertEqual(float(df_4h.iloc[0]["open"]), 100.0)
        self.assertEqual(float(df_4h.iloc[0]["high"]), 113.0)
        self.assertEqual(float(df_4h.iloc[0]["low"]), 95.0)
        self.assertEqual(float(df_4h.iloc[0]["close"]), 104.0)
        self.assertEqual(float(df_4h.iloc[0]["volume"]), 40.0)
        self.assertTrue(bool(df_4h.iloc[0]["is_closed"]))

    def test_resample_1d_to_1w_and_1m_pandas3_compatible(self) -> None:
        t0 = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)
        rows = []
        for i in range(60):
            d = t0 + timedelta(days=i)
            rows.append(
                {
                    "open_time": d,
                    "close_time": d + timedelta(hours=23, minutes=59),
                    "open": 50.0,
                    "high": 52.0,
                    "low": 49.0,
                    "close": 51.0,
                    "volume": 100.0,
                    "is_closed": True,
                }
            )
        df_1d = normalize_ohlcv_rows(rows)
        df_1w = resample_ohlcv(df_1d, "1W", now_utc=pd.Timestamp(datetime(2026, 12, 5, tzinfo=timezone.utc)))
        df_1m = resample_ohlcv(df_1d, "1M", now_utc=pd.Timestamp(datetime(2026, 12, 5, tzinfo=timezone.utc)))
        self.assertGreaterEqual(len(df_1w), 8)
        self.assertGreaterEqual(len(df_1m), 2)

    def test_vn_stock_price_scaling(self) -> None:
        payload = {
            "t": [1796004000, 1796090400],
            "o": [46.0, 46.5],
            "h": [47.0, 47.2],
            "l": [45.8, 46.1],
            "c": [46.5, 46.8],
            "v": [1000000, 1200000],
        }
        stock = _parse_tradingview_ohlc(payload, "1D", "FPT", "DNSE", scale_to_vnd=True)
        self.assertAlmostEqual(float(stock.df["close"].iloc[-1]), 46800.0)

        idx_payload = {
            "t": [1796004000, 1796090400],
            "o": [1650.0, 1655.0],
            "h": [1662.0, 1665.0],
            "l": [1648.0, 1650.0],
            "c": [1655.0, 1659.55],
            "v": [500000, 600000],
        }
        vni = _parse_tradingview_ohlc(idx_payload, "1D", "VNINDEX", "DNSE", scale_to_vnd=False)
        self.assertAlmostEqual(float(vni.df["close"].iloc[-1]), 1659.55)


if __name__ == "__main__":
    unittest.main()
