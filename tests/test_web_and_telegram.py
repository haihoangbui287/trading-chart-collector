import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from src.config import load_config
from src.models import ActiveOrderStatus, AssetSummary, CryptoDerivativesSnapshot, ShortTimeframeSummary
from src.telegram.bot import AlertDeduplicator, TelegramBotPoller, TelegramNotifier
from src.web.bot_strategy import (
    assess_portfolio_context,
    compute_short_tf_levels,
    evaluate_asset_filters,
    evaluate_btc_spot_dca,
    evaluate_pending_trailing,
)
from src.web.orders_store import OrdersStore
from src.web.server import create_app
from src.web.state import MarketStateService


def _sample_order(
    row_num: int = 1,
    symbol: str = "BNB",
    status: str = "Đang mở",
    live: float = 450.0,
    dist_sl: float = 0.65,
    dist_tp1: float = 2.7,
    alert: str = "Cảnh báo: Chỉ cách SL 0.65%",
) -> ActiveOrderStatus:
    return ActiveOrderStatus(
        row_num=row_num,
        order_time="2026-12-09 09:34",
        symbol=symbol,
        timeframe="1H",
        direction="Short / Limit EMA20",
        status=status,
        entry=446.8,
        sl=452.9,
        tp1=437.65,
        tp2=431.6,
        capital_usd=3676.0,
        live_price=live,
        unrealized_pnl_usd=-26.3,
        unrealized_r=-0.52,
        dist_to_entry_pct=0.72,
        dist_to_sl_pct=dist_sl,
        dist_to_tp1_pct=dist_tp1,
        dist_to_tp2_pct=4.1,
        alert=alert,
    )


class TestTelegramAndWeb(unittest.TestCase):
    def test_alert_deduplicator_cooldown_and_escalation(self) -> None:
        dedup = AlertDeduplicator(cooldown_seconds=1800.0)
        near_sl = _sample_order(dist_sl=0.65)

        first = dedup.evaluate([near_sl], now_ts=1000.0)
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0].level, "NEAR_SL")

        # Within cooldown with same level -> suppressed
        second = dedup.evaluate([near_sl], now_ts=1200.0)
        self.assertEqual(len(second), 0)

        # Escalation to HIT_SL fires immediately
        hit_sl = _sample_order(live=453.5, dist_sl=-0.13, alert="CẢNH BÁO: Giá đã chạm/vượt SL!")
        third = dedup.evaluate([hit_sl], now_ts=1250.0)
        self.assertEqual(len(third), 1)
        self.assertEqual(third[0].level, "HIT_SL")

        # After cooldown elapses -> fires again
        fourth = dedup.evaluate([hit_sl], now_ts=3100.0)
        self.assertEqual(len(fourth), 1)

    def test_telegram_bot_command_router(self) -> None:
        summary_ant = AssetSummary(
            symbol="ANT",
            name="Anthropic, PBC",
            category="us_stock",
            currency="USD",
            current_price=115.0,
            change_1h_pct=0.5,
            change_1d_pct=-1.0,
            score_1m=0.0,
            score_1w=0.0,
            score_1d=1.3,
            score_4h=2.2,
            score_1h=1.6,
            weighted_score=0.8,
            rating_5_tier="NEUTRAL / HOLD",
            trigger_1h="Sideway",
            rsi_4h=55.3,
            rsi_1d=None,
            ema20_4h=114.0,
            ema50_4h=None,
            atr_4h_pct=4.2,
            support_near=112.0,
            resistance_near=120.0,
            suggested_sl_pct=6.3,
            suggested_position_usd=1587.0,
            tp1_price=125.8,
            tp2_price=133.1,
            alerts="Ổn định",
            source_summary="Yahoo Finance + Nasdaq 23/5",
        )
        short_ant = ShortTimeframeSummary(
            symbol="ANT",
            name="Anthropic, PBC",
            category="us_stock",
            currency="USD",
            current_price=115.0,
            chg_15m_pct=0.1,
            chg_30m_pct=0.2,
            chg_1h_pct=0.5,
            score_15m=1.0,
            score_30m=1.2,
            score_1h=1.6,
            short_weighted_score=1.3,
            short_rating="NEUTRAL / HOLD",
            context_4h_score=2.2,
            rsi_15m=52.0,
            rsi_30m=53.0,
            rsi_1h=54.0,
            ema20_15m=114.8,
            ema20_30m=114.5,
            ema20_1h=114.2,
            macd_15m_state="Dương",
            macd_30m_state="Dương",
            macd_1h_state="Dương",
            atr_15m_pct=0.8,
            atr_1h_pct=2.0,
            s1_1h=113.5,
            r1_1h=116.8,
            swing_low_15m=113.8,
            swing_high_15m=116.2,
            short_sl_pct=2.0,
            short_pos_usd=2500.0,
            short_tp1=118.45,
            short_tp2=120.75,
            short_signal="Đồng pha",
            source_summary="Yahoo Finance + Nasdaq 23/5",
        )
        state = {
            "updated_at_local": "2026-12-09 16:00:00",
            "summaries": [summary_ant],
            "short_summaries": [short_ant],
            "active_orders": [_sample_order()],
            "sentiment": None,
            "macro_snapshots": {},
            "asset_snapshots": {},
        }
        poller = TelegramBotPoller(TelegramNotifier(bot_token="", chat_id=""), lambda: state)
        self.assertIn("ANT", poller.handle_command("/tomtat"))
        self.assertIn("Anthropic, PBC", poller.handle_command("/gia ant"))
        self.assertIn("BNB", poller.handle_command("/lenh"))
        self.assertIn("KHUNG NGẮN", poller.handle_command("/khungngan"))

    def test_orders_store_and_fastapi_crud(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "orders.db"
            store = OrdersStore(db_path=db_path)
            svc = MarketStateService(config=load_config(), orders_store=store, enable_background=False)
            svc.live_prices["BTC"] = 48000.0
            app = create_app(service=svc, enable_background=False)
            client = TestClient(app)

            # Health & homepage
            r_home = client.get("/")
            self.assertEqual(r_home.status_code, 200)
            self.assertIn("Bảng điều khiển giao dịch 24/7", r_home.text)

            r_health = client.get("/api/health")
            self.assertEqual(r_health.status_code, 200)
            self.assertTrue(r_health.json()["ok"])

            # Create an open Short BTC order
            r_create = client.post(
                "/api/orders",
                json={
                    "symbol": "BTC",
                    "timeframe": "4H",
                    "direction": "Short / Limit EMA20",
                    "status": "Đang mở",
                    "entry": 48500.0,
                    "sl": 50000.0,
                    "tp1": 46000.0,
                    "capital_usd": 2000.0,
                },
            )
            self.assertEqual(r_create.status_code, 200)
            order_id = r_create.json()["order"]["id"]

            r_orders = client.get("/api/orders")
            self.assertEqual(r_orders.status_code, 200)
            data = r_orders.json()
            self.assertEqual(len(data["active_orders"]), 1)
            self.assertGreater(data["active_orders"][0]["unrealized_pnl_usd"], 0.0)
            self.assertGreater(data["portfolio_heat"]["open_risk_usd"], 0.0)

            # Close the order -> auto-calculates realized PnL
            r_patch = client.patch(
                f"/api/orders/{order_id}",
                json={"status": "Chốt lời", "exit_price": 46500.0},
            )
            self.assertEqual(r_patch.status_code, 200)
            self.assertGreater(r_patch.json()["order"]["pnl_usd"], 0.0)

            # Delete
            r_del = client.delete(f"/api/orders/{order_id}")
            self.assertEqual(r_del.status_code, 200)
            self.assertEqual(len(store.list_orders()), 0)

    def test_auto_execute_fill_tp1_be_tp2_and_sl_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "orders.db"
            store = OrdersStore(db_path=db_path)

            # 1. Pending Long NVDA Limit order -> fills at <= 125 -> TP1 (50% + BE) at >= 135 -> TP2 at >= 145
            o1 = store.create_order(
                {
                    "symbol": "NVDA",
                    "timeframe": "4H",
                    "direction": "Long / Limit",
                    "status": "Chờ khớp",
                    "entry": 125.0,
                    "sl": 120.0,
                    "tp1": 135.0,
                    "tp2": 145.0,
                    "capital_usd": 2000.0,
                }
            )
            ev_fill = store.process_live_executions({"NVDA": 124.5})
            self.assertEqual(len(ev_fill), 1)
            self.assertEqual(ev_fill[0]["event_type"], "AUTO_FILL")
            self.assertEqual(store.get_order(o1["id"])["status"], "Đang mở")

            # Hit TP1 -> closes 50% ($1000 cap -> +$80), moves SL to BE (125.0)
            ev_tp1 = store.process_live_executions({"NVDA": 135.0})
            self.assertEqual(len(ev_tp1), 1)
            self.assertEqual(ev_tp1[0]["event_type"], "AUTO_TP1_50PCT")
            mid = store.get_order(o1["id"])
            self.assertEqual(mid["tp1_hit"], 1)
            self.assertAlmostEqual(mid["sl"], 125.0, places=2)
            self.assertAlmostEqual(mid["capital_usd"], 1000.0, places=2)
            self.assertAlmostEqual(mid["realized_partial_pnl"], 80.0, places=2)

            # Hit TP2 -> closes remaining 50% ($1000 cap -> +$160), total PnL = $240
            ev_tp2 = store.process_live_executions({"NVDA": 145.0})
            self.assertEqual(len(ev_tp2), 1)
            self.assertEqual(ev_tp2[0]["event_type"], "AUTO_TP2")
            done1 = store.get_order(o1["id"])
            self.assertEqual(done1["status"], "Chốt lời")
            self.assertAlmostEqual(done1["pnl_usd"], 240.0, places=2)

            # 2. Short BNB order hits SL -> auto-closes as Cắt lỗ and updates performance
            o2 = store.create_order(
                {
                    "symbol": "BNB",
                    "timeframe": "1H",
                    "direction": "Short",
                    "status": "Đang mở",
                    "entry": 450.0,
                    "sl": 460.0,
                    "tp1": 435.0,
                    "tp2": 425.0,
                    "capital_usd": 2250.0,
                }
            )
            ev_sl = store.process_live_executions({"BNB": 460.0})
            self.assertEqual(len(ev_sl), 1)
            self.assertEqual(ev_sl[0]["event_type"], "AUTO_SL")
            done2 = store.get_order(o2["id"])
            self.assertEqual(done2["status"], "Cắt lỗ")
            self.assertAlmostEqual(done2["pnl_usd"], -50.0, places=2)

            perf = store.summarize_performance()
            self.assertEqual(perf.closed_orders, 2)
            self.assertEqual(perf.wins, 1)
            self.assertEqual(perf.losses, 1)
            self.assertAlmostEqual(perf.win_rate_pct, 50.0, places=1)
            self.assertAlmostEqual(perf.net_pnl_usd, 190.0, places=2)

            # 3. Settings persistence API
            svc = MarketStateService(config=load_config(), orders_store=store, enable_background=False)
            app = create_app(service=svc, enable_background=False)
            client = TestClient(app)
            r_set = client.patch(
                "/api/settings",
                json={"auto_signal_bot": True, "auto_short_bot": True, "auto_trail_pending": True, "auto_execute": True},
            )
            self.assertEqual(r_set.status_code, 200)
            self.assertTrue(r_set.json()["settings"]["auto_signal_bot"])
            self.assertTrue(r_set.json()["settings"]["auto_short_bot"])

    def test_40_assets_and_bot_strategy_skills(self) -> None:
        cfg = load_config()
        syms = {a.symbol: a for a in cfg.assets}
        self.assertEqual(len(syms), 40)
        for req in ("TSM", "ASML", "AMAT", "MRVL", "ANET", "SNDK", "AAPL", "CRWD", "PANW", "VST", "CEG", "GEV", "XOM", "JPM", "GS", "V", "BRK.B", "LLY", "UNH", "WMT", "COST", "LMT", "HWM", "COIN"):
            self.assertIn(req, syms)
        self.assertEqual(syms["BRK.B"].yahoo_symbol, "BRK-B")

        # Mandatory 15p-1H SL >= 1.5x ATR 1H (e.g. ATR 1.8% -> SL >= 2.7%, capital = $50 / 0.027)
        sl_pct, sl_p, tp1, tp2, cap = compute_short_tf_levels(100.0, True, atr_1h_pct=1.8, swing_15m=98.0, short_risk_usd=50.0)
        self.assertGreaterEqual(sl_pct, 2.7)
        self.assertAlmostEqual(cap, round(50.0 / (sl_pct / 100.0), 2), places=1)
        self.assertLess(sl_p, 100.0)
        self.assertGreater(tp1, 100.0)
        self.assertGreater(tp2, tp1)

        # Higher-Low Absorption blocks Short & warns Soft SL Short
        hl_candles = []
        lows = [99.0, 99.1, 99.3, 99.5, 99.7, 99.9, 100.1, 100.3, 100.5, 100.8, 101.0, 101.2]
        for lo in lows:
            hl_candles.append({"open": lo + 0.5, "high": lo + 1.5, "low": lo, "close": lo + 1.0, "volume": 100.0, "is_closed": True})
        tf_map = {
            "1H": {"candles": hl_candles, "close": 101.2, "candle_pattern": "Bull Candle"},
            "4H": {"vol_ratio": 0.55, "ema7": 100.5, "macd_state": "Dương"},
            "15M": {"structure": "HH/HL (Cấu trúc Tăng)", "vol_ratio": 1.6, "candle_pattern": "Bull Candle"},
            "1D": {"rsi14": 22.0, "last_closed_rsi14": 22.0},
        }
        short_sum = ShortTimeframeSummary(
            symbol="BTC", name="Bitcoin", category="crypto", currency="USD", current_price=101.2,
            chg_15m_pct=0.3, chg_30m_pct=0.5, chg_1h_pct=0.8, score_15m=5.0, score_30m=5.0, score_1h=5.0,
            short_weighted_score=5.0, short_rating="MILD LONG", context_4h_score=-3.0,
            rsi_15m=58.0, rsi_30m=56.0, rsi_1h=55.0, ema20_15m=100.5, ema20_30m=100.2, ema20_1h=100.0,
            macd_15m_state="Dương", macd_30m_state="Dương", macd_1h_state="Dương",
            atr_15m_pct=0.7, atr_1h_pct=1.4, s1_1h=99.8, r1_1h=103.0, swing_low_15m=99.9, swing_high_15m=102.5,
            short_sl_pct=2.1, short_pos_usd=2380.0, short_tp1=104.3, short_tp2=106.5, short_signal="Hồi ngắn", source_summary="Test",
        )
        deriv = CryptoDerivativesSnapshot("BTC", "OKX", 101.2, 101.3, -0.1, -0.02, -20.0, 1000.0, 1e8, 1.2, 1.25, "")
        flt = evaluate_asset_filters("BTC", tf_map, deriv, None, short_sum)
        self.assertTrue(flt.absorption_long)
        self.assertTrue(flt.block_short)
        self.assertTrue(flt.soft_sl_short)
        self.assertTrue(flt.rsi_1d_oversold)

        # BTC Spot DCA trigger at <= $40,500
        dca = evaluate_btc_spot_dca(39000.0, {"1H": {"candle_pattern": "Bullish Pinbar"}})
        self.assertTrue(dca["active"])
        self.assertTrue(dca["confirmed_reversal"])

        # Dynamic Pending Trailing when EMA7 4H shifts >= 1.5%
        proposals = evaluate_pending_trailing(
            [{"id": 7, "symbol": "NVDA", "timeframe": "4H", "direction": "Long / Limit EMA7 4H", "status": "Chờ khớp", "entry": 120.0, "sl": 114.0, "capital_usd": 2000.0}],
            {"NVDA": 127.0},
            {"NVDA": {"4H": {"ema7": 125.0}}},
        )
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["new_entry"], 125.0)

        # Risk Downscale ($100 -> $50) + Circuit Breaker (2 consecutive SL today)
        with tempfile.TemporaryDirectory() as tmp:
            st = OrdersStore(db_path=Path(tmp) / "orders.db")
            for idx in range(3):
                oid = st.create_order({"symbol": "ETH", "timeframe": "4H", "direction": "Long", "status": "Đang mở", "entry": 2000.0, "sl": 1900.0, "capital_usd": 2000.0})["id"]
                st.update_order(oid, {"status": "Cắt lỗ", "exit_price": 1900.0, "pnl_usd": -100.0})
            gov = assess_portfolio_context(st.summarize_performance(), st.list_orders(), [])
            self.assertTrue(gov.downscaled_to_50)
            self.assertEqual(gov.effective_4h_risk_usd, 50.0)
            self.assertTrue(gov.circuit_breaker_active)

            # Resetting circuit breaker clears streak while keeping safe $50 downscale
            gov_reset = assess_portfolio_context(st.summarize_performance(), st.list_orders(), [], cb_reset_at="2099-01-01 00:00:00")
            self.assertFalse(gov_reset.circuit_breaker_active)
            self.assertTrue(gov_reset.downscaled_to_50)

            # Auto Soft SL execution updates order, events, and performance
            o_soft = st.create_order({"symbol": "BTC", "timeframe": "4H", "direction": "Short", "status": "Đang mở", "entry": 47770.0, "sl": 51150.0, "capital_usd": 989.0})
            ev_soft = st.close_order_soft_sl(o_soft["id"], 49500.0, "Short Squeeze 15M")
            self.assertIsNotNone(ev_soft)
            self.assertEqual(ev_soft["event_type"], "AUTO_SOFT_SL")
            closed_soft = st.get_order(o_soft["id"])
            self.assertEqual(closed_soft["status"], "Cắt lỗ")
            self.assertLess(closed_soft["pnl_usd"], 0.0)
            self.assertIn("Phản tư:", closed_soft["note"])

            # Telegram /chienluoc command
            poller = TelegramBotPoller(
                TelegramNotifier(bot_token="", chat_id=""),
                lambda: {"updated_at_local": "2026-12-09 21:00", "bot_insight": {"governance": {"effective_4h_risk_usd": 50, "effective_short_risk_usd": 50, "circuit_breaker_active": True, "consecutive_losses_today": 3, "downscale_reason": "WinRate 0%"}, "btc_dca": dca}},
            )
            reply = poller.handle_command("/chienluoc")
            self.assertIn("CHIẾN LƯỢC BOT", reply)
            self.assertIn("$50", reply)


if __name__ == "__main__":
    unittest.main()
