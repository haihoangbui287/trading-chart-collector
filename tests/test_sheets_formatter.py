import unittest

from src.config import load_config
from src.models import (
    ActiveOrderStatus,
    AssetSummary,
    MarketSentimentSnapshot,
    ShortTimeframeSummary,
)
from src.sheets.formatter import (
    build_gemini_summary_rows,
    build_short_timeframe_rows,
    evaluate_active_orders,
    summarize_trading_performance,
)


class TestSheetsFormatter(unittest.TestCase):
    def test_evaluate_active_orders_handles_open_and_pending(self) -> None:
        journal_rows = [
            [
                46361.29,
                "BTC",
                "4H",
                -9.0,
                "Short / Limit Retest",
                46800.0,
                49100.0,
                40800.0,
                2035.0,
                "",
                "",
                "",
                "Chờ khớp",
                43800.0,
            ],
            [
                46361.37,
                "SOL",
                "4H",
                -9.5,
                "Short / Stop-Limit",
                "$55,40",
                "$58,20",
                "$48,00",
                "$1.980,00",
                "",
                "",
                "",
                "Đang mở",
                "$51,80",
            ],
            [
                46350.0,
                "BTC",
                "4H",
                -5.0,
                "Short",
                61380.0,
                62500.0,
                58800.0,
                5000.0,
                "",
                58800.0,
                210.0,
                "Chốt lời",
            ],
        ]
        live_prices = {"BTC": 44880.0, "SOL": 57.5}
        orders = evaluate_active_orders(journal_rows, live_prices)
        self.assertEqual(len(orders), 2)

        btc_pending = orders[0]
        self.assertEqual(btc_pending.symbol, "BTC")
        self.assertEqual(btc_pending.status, "Chờ khớp")
        self.assertIn("Cách Entry", btc_pending.alert)

        sol_open = orders[1]
        self.assertEqual(sol_open.symbol, "SOL")
        self.assertEqual(sol_open.status, "Đang mở")
        self.assertLess(sol_open.unrealized_pnl_usd, 0.0)
        self.assertIn("Chỉ cách SL", sol_open.alert)

    def test_summarize_trading_performance_computes_stats_and_ignores_examples(self) -> None:
        journal_rows = [
            [46347.0, "BTC", "1H", 0.0, "Long / Spot", 57500.0, 56000.0, 62000.0, 500.0, "", "", "", "Ví dụ", "Demo row"],
            [46348.0, "BTC", "4H", -5.0, "Short", 61380.0, 62500.0, 58800.0, 5000.0, "", 58800.0, 210.0, "Chốt lời", "Win 1"],
            [46349.0, "ETH", "4H", -6.0, "Short", 1640.0, 1689.0, 1520.0, 3300.0, "", 1689.0, -100.0, "Cắt lỗ", "Loss 1"],
            [46350.0, "BTC", "4H", -7.0, "Short / Limit", 44600.0, 47000.0, 38600.0, 1860.0, "", "", "", "Đang mở", "Open 1"],
            [46351.0, "BNB", "1H", -5.0, "Short / Limit 1H", 441.66, 447.25, 427.68, 3950.0, "", "", "", "Chờ khớp", "Pending 1"],
        ]
        perf = summarize_trading_performance(journal_rows)
        self.assertEqual(perf.total_orders, 4)
        self.assertEqual(perf.closed_orders, 2)
        self.assertEqual(perf.open_orders, 1)
        self.assertEqual(perf.pending_orders, 1)
        self.assertEqual(perf.wins, 1)
        self.assertEqual(perf.losses, 1)
        self.assertAlmostEqual(perf.win_rate_pct, 50.0, places=1)
        self.assertAlmostEqual(perf.net_pnl_usd, 110.0, places=2)
        self.assertAlmostEqual(perf.gross_profit_usd, 210.0, places=2)
        self.assertAlmostEqual(perf.gross_loss_usd, -100.0, places=2)
        self.assertAlmostEqual(perf.profit_factor, 2.1, places=2)
        self.assertEqual(len(perf.by_asset), 3)
        self.assertEqual(len(perf.recent_closed), 2)

    def test_short_timeframe_tab_and_section3_keep_order_row_18(self) -> None:
        cfg = load_config()
        short_rows_input = [
            ShortTimeframeSummary(
                symbol=a.symbol,
                name=a.name,
                category=a.category,
                currency=a.currency,
                current_price=100.0,
                chg_15m_pct=0.2,
                chg_30m_pct=0.4,
                chg_1h_pct=0.8,
                score_15m=5.0,
                score_30m=4.5,
                score_1h=5.5,
                short_weighted_score=5.05,
                short_rating="STRONG LONG",
                context_4h_score=3.0,
                rsi_15m=58.0,
                rsi_30m=56.0,
                rsi_1h=55.0,
                ema20_15m=99.5,
                ema20_30m=99.0,
                ema20_1h=98.5,
                macd_15m_state="Dương",
                macd_30m_state="Dương",
                macd_1h_state="Dương",
                atr_15m_pct=0.8,
                atr_1h_pct=1.4,
                s1_1h=98.0,
                r1_1h=102.0,
                swing_low_15m=99.0,
                swing_high_15m=101.0,
                short_sl_pct=1.2,
                short_pos_usd=4166.67,
                short_tp1=101.8,
                short_tp2=103.0,
                short_signal="ĐỒNG THUẬN LONG 15p-30p-1H",
                source_summary="Test",
            )
            for a in cfg.assets
        ]
        st_rows = build_short_timeframe_rows(cfg, short_rows_input, {}, "2026-12-06 16:00")
        self.assertEqual(st_rows[0][17], "Cập nhật: 2026-12-06 16:00 GMT+7")
        self.assertEqual(len(st_rows[4]), 33)
        self.assertEqual(st_rows[5][0], cfg.assets[0].symbol)

        summaries = [
            AssetSummary(
                symbol=a.symbol,
                name=a.name,
                category=a.category,
                currency=a.currency,
                current_price=100.0,
                change_1h_pct=0.5,
                change_1d_pct=1.0,
                score_1m=2.0,
                score_1w=2.0,
                score_1d=2.0,
                score_4h=2.0,
                score_1h=2.0,
                weighted_score=2.0,
                rating_5_tier="MILD LONG",
                trigger_1h="Theo dõi",
                rsi_4h=50.0,
                rsi_1d=52.0,
                ema20_4h=99.0,
                ema50_4h=98.0,
                atr_4h_pct=2.0,
                support_near=95.0,
                resistance_near=105.0,
                suggested_sl_pct=3.0,
                suggested_position_usd=3333.33,
                tp1_price=104.5,
                tp2_price=107.5,
                alerts="Bình thường",
                source_summary="Test",
            )
            for a in cfg.assets
        ]
        orders = [
            ActiveOrderStatus(
                row_num=14,
                order_time="2026-12-05 07:00",
                symbol="BTC",
                timeframe="4H",
                direction="Short",
                status="Đang mở",
                entry=44600.0,
                sl=47000.0,
                tp1=41400.0,
                tp2=38600.0,
                capital_usd=1860.0,
                live_price=43800.0,
                unrealized_pnl_usd=33.36,
                unrealized_r=0.33,
                dist_to_entry_pct=-1.79,
                dist_to_sl_pct=7.31,
                dist_to_tp1_pct=5.48,
                dist_to_tp2_pct=11.87,
                alert="Theo dõi bình thường",
            )
        ]
        perf = summarize_trading_performance(
            [
                [46348.0, "BTC", "4H", -5.0, "Short", 61380.0, 62500.0, 58800.0, 5000.0, "", 58800.0, 210.0, "Chốt lời", ""],
                [46350.0, "BTC", "4H", -7.0, "Short", 44600.0, 47000.0, 38600.0, 1860.0, "", "", "", "Đang mở", ""],
            ]
        )
        gem_rows = build_gemini_summary_rows(
            config=cfg,
            summaries=summaries,
            macro_snapshots={},
            sentiment=MarketSentimentSnapshot(40, "Fear", 55.0, 12.0, 2400.0, "Test"),
            active_orders=orders,
            errors=[],
            updated_at_local="2026-12-06 16:00",
            performance=perf,
        )
        # Section 2 active orders start right after the asset table (5 header rows + N assets + blank + title + col header)
        order_header_idx = 5 + len(cfg.assets) + 2
        self.assertEqual(gem_rows[order_header_idx][0], "Dòng")
        self.assertEqual(gem_rows[order_header_idx + 1][2], "BTC")
        self.assertTrue(any(r and str(r[0]).startswith("3. TỔNG HỢP KẾT QUẢ GIAO DỊCH") for r in gem_rows))
        self.assertTrue(any(r and str(r[0]).startswith("4. NHẬT KÝ CHẠY HỆ THỐNG") for r in gem_rows))


if __name__ == "__main__":
    unittest.main()
