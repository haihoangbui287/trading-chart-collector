import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from src.config import load_config
from src.models import ActiveOrderStatus, AssetSummary, CryptoDerivativesSnapshot, ShortTimeframeSummary
from src.telegram.bot import (
    AlertDeduplicator,
    TelegramBotPoller,
    TelegramNotifier,
    build_order_alert_keyboard,
    format_strategy_leaderboard_html,
    format_year_end_review_html,
)
from src.web.bot_strategy import (
    PORTFOLIO_ALLOCATION_10K,
    SYMBOL_STRATEGY_PROFILES,
    assess_portfolio_context,
    build_year_end_2026_review,
    compute_five_strategy_levels,
    compute_short_tf_levels,
    evaluate_asset_filters,
    evaluate_btc_spot_dca,
    evaluate_open_soft_sl,
    evaluate_open_trend_trailing,
    evaluate_pending_trailing,
    evaluate_symbol_tactic_gate,
    get_symbol_strategy_profile,
    scan_five_strategies,
)
from src.web.orders_store import CORE_FIVE_STRATEGIES, OrdersStore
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
            svc.telegram = TelegramNotifier(bot_token="", chat_id="")
            svc.live_prices["BTC"] = 48000.0
            app = create_app(service=svc, enable_background=False)
            client = TestClient(app)

            # Health & homepage
            r_home = client.get("/")
            self.assertEqual(r_home.status_code, 200)
            self.assertIn("Trading Desk 24/7", r_home.text)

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
            self.assertEqual(data["portfolio_heat"]["open_notional_usd"], 2000.0)
            self.assertEqual(data["portfolio_heat"]["total_notional_usd"], 2000.0)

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

            # Mid-trade TP1 accounting & alert suppression while waiting for TP2
            mid_perf = store.summarize_performance()
            self.assertEqual(mid_perf.closed_orders, 1)
            self.assertEqual(mid_perf.wins, 1)
            self.assertAlmostEqual(mid_perf.net_pnl_usd, 80.0, places=2)
            mid_active = store.evaluate_active({"NVDA": 136.0})
            self.assertTrue(mid_active[0].tp1_hit)
            self.assertAlmostEqual(mid_active[0].realized_partial_pnl, 80.0, places=2)
            self.assertIsNotNone(mid_active[0].unrealized_r)
            self.assertGreater(mid_active[0].unrealized_r, 1.0)
            self.assertIsNone(AlertDeduplicator.classify_order_alert(mid_active[0]))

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

            # 3. Settings persistence API (isolated from live Telegram & local disk cache)
            with patch("src.web.state.CACHE_PATH", Path(tmp) / "nonexistent_cache.json"):
                svc = MarketStateService(config=load_config(), orders_store=store, enable_background=False)
            svc.telegram = TelegramNotifier(bot_token="", chat_id="")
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
        self.assertEqual(len(syms), 61)
        for req in (
            "XAU",
            "TSM", "ASML", "AMAT", "MRVL", "ANET", "SNDK", "AAPL", "CRWD", "PANW", "VST", "CEG", "GEV", "XOM", "JPM", "GS", "V", "BRK.B", "LLY", "UNH", "WMT", "COST", "LMT", "HWM", "COIN",
            "CVX", "COP", "MPC", "MRK", "ABBV", "ISRG", "JNJ", "VRT", "ETN", "KLAC", "LRCX", "ORCL", "NFLX", "NOW", "APP", "ARM", "RTX", "CAT", "MA", "NEM",
        ):
            self.assertIn(req, syms)
            self.assertIn(req, SYMBOL_STRATEGY_PROFILES)
        self.assertEqual(syms["BRK.B"].yahoo_symbol, "BRK-B")
        self.assertEqual(syms["XAU"].category, "commodity")
        self.assertEqual(syms["XAU"].binance_futures_symbol, "XAUUSDT")
        self.assertIsNone(syms["XAU"].binance_symbol)  # no spot XAUT mixing
        self.assertIsNone(syms["XAU"].okx_spot)
        self.assertIsNone(syms["XAU"].yahoo_symbol)
        self.assertIn("XAUUSDT", syms["XAU"].name)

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

        # Risk Downscale ($100 -> $50) + Circuit Breaker (5 consecutive SL today)
        with tempfile.TemporaryDirectory() as tmp:
            st = OrdersStore(db_path=Path(tmp) / "orders.db")
            for idx in range(3):
                oid = st.create_order({"symbol": "ETH", "timeframe": "4H", "direction": "Long", "status": "Đang mở", "entry": 2000.0, "sl": 1900.0, "capital_usd": 2000.0})["id"]
                st.update_order(oid, {"status": "Cắt lỗ", "exit_price": 1900.0, "pnl_usd": -100.0})
            gov_3 = assess_portfolio_context(st.summarize_performance(), st.list_orders(), [])
            self.assertTrue(gov_3.downscaled_to_50)
            self.assertEqual(gov_3.effective_4h_risk_usd, 50.0)
            self.assertEqual(gov_3.consecutive_losses_today, 3)
            self.assertEqual(gov_3.circuit_breaker_limit, 5)
            self.assertFalse(gov_3.circuit_breaker_active)

            for idx in range(2):
                oid = st.create_order({"symbol": "ETH", "timeframe": "4H", "direction": "Long", "status": "Đang mở", "entry": 2000.0, "sl": 1900.0, "capital_usd": 2000.0})["id"]
                st.update_order(oid, {"status": "Cắt lỗ", "exit_price": 1900.0, "pnl_usd": -100.0})
            gov = assess_portfolio_context(st.summarize_performance(), st.list_orders(), [])
            self.assertEqual(gov.consecutive_losses_today, 5)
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

    def test_five_strategies_detection_and_leaderboard(self) -> None:
        # 1. Verify SL >= 1.8x ATR & TP1 = 1.0R (50%+BE) & TP2 = 2.5R
        sl_pct, sl_p, tp1, tp2, cap = compute_five_strategy_levels(100.0, True, atr_pct=2.0, risk_usd=50.0)
        self.assertAlmostEqual(sl_pct, 3.6, places=2)
        self.assertAlmostEqual(sl_p, 96.4, places=2)
        self.assertAlmostEqual(tp1, 103.6, places=2)  # exact 1.0R
        self.assertAlmostEqual(tp2, 109.0, places=2)  # exact 2.5R
        self.assertAlmostEqual(cap, round(50.0 / 0.036, 2), places=1)

        # 2. Construct synthetic setups for all 5 methods across test assets
        sfp_candles = [
            {"open": 102.0, "high": 104.0, "low": 100.0, "close": 101.5, "volume": 100.0, "rsi14": 48.0, "is_closed": True}
            for _ in range(15)
        ] + [
            {"open": 100.2, "high": 102.0, "low": 99.1, "close": 101.2, "volume": 180.0, "rsi14": 52.0, "is_closed": True}
        ]
        vcp_candles = (
            [{"open": 100.0, "high": 105.0, "low": 95.0, "close": 101.0, "volume": 100.0, "rsi14": 50.0, "is_closed": True} for _ in range(6)]
            + [{"open": 101.0, "high": 103.0, "low": 100.0, "close": 102.0, "volume": 80.0, "rsi14": 53.0, "is_closed": True} for _ in range(5)]
            + [{"open": 102.5, "high": 107.0, "low": 102.0, "close": 106.5, "volume": 220.0, "rsi14": 64.0, "is_closed": True}]
        )
        mr_candles = (
            [{"open": 100.0, "high": 101.0, "low": 96.0, "close": 97.0, "volume": 100.0, "rsi14": 21.0, "is_closed": True} for _ in range(6)]
            + [{"open": 96.5, "high": 97.5, "low": 95.0, "close": 96.2, "volume": 110.0, "rsi14": 26.0, "is_closed": True} for _ in range(6)]
        )

        def _mk_sum(sym: str, price: float, w_score: float, score_1d: float = 4.0) -> AssetSummary:
            return AssetSummary(
                symbol=sym, name=sym, category="crypto" if sym == "BTC" else "us_stock", currency="USD",
                current_price=price, change_1h_pct=0.5, change_1d_pct=1.0, score_1m=2.0, score_1w=3.0,
                score_1d=score_1d, score_4h=3.0, score_1h=2.0, weighted_score=w_score, rating_5_tier="MILD LONG",
                trigger_1h="", rsi_4h=50.0, rsi_1d=50.0, ema20_4h=price, ema50_4h=price, atr_4h_pct=2.0,
                support_near=price * 0.98, resistance_near=price * 1.02, suggested_sl_pct=3.0,
                suggested_position_usd=3333.0, tp1_price=price * 1.045, tp2_price=price * 1.075,
                alerts="", source_summary="Test",
            )

        summaries = [
            _mk_sum("ETH", 101.2, 2.0, 1.0),
            _mk_sum("NVDA", 104.5, 6.0, 5.0),
            _mk_sum("TSM", 106.5, 5.0, 4.0),
            _mk_sum("AAPL", 96.2, -2.0, -1.0),
            _mk_sum("BTC", 50000.0, -3.0, -3.0),
        ]
        tf_maps = {
            "ETH": {"4H": {"candles": sfp_candles, "atr_pct": 1.8}},
            "NVDA": {
                "1D": {"adx14": 31.0, "ma_alignment": "Bullish Stack"},
                "4H": {"adx14": 28.0, "ema20": 104.0, "ema50": 103.5, "s1": 104.2, "pivot": 105.0, "swing_high_20": 110.0, "swing_low_20": 100.0, "vol_ratio": 0.75, "atr_pct": 2.0},
            },
            "TSM": {"4H": {"candles": vcp_candles, "vol_ratio": 1.9, "bb_width_pct": 3.8, "atr_pct": 2.0}},
            "AAPL": {"4H": {"adx14": 20.0, "candles": mr_candles, "rsi14": 26.0, "pct_vs_ema20": -3.5, "bb_pct_b": 0.02, "atr_pct": 1.6}},
            "BTC": {
                "4H": {"r1": 50200.0, "swing_high_20": 50300.0, "atr_pct": 2.0},
                "1H": {"r1": 50100.0, "macd_state": "Bearish Cross (Cắt xuống)", "candle_pattern": "Bearish Pinbar", "atr_pct": 1.2},
            },
        }
        derivs = [CryptoDerivativesSnapshot("BTC", "OKX", 50000.0, 49900.0, 0.2, 0.025, 27.0, 1000.0, 5e7, 1.85, 0.85, "")]
        sigs = scan_five_strategies(summaries, derivs, tf_maps, {s.symbol: s.current_price for s in summaries}, risk_usd=50.0)
        detected_codes = {s["strategy"] for s in sigs}
        self.assertEqual(detected_codes, {"SFP", "PULLBACK", "VCP", "MEAN_REV", "ORDERFLOW"})

        # 3. Verify SQLite strategy leaderboard & best_strategy ranking + Telegram /hieusuat
        with tempfile.TemporaryDirectory() as tmp:
            st = OrdersStore(db_path=Path(tmp) / "orders.db")
            # SFP: 2 wins (100% WR)
            for _ in range(2):
                oid = st.create_order({"symbol": "ETH", "timeframe": "4H", "direction": "Long / [SFP]", "status": "Đang mở", "entry": 100.0, "sl": 96.4, "tp1": 103.6, "capital_usd": 1388.0, "strategy": "SFP"})["id"]
                st.update_order(oid, {"status": "Chốt lời", "exit_price": 107.2, "pnl_usd": 100.0})
            # VCP: 1 win, 1 loss (50% WR)
            oid_w = st.create_order({"symbol": "TSM", "timeframe": "4H", "direction": "Long / [VCP]", "status": "Đang mở", "entry": 100.0, "sl": 96.4, "capital_usd": 1388.0, "strategy": "VCP"})["id"]
            st.update_order(oid_w, {"status": "Chốt lời", "exit_price": 103.6, "pnl_usd": 50.0})
            oid_l = st.create_order({"symbol": "NVDA", "timeframe": "4H", "direction": "Long / [VCP]", "status": "Đang mở", "entry": 100.0, "sl": 96.4, "capital_usd": 1388.0, "strategy": "VCP"})["id"]
            st.update_order(oid_l, {"status": "Cắt lỗ", "exit_price": 96.4, "pnl_usd": -50.0})

            perf = st.summarize_performance()
            self.assertEqual(perf.best_strategy, "SFP")
            by_code = {r.strategy: r for r in perf.by_strategy}
            self.assertEqual(len(by_code), 7)  # All 7 optimized core strategies always represented
            self.assertAlmostEqual(by_code["SFP"].win_rate_pct, 100.0, places=1)
            self.assertAlmostEqual(by_code["VCP"].win_rate_pct, 50.0, places=1)

            # Higher net PnL ($300 @ 33.3% WR) must rank #1 above lower net PnL ($200 @ 100% WR)
            for pnl_v, st_lbl in ((340.0, "Chốt lời"), (-20.0, "Cắt lỗ"), (-20.0, "Cắt lỗ")):
                oid_t = st.create_order({"symbol": "BTC", "timeframe": "1D", "direction": "Long / [TREND_EMA_1D]", "status": "Đang mở", "entry": 100.0, "sl": 95.0, "tp1": 110.0, "capital_usd": 1000.0, "strategy": "TREND_EMA_1D"})["id"]
                st.update_order(oid_t, {"status": st_lbl, "exit_price": 110.0 if pnl_v > 0 else 95.0, "pnl_usd": pnl_v})
            perf_pnl = st.summarize_performance()
            self.assertEqual(perf_pnl.best_strategy, "TREND_EMA_1D")
            self.assertEqual(perf_pnl.by_strategy[0].strategy, "TREND_EMA_1D")

            poller = TelegramBotPoller(
                TelegramNotifier(bot_token="", chat_id=""),
                lambda: {"updated_at_local": "2026-12-10 08:50", "performance": {"closed_orders": perf.closed_orders, "wins": perf.wins, "losses": perf.losses, "win_rate_pct": perf.win_rate_pct, "net_pnl_usd": perf.net_pnl_usd, "best_strategy": perf.best_strategy, "by_strategy": [r.__dict__ for r in perf.by_strategy]}},
            )
            txt = poller.handle_command("/hieusuat")
            self.assertIn("THỐNG KÊ HIỆU SUẤT 7 PHƯƠNG THỨC", txt)
            self.assertIn("TỐT NHẤT", txt)
            self.assertIn("SFP", txt)

    def test_orders_export_restore_and_sheet_sync_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            st1 = OrdersStore(db_path=Path(tmp) / "src.db")
            st1.update_settings({"auto_five_strategies": True, "max_open_positions": 5})
            o1 = st1.create_order(
                {
                    "order_time": "2026-12-10 09:00",
                    "symbol": "GS",
                    "timeframe": "4H",
                    "direction": "Short / [PULLBACK]",
                    "status": "Đang mở",
                    "entry": 820.0,
                    "sl": 850.0,
                    "tp1": 790.0,
                    "tp2": 745.0,
                    "capital_usd": 1366.0,
                    "strategy": "PULLBACK",
                    "is_auto": True,
                }
            )
            st1.record_execution_event(o1["id"], "GS", "AUTO_SIGNAL_FIVE", 820.0, None, "Test open")
            exported = st1.export_state()
            self.assertEqual(len(exported["orders"]), 1)
            self.assertEqual(exported["orders"][0]["strategy"], "PULLBACK")
            self.assertEqual(len(exported["execution_events"]), 1)

            # Restore into a fresh empty DB (simulates Render ephemeral disk restart)
            st2 = OrdersStore(db_path=Path(tmp) / "restored.db")
            res = st2.restore_state(
                orders=exported["orders"],
                settings=exported["settings"],
                execution_events=exported["execution_events"],
                only_if_empty=True,
            )
            self.assertEqual(res["restored_orders"], 1)
            self.assertEqual(res["restored_events"], 1)
            restored_orders = st2.list_orders()
            self.assertEqual(len(restored_orders), 1)
            self.assertEqual(restored_orders[0]["id"], o1["id"])
            self.assertEqual(restored_orders[0]["strategy"], "PULLBACK")

            # only_if_empty=True must not duplicate or overwrite existing orders
            res_again = st2.restore_state(orders=exported["orders"], only_if_empty=True)
            self.assertEqual(res_again["restored_orders"], 0)

            # Test MarketStateService sync push endpoint with mocked webhook
            with patch("src.web.state.CACHE_PATH", Path(tmp) / "nonexistent_cache.json"):
                svc = MarketStateService(orders_store=st2, enable_background=False)
            svc.telegram = TelegramNotifier(bot_token="", chat_id="")
            app = create_app(service=svc, enable_background=False)
            client_http = TestClient(app)
            with patch.dict(
                "os.environ",
                {"APPS_SCRIPT_WEBHOOK_URL": "https://script.google.com/macros/s/demo/exec", "APPS_SCRIPT_SECRET": "sec"},
            ):
                with patch("src.web.state.AppsScriptWebhookClient.sync_bot_state") as mock_sync:
                    mock_sync.return_value = {"ok": True, "synced_orders": 1, "updated_tabs": ["Bot So Lenh", "Bot Hieu Suat 5 PP"]}
                    resp = client_http.post("/api/orders/sync-sheet-push")
                    self.assertEqual(resp.status_code, 200)
                    body = resp.json()
                    self.assertTrue(body["ok"])
                    self.assertEqual(body["synced_orders"], 1)
                    mock_sync.assert_called_once()

                    h = client_http.get("/api/health").json()
                    self.assertTrue(h["sheet_sync"]["configured"])
                    self.assertEqual(h["sheet_sync"]["last_synced_count"], 1)
                    self.assertNotEqual(h["sheet_sync"]["last_sync_at"], "")

    def test_soft_sl_directional_reasons_and_no_instant_fill_kill(self) -> None:
        # Lower-High resistance rejection (bearish/favorable for Short) + old 4H bull candle + mild short_score=2.0
        # MUST NOT trigger Soft SL on a Short trade, and MUST NEVER cite "Từ chối kháng cự" as a Short Soft SL reason.
        lh_highs = [1095.0, 1094.8, 1094.0, 1093.5, 1092.8, 1092.0, 1091.5, 1090.8, 1090.0, 1089.0, 1088.5, 1088.0]
        lh_candles = [{"open": h - 2.0, "high": h, "low": h - 4.0, "close": h - 2.5, "volume": 100.0, "is_closed": True} for h in lh_highs]
        tf_map = {
            "1H": {"candles": lh_candles, "close": 1085.77, "candle_pattern": "Bearish Pinbar"},
            "4H": {"vol_ratio": 0.6, "candle_pattern": "Bullish Pinbar", "macd_state": "Âm"},
            "15M": {"structure": "Sideway", "vol_ratio": 0.9, "candle_pattern": "Doji"},
            "1D": {"rsi14": 48.0, "last_closed_rsi14": 48.0},
        }
        short_s = ShortTimeframeSummary(
            symbol="COST", name="Costco", category="us_stock", currency="USD", current_price=1085.77,
            chg_15m_pct=0.1, chg_30m_pct=0.1, chg_1h_pct=-0.2, score_15m=2.0, score_30m=2.0, score_1h=2.0,
            short_weighted_score=2.0, short_rating="MILD LONG", context_4h_score=-3.0,
            rsi_15m=52.0, rsi_30m=50.0, rsi_1h=48.0, ema20_15m=1085.0, ema20_30m=1085.2, ema20_1h=1086.0,
            macd_15m_state="Dương", macd_30m_state="Dương", macd_1h_state="Âm",
            atr_15m_pct=0.4, atr_1h_pct=0.9, s1_1h=1075.0, r1_1h=1090.0, swing_low_15m=1080.0, swing_high_15m=1092.0,
            short_sl_pct=1.5, short_pos_usd=3333.0, short_tp1=1060.0, short_tp2=1045.0, short_signal="Short", source_summary="Test",
        )
        flt = evaluate_asset_filters("COST", tf_map, None, None, short_s)
        self.assertTrue(flt.rejection_short)
        self.assertFalse(flt.soft_sl_short)

        # Even if a genuine Short-threat filter triggers (e.g. 15M strong bullish impulse),
        # Soft SL must NOT fire on a just-filled order or tiny noise (-0.03R), and must ONLY cite Short-threat reasons.
        tf_map["15M"] = {"structure": "HH/HL (Cấu trúc Tăng)", "vol_ratio": 1.8, "candle_pattern": "Bull Candle"}
        short_s.short_weighted_score = 4.5
        flt2 = evaluate_asset_filters("COST", tf_map, None, None, short_s)
        self.assertTrue(flt2.soft_sl_short)
        self.assertTrue(all("Từ chối kháng cự" not in r for r in flt2.soft_sl_short_reasons))

        order_noise = ActiveOrderStatus(
            row_num=10, order_time="2026-12-10 12:52", symbol="COST", timeframe="1H", direction="Short / Bot 15p-1H",
            status="Đang mở", entry=1085.23, sl=1101.51, tp1=1060.81, tp2=1044.53, capital_usd=3071.0,
            live_price=1085.77, unrealized_pnl_usd=-1.65, unrealized_r=-0.03,
            dist_to_entry_pct=0.05, dist_to_sl_pct=1.45, dist_to_tp1_pct=2.3, dist_to_tp2_pct=3.8, alert="OK",
        )
        # Blocked by both skip_order_ids and min_adverse_r=-0.35
        self.assertEqual(evaluate_open_soft_sl([order_noise], {"COST": flt2}, skip_order_ids={10}, min_adverse_r=-0.35), [])
        self.assertEqual(evaluate_open_soft_sl([order_noise], {"COST": flt2}, min_adverse_r=-0.35), [])

        # Fires once meaningfully underwater (-0.45R) with accurate Short-threat reason
        order_deep = ActiveOrderStatus(**{**order_noise.__dict__, "live_price": 1092.55, "unrealized_pnl_usd": -22.5, "unrealized_r": -0.45})
        warns = evaluate_open_soft_sl([order_deep], {"COST": flt2}, min_adverse_r=-0.35)
        self.assertEqual(len(warns), 1)
        self.assertNotIn("Từ chối kháng cự", warns[0]["reason"])
        self.assertIn("Xung lực tăng mạnh 15M", warns[0]["reason"])

    def test_stale_data_guard_and_orderflow_extreme_trend_filter(self) -> None:
        # 1. Stale data (>30 min old) must block all auto-signals
        with tempfile.TemporaryDirectory() as tmp:
            st = OrdersStore(db_path=Path(tmp) / "stale.db")
            with patch("src.web.state.CACHE_PATH", Path(tmp) / "no_cache.json"):
                svc = MarketStateService(orders_store=st, enable_background=False)
            svc.telegram = TelegramNotifier(bot_token="", chat_id="")
            svc.updated_at_local = "2026-12-09 22:12:14"
            fresh_ok, reason = svc._is_data_fresh_for_auto_trade(max_age_min=30.0)
            self.assertFalse(fresh_ok)
            self.assertIn("cũ", reason)
            self.assertEqual(svc._evaluate_auto_signals(), [])

        # 2. Orderflow Long blocked when weighted_score <= -5.5 (STRONG SHORT), allowed at -3.0 with SL >= 2.5%
        def _mk_sol(score: float) -> AssetSummary:
            return AssetSummary(
                symbol="SOL", name="Solana", category="crypto", currency="USD", current_price=60.86,
                change_1h_pct=-0.5, change_1d_pct=-2.0, score_1m=-6.0, score_1w=-8.0, score_1d=-5.0,
                score_4h=-2.5, score_1h=-6.0, weighted_score=score, rating_5_tier="STRONG SHORT" if score <= -5.5 else "MILD SHORT",
                trigger_1h="", rsi_4h=42.0, rsi_1d=38.0, ema20_4h=61.5, ema50_4h=62.8, atr_4h_pct=2.2,
                support_near=60.5, resistance_near=62.1, suggested_sl_pct=3.0, suggested_position_usd=1666.0,
                tp1_price=58.0, tp2_price=55.0, alerts="", source_summary="Test",
            )

        tf_sol = {
            "4H": {"s1": 60.5, "swing_low_20": 60.2, "atr_pct": 2.0},
            "1H": {"s1": 60.6, "macd_state": "Bullish Cross", "candle_pattern": "Bullish Pinbar", "atr_pct": 1.1},
        }
        deriv_sol = [CryptoDerivativesSnapshot("SOL", "OKX", 60.86, 60.88, -0.06, -0.008, -8.0, 1000.0, 5e7, 0.75, 1.15, "")]

        sigs_blocked = scan_five_strategies([_mk_sol(-5.6)], deriv_sol, {"SOL": tf_sol}, {"SOL": 60.86}, risk_usd=50.0)
        self.assertEqual([s for s in sigs_blocked if s["strategy"] == "ORDERFLOW"], [])

        sigs_allowed = scan_five_strategies([_mk_sol(-3.0)], deriv_sol, {"SOL": tf_sol}, {"SOL": 60.86}, risk_usd=50.0)
        of_sigs = [s for s in sigs_allowed if s["strategy"] == "ORDERFLOW"]
        self.assertEqual(len(of_sigs), 1)
        self.assertEqual(of_sigs[0]["direction"], "Long")
        self.assertGreaterEqual(of_sigs[0]["sl_pct"], 2.5)

    def test_luxalgo_trama_and_sr_breaks_improve_five_strategies(self) -> None:
        vcp_candles = (
            [{"open": 100.0, "high": 105.0, "low": 95.0, "close": 101.0, "volume": 100.0, "rsi14": 50.0, "is_closed": True} for _ in range(6)]
            + [{"open": 101.0, "high": 103.0, "low": 100.0, "close": 102.0, "volume": 80.0, "rsi14": 53.0, "is_closed": True} for _ in range(5)]
            + [{"open": 102.5, "high": 107.0, "low": 102.0, "close": 106.5, "volume": 220.0, "rsi14": 64.0, "is_closed": True}]
        )
        sfp_candles = [
            {"open": 102.0, "high": 104.0, "low": 100.0, "close": 101.5, "volume": 100.0, "rsi14": 48.0, "is_closed": True}
            for _ in range(15)
        ] + [
            {"open": 100.2, "high": 102.0, "low": 99.1, "close": 101.2, "volume": 180.0, "rsi14": 52.0, "is_closed": True}
        ]

        tsm = AssetSummary(
            symbol="TSM", name="TSM", category="us_stock", currency="USD",
            current_price=106.5, change_1h_pct=1.0, change_1d_pct=2.0, score_1m=3.0, score_1w=4.0,
            score_1d=5.0, score_4h=4.0, score_1h=5.0, weighted_score=4.5, rating_5_tier="MILD LONG",
            trigger_1h="", rsi_4h=58.0, rsi_1d=55.0, ema20_4h=103.0, ema50_4h=101.0, atr_4h_pct=2.0,
            support_near=100.0, resistance_near=110.0, suggested_sl_pct=3.0,
            suggested_position_usd=3333.0, tp1_price=111.0, tp2_price=114.0, alerts="", source_summary="Test",
        )
        # 1. VCP blocked when S/R Break has weak volume or high ATR 1D (>5%) trap
        weak_vcp_map = {
            "1D": {"atr_pct": 5.8},
            "4H": {"candles": vcp_candles, "vol_ratio": 1.7, "bb_width_pct": 3.8, "atr_pct": 2.0, "sr_break_signal": "Break Resistance (Vol yếu)", "trama_state": "Trên TRAMA (Tăng)"},
        }
        self.assertEqual([s for s in scan_five_strategies([tsm], [], {"TSM": weak_vcp_map}, {"TSM": 106.5}) if s["strategy"] == "VCP"], [])

        # 2. VCP boosted when LuxAlgo Vol Osc confirms break
        strong_vcp_map = {
            "1D": {"atr_pct": 3.2},
            "4H": {"candles": vcp_candles, "vol_ratio": 2.1, "bb_width_pct": 3.8, "atr_pct": 2.0, "sr_break_signal": "Break Resistance (Vol Xác nhận)", "vol_osc_pct": 34.0, "trama_state": "Trên TRAMA (Tăng)"},
        }
        vcp_sigs = [s for s in scan_five_strategies([tsm], [], {"TSM": strong_vcp_map}, {"TSM": 106.5}) if s["strategy"] == "VCP"]
        self.assertEqual(len(vcp_sigs), 1)
        self.assertGreaterEqual(vcp_sigs[0]["confidence"], 86)

        # 3. PULLBACK blocked on sideways TRAMA (chop filter), allowed on rising TRAMA + S/R LuxAlgo confluence
        nvda = AssetSummary(
            symbol="NVDA", name="NVDA", category="us_stock", currency="USD",
            current_price=104.5, change_1h_pct=0.2, change_1d_pct=1.0, score_1m=4.0, score_1w=4.0,
            score_1d=4.5, score_4h=3.5, score_1h=2.0, weighted_score=4.0, rating_5_tier="MILD LONG",
            trigger_1h="", rsi_4h=54.0, rsi_1d=55.0, ema20_4h=104.0, ema50_4h=103.5, atr_4h_pct=2.0,
            support_near=103.0, resistance_near=108.0, suggested_sl_pct=3.0,
            suggested_position_usd=3333.0, tp1_price=109.0, tp2_price=112.0, alerts="", source_summary="Test",
        )
        pb_sideway = {
            "1D": {"adx14": 28.0, "ma_alignment": "Bullish Stack"},
            "4H": {"adx14": 27.0, "trama_state": "TRAMA Đi ngang (Sideway)", "ema20": 104.0, "s1": 104.2, "vol_ratio": 0.7},
        }
        self.assertEqual([s for s in scan_five_strategies([nvda], [], {"NVDA": pb_sideway}, {"NVDA": 104.5}) if s["strategy"] == "PULLBACK"], [])

        pb_trend = {
            "1D": {"adx14": 28.0, "ma_alignment": "Bullish Stack"},
            "4H": {"adx14": 27.0, "trama": 104.2, "trama_state": "Trên TRAMA (Tăng)", "sr_support": 104.3, "vol_ratio": 0.7, "atr_pct": 2.0},
        }
        pb_sigs = [s for s in scan_five_strategies([nvda], [], {"NVDA": pb_trend}, {"NVDA": 104.5}) if s["strategy"] == "PULLBACK"]
        self.assertEqual(len(pb_sigs), 1)
        self.assertIn("TRAMA(99) 4H", pb_sigs[0]["reason"])

        # 4. SFP blocked on Vol-confirmed Breakdown, boosted on Fakeout Bull Wick
        eth = AssetSummary(
            symbol="ETH", name="ETH", category="crypto", currency="USD",
            current_price=101.2, change_1h_pct=0.2, change_1d_pct=0.5, score_1m=1.0, score_1w=1.0,
            score_1d=1.0, score_4h=2.0, score_1h=2.0, weighted_score=1.5, rating_5_tier="MILD LONG",
            trigger_1h="", rsi_4h=48.0, rsi_1d=50.0, ema20_4h=101.0, ema50_4h=100.0, atr_4h_pct=1.8,
            support_near=99.0, resistance_near=105.0, suggested_sl_pct=3.0,
            suggested_position_usd=1666.0, tp1_price=105.0, tp2_price=108.0, alerts="", source_summary="Test",
        )
        sfp_trap = {"4H": {"candles": sfp_candles, "atr_pct": 1.8, "sr_break_signal": "Break Support (Vol Xác nhận)"}}
        self.assertEqual([s for s in scan_five_strategies([eth], [], {"ETH": sfp_trap}, {"ETH": 101.2}) if s["strategy"] == "SFP"], [])
        sfp_wick = {"4H": {"candles": sfp_candles, "atr_pct": 1.8, "sr_break_signal": "Fakeout Hỗ trợ (Rút chân)", "trama_state": "Trên TRAMA (Tăng)"}}
        sfp_sigs = [s for s in scan_five_strategies([eth], [], {"ETH": sfp_wick}, {"ETH": 101.2}) if s["strategy"] == "SFP"]
        self.assertEqual(len(sfp_sigs), 1)
        self.assertGreaterEqual(sfp_sigs[0]["confidence"], 88)

    def test_strict_five_methods_and_timeframe_breakdown(self) -> None:
        from dataclasses import asdict

        with tempfile.TemporaryDirectory() as tmp:
            st = OrdersStore(db_path=Path(tmp) / "strict_five.db")
            # Closed SFP trade on 15M (Short TF) -> Win
            o1 = st.create_order({"symbol": "BTC", "timeframe": "15M", "direction": "Long / [SFP]", "status": "Đang mở", "entry": 100.0, "sl": 96.0, "capital_usd": 1000.0, "strategy": "SFP"})
            st.update_order(o1["id"], {"status": "Chốt lời", "exit_price": 106.0, "pnl_usd": 60.0})
            # Closed legacy SHORT_15M_1H trade -> must NOT appear in by_strategy or best_strategy, MUST appear in by_timeframe["SHORT"]
            o2 = st.create_order({"symbol": "ETH", "timeframe": "1H (15p-30p)", "direction": "Long / Bot 15p-1H", "status": "Đang mở", "entry": 100.0, "sl": 97.0, "capital_usd": 1000.0, "strategy": "SHORT_15M_1H"})
            st.update_order(o2["id"], {"status": "Chốt lời", "exit_price": 112.0, "pnl_usd": 120.0})
            # Closed legacy MULTI_TF_4H trade on 4H -> must NOT appear in by_strategy, MUST appear in by_timeframe["4H"]
            o3 = st.create_order({"symbol": "NVDA", "timeframe": "4H", "direction": "Short", "status": "Đang mở", "entry": 120.0, "sl": 126.0, "capital_usd": 1000.0, "strategy": "MULTI_TF_4H"})
            st.update_order(o3["id"], {"status": "Cắt lỗ", "exit_price": 126.0, "pnl_usd": -50.0})
            # Open VCP trade on 1D & Pullback pending on 1W & MeanRev closed on 1M
            st.create_order({"symbol": "SOL", "timeframe": "1D", "direction": "Long / [VCP]", "status": "Đang mở", "entry": 150.0, "sl": 144.0, "capital_usd": 1000.0, "strategy": "VCP"})
            st.create_order({"symbol": "AMD", "timeframe": "1W", "direction": "Long / [PULLBACK]", "status": "Chờ khớp", "entry": 160.0, "sl": 150.0, "capital_usd": 1000.0, "strategy": "PULLBACK"})
            o6 = st.create_order({"symbol": "META", "timeframe": "1M", "direction": "Long / [MEAN_REV]", "status": "Đang mở", "entry": 500.0, "sl": 470.0, "capital_usd": 1000.0, "strategy": "MEAN_REV"})
            st.update_order(o6["id"], {"status": "Chốt lời", "exit_price": 520.0, "pnl_usd": 40.0})

            perf = st.summarize_performance()
            strat_codes = [r.strategy for r in perf.by_strategy]
            self.assertEqual(set(strat_codes), set(CORE_FIVE_STRATEGIES))
            self.assertEqual(len(strat_codes), len(CORE_FIVE_STRATEGIES))
            self.assertEqual(strat_codes[:2], ["SFP", "MEAN_REV"])
            self.assertNotIn("SHORT_15M_1H", strat_codes)
            self.assertNotIn("MULTI_TF_4H", strat_codes)
            self.assertIn(perf.best_strategy, set(CORE_FIVE_STRATEGIES))

            tf_map_rows = {r.timeframe_group: r for r in perf.by_timeframe}
            self.assertEqual(list(tf_map_rows.keys()), ["SHORT", "4H", "1D", "1W", "1M"])
            self.assertEqual(tf_map_rows["SHORT"].total_orders, 2)
            self.assertEqual(tf_map_rows["SHORT"].wins, 2)
            self.assertAlmostEqual(tf_map_rows["SHORT"].net_pnl_usd, 180.0, places=2)
            self.assertEqual(tf_map_rows["4H"].losses, 1)
            self.assertEqual(tf_map_rows["1D"].open_orders, 1)
            self.assertEqual(tf_map_rows["1W"].pending_orders, 1)
            self.assertEqual(tf_map_rows["1M"].wins, 1)

            tg_txt = format_strategy_leaderboard_html(asdict(perf), "2026-12-13 08:30")
            self.assertIn("PHÂN BỔ THEO KHUNG THỜI GIAN SỬ DỤNG", tg_txt)
            self.assertIn("Khung Ngày (1D)", tg_txt)
            self.assertIn("Khung Tuần (1W)", tg_txt)
            self.assertIn("Khung Tháng (1M)", tg_txt)

        # 5-method multi-timeframe signal detection & timeframe_note check (15M & 1W)
        sfp_candles = [
            {"open": 102.0, "high": 104.0, "low": 100.0, "close": 101.5, "volume": 100.0, "rsi14": 48.0, "is_closed": True}
            for _ in range(15)
        ] + [
            {"open": 100.2, "high": 102.0, "low": 99.1, "close": 101.2, "volume": 180.0, "rsi14": 52.0, "is_closed": True}
        ]
        btc = AssetSummary(
            symbol="BTC", name="Bitcoin", category="crypto", currency="USD",
            current_price=101.2, change_1h_pct=0.2, change_1d_pct=0.5, score_1m=1.0, score_1w=1.0,
            score_1d=1.0, score_4h=2.0, score_1h=2.0, weighted_score=1.5, rating_5_tier="MILD LONG",
            trigger_1h="", rsi_4h=48.0, rsi_1d=50.0, ema20_4h=101.0, ema50_4h=100.0, atr_4h_pct=1.8,
            support_near=99.0, resistance_near=105.0, suggested_sl_pct=3.0,
            suggested_position_usd=1666.0, tp1_price=105.0, tp2_price=108.0, alerts="", source_summary="Test",
        )
        # Optimized SFP filters out noisy 15M/1H timeframes; detects cleanly on 1W/4H/1D
        sigs_15m_sfp = [s for s in scan_five_strategies([btc], [], {"BTC": {"15M": {"candles": sfp_candles, "atr_pct": 1.2}}}, {"BTC": 101.2}) if s["strategy"] == "SFP"]
        self.assertEqual(sigs_15m_sfp, [])

        sigs_1w = [s for s in scan_five_strategies([btc], [], {"BTC": {"1W": {"candles": sfp_candles, "atr_pct": 3.5}}}, {"BTC": 101.2}) if s["strategy"] == "SFP"]
        self.assertEqual(len(sigs_1w), 1)
        self.assertEqual(sigs_1w[0]["timeframe"], "1W")
        self.assertEqual(sigs_1w[0]["timeframe_note"], "Khung Tuần (1W)")
        self.assertLessEqual(sigs_1w[0]["capital_usd"], 400.0)
        self.assertLessEqual(sigs_1w[0]["risk_usd"], 25.0)

        # New Method 6 (TREND_EMA_1D) & Method 7 (DONCHIAN_1D) + $10,000 tiered risk weights
        don_candles = [
            {"open": 100.0, "high": 105.0, "low": 95.0, "close": 102.0, "volume": 100.0, "is_closed": True}
            for _ in range(20)
        ] + [
            {"open": 104.0, "high": 108.0, "low": 103.0, "close": 107.0, "volume": 180.0, "is_closed": True}
        ]
        sol = AssetSummary(
            symbol="SOL", name="Solana", category="crypto", currency="USD",
            current_price=107.0, change_1h_pct=1.0, change_1d_pct=3.0, score_1m=4.0, score_1w=4.0,
            score_1d=5.0, score_4h=4.0, score_1h=4.0, weighted_score=4.5, rating_5_tier="MILD LONG",
            trigger_1h="", rsi_4h=60.0, rsi_1d=62.0, ema20_4h=103.0, ema50_4h=99.0, atr_4h_pct=3.0,
            support_near=100.0, resistance_near=112.0, suggested_sl_pct=4.0,
            suggested_position_usd=2500.0, tp1_price=114.0, tp2_price=120.0, alerts="", source_summary="Test",
        )
        new_tf_map = {
            "1D": {
                "ema20": 103.0,
                "ema50": 98.0,
                "adx14": 24.0,
                "pct_vs_ema20": 3.8,
                "atr_pct": 3.0,
                "trama_state": "Trên TRAMA (Tăng)",
                "sr_break_signal": "Break Resistance (Vol Xác nhận)",
                "candles": don_candles,
            }
        }
        new_sigs = {s["strategy"]: s for s in scan_five_strategies([sol], [], {"SOL": new_tf_map}, {"SOL": 107.0}, risk_usd=100.0)}
        self.assertIn("TREND_EMA_1D", new_sigs)
        self.assertIn("DONCHIAN_1D", new_sigs)
        self.assertEqual(new_sigs["TREND_EMA_1D"]["risk_usd"], 150.0)
        self.assertEqual(new_sigs["DONCHIAN_1D"]["risk_usd"], 120.0)
        self.assertLessEqual(new_sigs["TREND_EMA_1D"]["capital_usd"], 3500.0)
        self.assertEqual(new_sigs["TREND_EMA_1D"]["timeframe"], "1D")

    def test_telegram_alert_confirm_buttons_sync_web_and_sheet(self) -> None:
        # 1. AlertDeduplicator attaches inline confirmation keyboard for NEAR_SL / HIT_TP1 / HIT_ENTRY
        dedup = AlertDeduplicator(cooldown_seconds=1800.0)
        decisions = dedup.evaluate([_sample_order(row_num=23, dist_sl=0.65)], now_ts=1000.0)
        self.assertEqual(len(decisions), 1)
        self.assertIsNotNone(decisions[0].reply_markup)
        flat_cbs = [btn["callback_data"] for row in decisions[0].reply_markup["inline_keyboard"] for btn in row]
        self.assertIn("ord:close:23", flat_cbs)
        self.assertIn("ord:keep:23", flat_cbs)

        tp1_kb = build_order_alert_keyboard(15, "HIT_TP1")
        self.assertEqual(tp1_kb["inline_keyboard"][0][0]["callback_data"], "ord:tp1:15")
        self.assertEqual(tp1_kb["inline_keyboard"][0][1]["callback_data"], "ord:close:15")

        soft_kb = build_order_alert_keyboard(23, "SOFT_SL_WARNING")
        self.assertEqual(soft_kb["inline_keyboard"][0][0]["callback_data"], "ord:soft:23")

        # 2. Clicking Telegram confirm button updates order, bumps website SSE version, and pushes to Google Sheet
        with tempfile.TemporaryDirectory() as tmp:
            st = OrdersStore(db_path=Path(tmp) / "tg_confirm.db")
            o_soft = st.create_order(
                {
                    "symbol": "GOOGL",
                    "timeframe": "4H",
                    "direction": "Long / [SFP]",
                    "status": "Đang mở",
                    "entry": 268.38,
                    "sl": 260.20,
                    "tp1": 276.57,
                    "tp2": 288.85,
                    "capital_usd": 1639.0,
                    "strategy": "SFP",
                }
            )
            o_tp1 = st.create_order(
                {
                    "symbol": "NVDA",
                    "timeframe": "4H",
                    "direction": "Long / [PULLBACK]",
                    "status": "Đang mở",
                    "entry": 120.0,
                    "sl": 115.0,
                    "tp1": 125.0,
                    "tp2": 130.0,
                    "capital_usd": 2000.0,
                    "strategy": "PULLBACK",
                }
            )
            o_wait = st.create_order(
                {
                    "symbol": "BTC",
                    "timeframe": "1H",
                    "direction": "Long / [VCP]",
                    "status": "Chờ khớp",
                    "entry": 90000.0,
                    "sl": 88000.0,
                    "capital_usd": 1000.0,
                    "strategy": "VCP",
                }
            )

            with patch("src.web.state.CACHE_PATH", Path(tmp) / "nonexistent_cache.json"):
                svc = MarketStateService(config=load_config(), orders_store=st, enable_background=False)
            svc.telegram = TelegramNotifier(bot_token="tok", chat_id="12345")
            svc.bot_poller.notifier = svc.telegram
            svc.live_prices = {"GOOGL": 266.40, "NVDA": 126.0, "BTC": 90000.0}
            ver_before = svc.get_snapshot_payload()["version"]

            with patch.dict(
                "os.environ",
                {"APPS_SCRIPT_WEBHOOK_URL": "https://script.google.com/macros/s/demo/exec", "APPS_SCRIPT_SECRET": "sec"},
            ):
                with patch("src.web.state.AppsScriptWebhookClient.sync_bot_state") as mock_sync:
                    mock_sync.return_value = {"ok": True, "synced_orders": 3}

                    # Soft SL button click -> closes order, updates website & pushes Sheet
                    r_soft = svc.bot_poller.handle_callback(f"ord:soft:{o_soft['id']}")
                    self.assertTrue(r_soft["ok"])
                    self.assertTrue(r_soft["changed"])
                    self.assertTrue(r_soft["clear_buttons"])
                    self.assertIn("Đã đồng bộ ngay lên Google Sheet", r_soft["reply_html"])
                    mock_sync.assert_called_once()

                    closed_googl = st.get_order(o_soft["id"])
                    self.assertEqual(closed_googl["status"], "Cắt lỗ")
                    self.assertAlmostEqual(closed_googl["exit_price"], 266.40, places=2)
                    self.assertLess(closed_googl["pnl_usd"], 0.0)
                    self.assertGreater(svc.get_snapshot_payload()["version"], ver_before)

                    # Duplicate click on already-closed order -> rejected safely without re-closing
                    r_dup = svc.bot_poller.handle_callback(f"ord:soft:{o_soft['id']}")
                    self.assertFalse(r_dup["ok"])
                    self.assertTrue(r_dup["clear_buttons"])

                    # TP1 50% button click -> takes 50% profit + moves SL to BE + syncs Sheet
                    r_tp1 = svc.bot_poller.handle_callback(f"ord:tp1:{o_tp1['id']}")
                    self.assertTrue(r_tp1["ok"])
                    nvda_mid = st.get_order(o_tp1["id"])
                    self.assertEqual(nvda_mid["tp1_hit"], 1)
                    self.assertAlmostEqual(nvda_mid["sl"], 120.0, places=2)
                    self.assertAlmostEqual(nvda_mid["realized_partial_pnl"], 50.0, places=2)

                    # Entry confirm & keep buttons
                    r_keep = svc.bot_poller.handle_callback(f"ord:keep:{o_tp1['id']}")
                    self.assertTrue(r_keep["ok"])
                    self.assertFalse(r_keep["changed"])
                    r_fill = svc.bot_poller.handle_callback(f"ord:fill:{o_wait['id']}")
                    self.assertTrue(r_fill["ok"])
                    self.assertEqual(st.get_order(o_wait["id"])["status"], "Đang mở")

            # Verify live alert dispatcher attaches reply_markup when sending Telegram messages
            with patch.object(svc.telegram, "send_message") as mock_send:
                svc.live_prices["NVDA"] = 120.8  # near BE SL 120.0 (<1.5%)
                # Reset tp1_hit check only for NEAR_SL -> test HIT_SL / NEAR_SL on open non-tp1 order
                o_near = st.create_order(
                    {
                        "symbol": "AMD",
                        "timeframe": "4H",
                        "direction": "Long / [SFP]",
                        "status": "Đang mở",
                        "entry": 100.0,
                        "sl": 99.0,
                        "capital_usd": 1000.0,
                        "strategy": "SFP",
                    }
                )
                svc.live_prices["AMD"] = 99.5
                svc._evaluate_and_dispatch_alerts()
                self.assertGreaterEqual(mock_send.call_count, 1)
                found_kb = [
                    kw.get("reply_markup")
                    for _, kw in mock_send.call_args_list
                    if kw.get("reply_markup")
                ]
                self.assertTrue(any(f"ord:close:{o_near['id']}" in str(kb) for kb in found_kb))

    def test_simulation_backed_allocations_atr_gate_and_trend_trailing(self) -> None:
        # 1. Verify rebalanced $10k @ 2x-3x tier allocation
        self.assertEqual(PORTFOLIO_ALLOCATION_10K["avg_leverage"], "2.3x")
        self.assertEqual(PORTFOLIO_ALLOCATION_10K["max_notional_portfolio_usd"], 23400.0)
        tiers = {t["strategy"]: t for t in PORTFOLIO_ALLOCATION_10K["tiers"]}
        self.assertEqual(tiers["PULLBACK"]["pct"], 20.0)
        self.assertEqual(tiers["PULLBACK"]["risk_per_trade_usd"], 130.0)
        self.assertEqual(tiers["PULLBACK"]["max_positions"], 3)
        self.assertEqual(tiers["DONCHIAN_1D"]["pct"], 14.0)
        self.assertEqual(tiers["DONCHIAN_1D"]["risk_per_trade_usd"], 120.0)
        self.assertEqual(tiers["VCP"]["pct"], 8.0)
        self.assertEqual(tiers["VCP"]["risk_per_trade_usd"], 90.0)
        self.assertEqual(tiers["MEAN_REV"]["max_positions"], 0)
        self.assertEqual(tiers["SFP"]["max_positions"], 0)

        # 2. SFP & MEAN_REV suppressed when 1D ATR >= 4.5%, allowed when 1D omitted, and blocked in auto execution
        sfp_candles = [
            {"open": 102.0, "high": 104.0, "low": 100.0, "close": 101.5, "volume": 100.0, "rsi14": 48.0, "is_closed": True}
            for _ in range(15)
        ] + [
            {"open": 100.2, "high": 102.0, "low": 99.1, "close": 101.2, "volume": 180.0, "rsi14": 52.0, "is_closed": True}
        ]
        mr_candles = [
            {"open": 100.0, "high": 101.0, "low": 97.0, "close": 98.0, "volume": 100.0, "rsi14": 22.0, "is_closed": True}
            for _ in range(5)
        ] + [
            {"open": 98.0, "high": 99.0, "low": 96.0, "close": 96.5, "volume": 110.0, "rsi14": 27.0, "is_closed": True}
            for _ in range(5)
        ]
        eth = AssetSummary(
            symbol="ETH", name="Ethereum", category="crypto", currency="USD",
            current_price=101.2, change_1h_pct=0.2, change_1d_pct=0.5, score_1m=1.0, score_1w=1.0,
            score_1d=1.0, score_4h=2.0, score_1h=2.0, weighted_score=1.5, rating_5_tier="MILD LONG",
            trigger_1h="", rsi_4h=48.0, rsi_1d=50.0, ema20_4h=101.0, ema50_4h=100.0, atr_4h_pct=1.8,
            support_near=99.0, resistance_near=105.0, suggested_sl_pct=3.0,
            suggested_position_usd=1666.0, tp1_price=105.0, tp2_price=108.0, alerts="", source_summary="Test",
        )
        aapl = AssetSummary(
            symbol="AAPL", name="Apple", category="us_stock", currency="USD",
            current_price=96.2, change_1h_pct=-0.5, change_1d_pct=-1.0, score_1m=-1.0, score_1w=-1.0,
            score_1d=-1.0, score_4h=-1.0, score_1h=-1.0, weighted_score=-1.0, rating_5_tier="NEUTRAL",
            trigger_1h="", rsi_4h=26.0, rsi_1d=35.0, ema20_4h=99.5, ema50_4h=101.0, atr_4h_pct=1.6,
            support_near=95.0, resistance_near=100.0, suggested_sl_pct=3.0,
            suggested_position_usd=1500.0, tp1_price=99.0, tp2_price=102.0, alerts="", source_summary="Test",
        )
        high_atr_maps = {
            "ETH": {"4H": {"candles": sfp_candles, "atr_pct": 1.8}, "1D": {"atr_pct": 4.5}},
            "AAPL": {"4H": {"adx14": 20.0, "candles": mr_candles, "rsi14": 26.0, "pct_vs_ema20": -3.5, "bb_pct_b": 0.02, "atr_pct": 1.6}, "1D": {"atr_pct": 5.1}},
        }
        high_atr_sigs = scan_five_strategies([eth, aapl], [], high_atr_maps, {"ETH": 101.2, "AAPL": 96.2})
        self.assertEqual([s for s in high_atr_sigs if s["strategy"] in {"SFP", "MEAN_REV"}], [])

        no_1d_maps = {
            "ETH": {"4H": {"candles": sfp_candles, "atr_pct": 1.8}},
            "AAPL": {"4H": {"adx14": 20.0, "candles": mr_candles, "rsi14": 26.0, "pct_vs_ema20": -3.5, "bb_pct_b": 0.02, "atr_pct": 1.6}},
        }
        no_1d_sigs = scan_five_strategies([eth, aapl], [], no_1d_maps, {"ETH": 101.2, "AAPL": 96.2})
        self.assertEqual({s["strategy"] for s in no_1d_sigs}, {"SFP", "MEAN_REV"})

        with tempfile.TemporaryDirectory() as tmp:
            st = OrdersStore(db_path=Path(tmp) / "auto_block.db")
            with patch("src.web.state.CACHE_PATH", Path(tmp) / "nonexistent_cache.json"):
                svc = MarketStateService(config=load_config(), orders_store=st, enable_background=False)
            svc.summaries = [eth, aapl]
            svc.live_prices = {"ETH": 101.2, "AAPL": 96.2}
            svc.serialized_assets = no_1d_maps
            svc.updated_at_local = svc._now_local_str()
            created = svc._evaluate_auto_signals_locked()
            self.assertEqual(created, [])
            self.assertEqual(st.list_orders(), [])

        # 3. TREND_EMA_1D emits TP2 at 5.5R and DONCHIAN_1D emits TP2 at 5.0R
        don_candles = [
            {"open": 100.0, "high": 105.0, "low": 95.0, "close": 102.0, "volume": 100.0, "is_closed": True}
            for _ in range(20)
        ] + [
            {"open": 104.0, "high": 108.0, "low": 103.0, "close": 107.0, "volume": 180.0, "is_closed": True}
        ]
        sol = AssetSummary(
            symbol="SOL", name="Solana", category="crypto", currency="USD",
            current_price=107.0, change_1h_pct=1.0, change_1d_pct=3.0, score_1m=4.0, score_1w=4.0,
            score_1d=5.0, score_4h=4.0, score_1h=4.0, weighted_score=4.5, rating_5_tier="MILD LONG",
            trigger_1h="", rsi_4h=60.0, rsi_1d=62.0, ema20_4h=103.0, ema50_4h=99.0, atr_4h_pct=3.0,
            support_near=100.0, resistance_near=112.0, suggested_sl_pct=4.0,
            suggested_position_usd=2500.0, tp1_price=114.0, tp2_price=120.0, alerts="", source_summary="Test",
        )
        trend_tf = {
            "SOL": {
                "1D": {
                    "ema20": 103.0,
                    "ema50": 98.0,
                    "adx14": 24.0,
                    "pct_vs_ema20": 3.8,
                    "atr_pct": 3.0,
                    "trama_state": "Trên TRAMA (Tăng)",
                    "sr_break_signal": "Break Resistance (Vol Xác nhận)",
                    "candles": don_candles,
                }
            }
        }
        sigs_1d = {s["strategy"]: s for s in scan_five_strategies([sol], [], trend_tf, {"SOL": 107.0}, risk_usd=100.0)}
        sl_ratio_ema = sigs_1d["TREND_EMA_1D"]["sl_pct"] / 100.0
        sl_ratio_don = sigs_1d["DONCHIAN_1D"]["sl_pct"] / 100.0
        self.assertAlmostEqual(sigs_1d["TREND_EMA_1D"]["tp2"], round(107.0 * (1.0 + 5.5 * sl_ratio_ema), 2), places=2)
        self.assertAlmostEqual(sigs_1d["DONCHIAN_1D"]["tp2"], round(107.0 * (1.0 + 5.0 * sl_ratio_don), 2), places=2)

        # 4. Forward trailing SL on open TREND_EMA_1D / DONCHIAN_1D ONLY after tp1_hit=1, never backward
        with tempfile.TemporaryDirectory() as tmp:
            st = OrdersStore(db_path=Path(tmp) / "trend_trail.db")
            o_no_tp1 = st.create_order({
                "symbol": "SOL", "timeframe": "1D", "direction": "Long / [TREND_EMA_1D]",
                "status": "Đang mở", "entry": 100.0, "sl": 95.0, "tp1": 115.0, "tp2": 130.0,
                "capital_usd": 2000.0, "strategy": "TREND_EMA_1D",
            })
            o_ema = st.create_order({
                "symbol": "BTC", "timeframe": "1D", "direction": "Long / [TREND_EMA_1D]",
                "status": "Đang mở", "entry": 100.0, "sl": 95.0, "tp1": 107.5, "tp2": 127.5,
                "capital_usd": 2000.0, "strategy": "TREND_EMA_1D",
            })
            o_don_short = st.create_order({
                "symbol": "ETH", "timeframe": "1D", "direction": "Short / [DONCHIAN_1D]",
                "status": "Đang mở", "entry": 200.0, "sl": 210.0, "tp1": 185.0, "tp2": 150.0,
                "capital_usd": 2000.0, "strategy": "DONCHIAN_1D",
            })

            # Directly verify trail_open_order_sl rejects when tp1_hit=0
            self.assertIsNone(st.trail_open_order_sl(o_no_tp1["id"], 104.0, "Should reject before TP1"))

            # Trigger TP1 on BTC Long and ETH Short via live execution
            st.process_live_executions({"BTC": 108.0, "ETH": 184.0})
            self.assertEqual(st.get_order(o_ema["id"])["tp1_hit"], 1)
            self.assertEqual(st.get_order(o_don_short["id"])["tp1_hit"], 1)

            with patch("src.web.state.CACHE_PATH", Path(tmp) / "nonexistent_cache.json"):
                svc = MarketStateService(config=load_config(), orders_store=st, enable_background=False)
            svc.live_prices = {"SOL": 112.0, "BTC": 115.0, "ETH": 170.0}
            don_short_candles = [
                {"open": 192.0, "high": 195.0 - i * 0.2, "low": 180.0, "close": 188.0, "volume": 100.0, "is_closed": True}
                for i in range(11)
            ]
            svc.serialized_assets = {
                "SOL": {"1D": {"ema20": 106.0}},
                "BTC": {"1D": {"ema20": 106.0}},
                "ETH": {"1D": {"candles": don_short_candles}},
            }
            ver_before = svc.get_snapshot_payload()["version"]
            evs = svc._process_auto_trades()
            trail_evs = [e for e in evs if e.get("event_type") == "AUTO_TRAIL_TREND_SL"]
            self.assertEqual(len(trail_evs), 2)
            self.assertEqual(st.get_order(o_no_tp1["id"])["sl"], 95.0)
            expected_btc_sl = round(106.0 * 0.996, 2)
            expected_eth_sl = round(195.0 * 1.002, 2)
            self.assertAlmostEqual(st.get_order(o_ema["id"])["sl"], expected_btc_sl, places=2)
            self.assertAlmostEqual(st.get_order(o_don_short["id"])["sl"], expected_eth_sl, places=2)
            self.assertGreater(svc.get_snapshot_payload()["version"], ver_before)

            # Backward SL move must be ignored by both evaluator and store
            svc.serialized_assets["BTC"]["1D"]["ema20"] = 102.0
            svc.serialized_assets["ETH"]["1D"]["candles"] = [
                {"open": 196.0, "high": 205.0, "low": 185.0, "close": 190.0, "volume": 100.0, "is_closed": True}
                for _ in range(11)
            ]
            self.assertEqual(evaluate_open_trend_trailing(st.list_orders(), svc.live_prices, svc.serialized_assets), [])
            self.assertIsNone(st.trail_open_order_sl(o_ema["id"], 101.0, "Backward Long SL"))
            self.assertIsNone(st.trail_open_order_sl(o_don_short["id"], 198.0, "Backward Short SL"))
            self.assertAlmostEqual(st.get_order(o_ema["id"])["sl"], expected_btc_sl, places=2)
            self.assertAlmostEqual(st.get_order(o_don_short["id"])["sl"], expected_eth_sl, places=2)

    def test_per_symbol_strategy_profiles_and_tactic_gates(self) -> None:
        self.assertIn("BTC", SYMBOL_STRATEGY_PROFILES)
        self.assertIn("XAU", SYMBOL_STRATEGY_PROFILES)
        self.assertIn("BRK.B", SYMBOL_STRATEGY_PROFILES)
        self.assertIn("NVDA", SYMBOL_STRATEGY_PROFILES)
        self.assertIn("FPT", SYMBOL_STRATEGY_PROFILES)

        # Gold (XAU / commodity) supports TREND_EMA_1D + PULLBACK with 100L/50S asymmetric scaling (DONCHIAN blocked by backtest)
        xau_prof = get_symbol_strategy_profile("XAU", "commodity")
        self.assertIn("TREND_EMA_1D", xau_prof["preferred"])
        self.assertIn("PULLBACK", xau_prof["preferred"])
        self.assertIn("DONCHIAN_1D", xau_prof["blocked"])
        self.assertFalse(xau_prof.get("block_short"))
        self.assertEqual(xau_prof.get("asymmetric_short_scale"), 0.5)
        self.assertEqual(get_symbol_strategy_profile("UNKNOWN_COMMODITY", "commodity")["preferred"], xau_prof["preferred"])

        # Backtest-calibrated US stocks: proven Short-alpha tickers unlock 50% Short, bull compounders stay No-Short
        for hi_sym in ("VRT", "ORCL", "APP", "ARM", "CAT", "ISRG", "ETN", "SNDK", "NVDA"):
            hp = get_symbol_strategy_profile(hi_sym, "us_stock")
            self.assertFalse(hp.get("block_short"), f"{hi_sym} should unlock Short")
            self.assertEqual(hp.get("asymmetric_short_scale"), 0.5)
            self.assertTrue(
                "TREND_EMA_1D" in hp.get("blocked", ()) or "TREND_EMA_1D" in hp.get("block_short_strategies", ()),
                f"{hi_sym} must block TREND_EMA_1D Short",
            )
        for def_sym in ("CVX", "COP", "MPC", "MRK", "ABBV", "JNJ", "NFLX", "NOW", "RTX", "MA", "NEM", "KLAC", "LRCX", "MU", "AMD"):
            dp = get_symbol_strategy_profile(def_sym, "us_stock")
            self.assertTrue(dp.get("block_short"), f"{def_sym} should stay No-Short")

        def _mk_asset(sym: str, cat: str, price: float, w_score: float, score_1d: float = 4.0) -> AssetSummary:
            return AssetSummary(
                symbol=sym, name=sym, category=cat, currency="USD",
                current_price=price, change_1h_pct=0.5, change_1d_pct=1.0, score_1m=2.0, score_1w=3.0,
                score_1d=score_1d, score_4h=3.0, score_1h=2.0, weighted_score=w_score, rating_5_tier="MILD LONG",
                trigger_1h="", rsi_4h=50.0, rsi_1d=50.0, ema20_4h=price, ema50_4h=price, atr_4h_pct=2.0,
                support_near=price * 0.98, resistance_near=price * 1.02, suggested_sl_pct=3.0,
                suggested_position_usd=2000.0, tp1_price=price * 1.045, tp2_price=price * 1.075,
                alerts="", source_summary="Test",
            )

        don_candles = [
            {"open": 100.0, "high": 105.0, "low": 95.0, "close": 102.0, "volume": 100.0, "is_closed": True}
            for _ in range(20)
        ] + [
            {"open": 104.0, "high": 108.0, "low": 103.0, "close": 107.0, "volume": 180.0, "is_closed": True}
        ]
        vcp_candles = (
            [{"open": 100.0, "high": 105.0, "low": 95.0, "close": 101.0, "volume": 100.0, "rsi14": 50.0, "is_closed": True} for _ in range(6)]
            + [{"open": 101.0, "high": 103.0, "low": 100.0, "close": 102.0, "volume": 80.0, "rsi14": 53.0, "is_closed": True} for _ in range(5)]
            + [{"open": 102.5, "high": 107.0, "low": 102.0, "close": 106.5, "volume": 220.0, "rsi14": 64.0, "is_closed": True}]
        )

        # 1. BTC allows DONCHIAN_1D and blocks PULLBACK; BNB blocks PULLBACK & VCP
        btc = _mk_asset("BTC", "crypto", 107.0, 5.0, 5.0)
        btc_map = {
            "1D": {"ema20": 103.0, "ema50": 98.0, "adx14": 28.0, "pct_vs_ema20": 3.8, "atr_pct": 3.0, "ma_alignment": "Bullish Stack", "candles": don_candles},
            "4H": {"adx14": 27.0, "ema20": 106.5, "ema50": 104.0, "s1": 106.6, "vol_ratio": 0.7, "atr_pct": 2.0, "trama_state": "Trên TRAMA (Tăng)"},
        }
        btc_sigs = {s["strategy"]: s for s in scan_five_strategies([btc], [], {"BTC": btc_map}, {"BTC": 107.0})}
        self.assertIn("DONCHIAN_1D", btc_sigs)
        self.assertNotIn("PULLBACK", btc_sigs)
        self.assertGreaterEqual(btc_sigs["DONCHIAN_1D"]["confidence"], 85)

        bnb = _mk_asset("BNB", "crypto", 106.5, 5.0, 5.0)
        bnb_map = {
            "1D": {"ema20": 103.0, "ema50": 98.0, "adx14": 28.0, "pct_vs_ema20": 3.4, "atr_pct": 2.5, "ma_alignment": "Bullish Stack"},
            "4H": {"adx14": 27.0, "ema20": 106.2, "ema50": 104.0, "s1": 106.3, "vol_ratio": 1.9, "bb_width_pct": 3.8, "atr_pct": 2.0, "candles": vcp_candles},
        }
        bnb_sigs = {s["strategy"]: s for s in scan_five_strategies([bnb], [], {"BNB": bnb_map}, {"BNB": 106.5})}
        self.assertIn("TREND_EMA_1D", bnb_sigs)
        self.assertNotIn("PULLBACK", bnb_sigs)
        self.assertNotIn("VCP", bnb_sigs)

        # 2. ETH boosts TREND_EMA_1D; SOL boosts PULLBACK & blocks chasing Short when RSI 1D <= 33
        eth = _mk_asset("ETH", "crypto", 106.0, 5.0, 5.0)
        eth_map = {"1D": {"ema20": 103.0, "ema50": 99.0, "adx14": 22.0, "pct_vs_ema20": 2.9, "atr_pct": 3.0}}
        eth_sigs = {s["strategy"]: s for s in scan_five_strategies([eth], [], {"ETH": eth_map}, {"ETH": 106.0})}
        self.assertIn("TREND_EMA_1D", eth_sigs)
        self.assertEqual(eth_sigs["TREND_EMA_1D"]["confidence"], 89)  # 85 base + 4 preferred boost

        sol = _mk_asset("SOL", "crypto", 107.0, 5.0, 5.0)
        sol_map = {
            "1D": {"ema20": 103.0, "ema50": 98.0, "adx14": 30.0, "pct_vs_ema20": 3.8, "atr_pct": 3.0, "ma_alignment": "Bullish Stack", "rsi14": 55.0, "candles": don_candles},
            "4H": {"adx14": 27.0, "ema20": 104.2, "ema50": 102.0, "s1": 104.3, "vol_ratio": 0.7, "atr_pct": 2.0},
        }
        sol_sigs = {s["strategy"]: s for s in scan_five_strategies([sol], [], {"SOL": sol_map}, {"SOL": 107.0})}
        self.assertIn("DONCHIAN_1D", sol_sigs)
        self.assertNotIn("PULLBACK", sol_sigs)
        self.assertEqual(sol_sigs["DONCHIAN_1D"]["tactic_preferred"][0], "DONCHIAN_1D")
        sol_short_ok, sol_short_msg = evaluate_symbol_tactic_gate(
            {"symbol": "SOL", "strategy": "TREND_EMA_1D", "direction": "Short", "timeframe": "1D", "entry": 90.0},
            {"1D": {"rsi14": 33.0}},
            category="crypto",
        )
        self.assertFalse(sol_short_ok)
        self.assertIn("RSI 1D=33.0", sol_short_msg)

        # 3. Cash-Cow / Defensive US Stocks: block TREND_EMA_1D & block ALL Short signals while allowing Long PULLBACK
        for sym in ("AVGO", "MSFT", "JPM", "BRK.B"):
            ok_trend_long, msg_trend = evaluate_symbol_tactic_gate(
                {"symbol": sym, "strategy": "TREND_EMA_1D", "direction": "Long", "timeframe": "1D", "entry": 100.0},
                {"1D": {"ema50": 95.0, "rsi14": 55.0}},
                category="us_stock",
            )
            self.assertFalse(ok_trend_long)
            self.assertIn("TREND_EMA_1D", msg_trend)
            ok_pb_short, msg_short = evaluate_symbol_tactic_gate(
                {"symbol": sym, "strategy": "PULLBACK", "direction": "Short", "timeframe": "4H", "entry": 100.0},
                {"1D": {"ema50": 110.0, "rsi14": 45.0}},
                category="us_stock",
            )
            self.assertFalse(ok_pb_short)
            self.assertIn("Cấm Short", msg_short)
            ok_pb_long, _ = evaluate_symbol_tactic_gate(
                {"symbol": sym, "strategy": "PULLBACK", "direction": "Long", "timeframe": "4H", "entry": 100.0},
                {"1D": {"ema50": 95.0, "rsi14": 50.0}},
                category="us_stock",
            )
            self.assertTrue(ok_pb_long)

        # 4. High-Risk AI US Stocks (ANT, NVDA, ORCL): Short UNLOCKED when RSI 1D > 35/36, blocked if oversold or TREND_EMA_1D Short
        for sym, ok_rsi, low_rsi in (("ANT", 68.0, 35.0), ("NVDA", 46.0, 30.0), ("ORCL", 45.0, 34.0)):
            ok_hr_short, _ = evaluate_symbol_tactic_gate(
                {"symbol": sym, "strategy": "PULLBACK", "direction": "Short", "timeframe": "4H", "entry": 100.0},
                {"1D": {"ema50": 110.0, "rsi14": ok_rsi}},
                category="us_stock",
            )
            self.assertTrue(ok_hr_short)
            ok_hr_low, msg_low = evaluate_symbol_tactic_gate(
                {"symbol": sym, "strategy": "PULLBACK", "direction": "Short", "timeframe": "4H", "entry": 100.0},
                {"1D": {"ema50": 110.0, "rsi14": low_rsi}},
                category="us_stock",
            )
            self.assertFalse(ok_hr_low)
            self.assertIn("RSI 1D=", msg_low)
            ok_hr_ema, _ = evaluate_symbol_tactic_gate(
                {"symbol": sym, "strategy": "TREND_EMA_1D", "direction": "Short", "timeframe": "1D", "entry": 100.0},
                {"1D": {"ema50": 110.0, "rsi14": ok_rsi}},
                category="us_stock",
            )
            self.assertFalse(ok_hr_ema)

        # 5. us_stock blocks VCP on "1D" while TSM 4H VCP still passes
        vcp_1d_ok, vcp_1d_msg = evaluate_symbol_tactic_gate(
            {"symbol": "TSM", "strategy": "VCP", "direction": "Long", "timeframe": "1D", "entry": 180.0},
            {"1D": {"atr_pct": 2.5}},
            category="us_stock",
        )
        self.assertFalse(vcp_1d_ok)
        self.assertIn("VCP 1D", vcp_1d_msg)
        tsm = _mk_asset("TSM", "us_stock", 106.5, 5.0, 5.0)
        tsm_map = {
            "1D": {"atr_pct": 2.5},
            "4H": {"candles": vcp_candles, "vol_ratio": 2.0, "bb_width_pct": 3.8, "atr_pct": 2.0},
        }
        tsm_sigs = [s for s in scan_five_strategies([tsm], [], {"TSM": tsm_map}, {"TSM": 106.5}) if s["strategy"] == "VCP"]
        self.assertEqual(len(tsm_sigs), 1)
        self.assertEqual(tsm_sigs[0]["timeframe"], "4H")

    def test_year_end_2026_review_api_telegram_and_auto_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            st = OrdersStore(db_path=Path(tmp) / "yearend.db")
            o1 = st.create_order({
                "symbol": "BTC", "timeframe": "1D", "direction": "Long / [DONCHIAN_1D]",
                "status": "Đang mở", "entry": 90000.0, "sl": 86000.0, "capital_usd": 2500.0, "strategy": "DONCHIAN_1D",
            })
            st.update_order(o1["id"], {"status": "Chốt lời", "exit_price": 99000.0, "pnl_usd": 250.0})
            o2 = st.create_order({
                "symbol": "ETH", "timeframe": "1D", "direction": "Long / [TREND_EMA_1D]",
                "status": "Đang mở", "entry": 3000.0, "sl": 2850.0, "capital_usd": 2000.0, "strategy": "TREND_EMA_1D",
            })
            st.update_order(o2["id"], {"status": "Chốt lời", "exit_price": 3300.0, "pnl_usd": 200.0})
            o3 = st.create_order({
                "symbol": "NVDA", "timeframe": "4H", "direction": "Short / [PULLBACK]",
                "status": "Đang mở", "entry": 140.0, "sl": 147.0, "capital_usd": 1500.0, "strategy": "PULLBACK",
            })
            st.update_order(o3["id"], {"status": "Cắt lỗ", "exit_price": 147.0, "pnl_usd": -75.0})

            with patch("src.web.state.CACHE_PATH", Path(tmp) / "nonexistent_cache.json"):
                svc = MarketStateService(config=load_config(), orders_store=st, enable_background=False)
            svc.telegram = MagicMock(spec=TelegramNotifier)
            svc.telegram.is_configured = True
            svc.summaries = [
                AssetSummary(
                    symbol="BTC", name="Bitcoin", category="crypto", currency="USD",
                    current_price=95000.0, change_1h_pct=0.2, change_1d_pct=-1.0, score_1m=1.0, score_1w=0.0,
                    score_1d=-3.0, score_4h=-2.0, score_1h=-1.0, weighted_score=-2.0, rating_5_tier="MILD SHORT",
                    trigger_1h="", rsi_4h=42.0, rsi_1d=40.0, ema20_4h=96000.0, ema50_4h=97000.0, atr_4h_pct=3.5,
                    support_near=92000.0, resistance_near=98000.0, suggested_sl_pct=4.0,
                    suggested_position_usd=2500.0, tp1_price=90000.0, tp2_price=85000.0, alerts="", source_summary="Test",
                ),
                AssetSummary(
                    symbol="ETH", name="Ethereum", category="crypto", currency="USD",
                    current_price=3200.0, change_1h_pct=0.1, change_1d_pct=-0.5, score_1m=1.0, score_1w=0.0,
                    score_1d=-2.5, score_4h=-1.5, score_1h=-1.0, weighted_score=-1.8, rating_5_tier="MILD SHORT",
                    trigger_1h="", rsi_4h=44.0, rsi_1d=42.0, ema20_4h=3250.0, ema50_4h=3300.0, atr_4h_pct=3.8,
                    support_near=3050.0, resistance_near=3350.0, suggested_sl_pct=4.0,
                    suggested_position_usd=2000.0, tp1_price=3000.0, tp2_price=2800.0, alerts="", source_summary="Test",
                ),
            ]
            svc.macro_snapshots = {
                "SP500": {"1D": {"tf_score": 4.0, "atr_pct": 1.1, "ma_alignment": "Bullish Stack"}},
                "NASDAQ": {"1D": {"tf_score": 3.5, "atr_pct": 1.3, "ma_alignment": "Bullish Stack"}},
            }

            review = build_year_end_2026_review(
                st.summarize_performance(),
                st.list_orders(),
                svc.summaries,
                svc.macro_snapshots,
            )
            self.assertEqual(review["kpi"]["closed_orders"], 3)
            self.assertAlmostEqual(review["kpi"]["net_pnl_usd"], 375.0, places=2)
            self.assertEqual(review["top_winners"][0]["symbol"], "BTC")
            self.assertEqual(review["top_losers"][0]["symbol"], "NVDA")
            self.assertTrue(review["regime_2027"]["outlook_title"])
            self.assertTrue(review["regime_2027"]["recommended_strategies"])

            # /tongket command & /api/review-2026 endpoint
            html_rev = format_year_end_review_html(review)
            self.assertIn("TỔNG KẾT GIAO DỊCH NĂM 2026", html_rev)
            self.assertIn("BTC", html_rev)
            poller = TelegramBotPoller(TelegramNotifier(bot_token="", chat_id=""), svc.get_bot_state)
            self.assertIn("TỔNG KẾT GIAO DỊCH NĂM 2026", poller.handle_command("/tongket"))
            self.assertIn("/tongket", poller.handle_command("/help"))

            app = create_app(service=svc, enable_background=False)
            client = TestClient(app)
            r_rev = client.get("/api/review-2026")
            self.assertEqual(r_rev.status_code, 200)
            self.assertEqual(r_rev.json()["kpi"]["closed_orders"], 3)

            # Auto-dispatch gate: does not fire before 2026-12-31 23:55; fires once at/after cutoff
            tz = ZoneInfo("Asia/Bangkok")
            self.assertFalse(svc.maybe_dispatch_yearend_2026_review(datetime(2026, 12, 31, 23, 54, tzinfo=tz)))
            svc.telegram.send_message.assert_not_called()
            self.assertEqual(st.get_settings()["yearend_2026_sent"], "")

            self.assertTrue(svc.maybe_dispatch_yearend_2026_review(datetime(2026, 12, 31, 23, 55, tzinfo=tz)))
            svc.telegram.send_message.assert_called_once()
            sent_ts = st.get_settings()["yearend_2026_sent"]
            self.assertTrue(sent_ts.startswith("2026-12-31 23:55"))

            # Subsequent calls must NOT resend
            self.assertFalse(svc.maybe_dispatch_yearend_2026_review(datetime(2027, 1, 1, 0, 5, tzinfo=tz)))
            svc.telegram.send_message.assert_called_once()

            # Verify yearend_2026_sent survives export/restore
            exported = st.export_state()
            self.assertEqual(exported["settings"]["yearend_2026_sent"], sent_ts)
            st_restored = OrdersStore(db_path=Path(tmp) / "restored.db")
            st_restored.restore_state(exported["orders"], settings=exported["settings"], only_if_empty=True)
            self.assertEqual(st_restored.get_settings()["yearend_2026_sent"], sent_ts)

    def test_trend_ema_60_core_and_40_candle_cluster_scale_in(self) -> None:
        from src.web.bot_strategy import (
            detect_1d_marubozu_booster,
            detect_4h_booster_cluster,
            evaluate_trend_ema_scale_in,
        )

        # (a) 1D Marubozu Vol > 1.3x detector (Bull & Bear)
        base_1d = [
            {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.2, "volume": 100.0, "is_closed": True}
            for _ in range(15)
        ]
        maru_bull_1d = {
            "close": 110.0,
            "candles": base_1d + [{"open": 100.2, "high": 110.1, "low": 100.0, "close": 109.9, "volume": 160.0, "is_closed": True}],
        }
        res_bull = detect_1d_marubozu_booster(maru_bull_1d, is_long=True)
        self.assertIsNotNone(res_bull)
        self.assertEqual(res_bull["code"], "MARUBOZU_1D_VOL13")
        self.assertGreater(res_bull["vol_ratio"], 1.3)
        self.assertIsNone(detect_1d_marubozu_booster(maru_bull_1d, is_long=False))

        maru_low_vol = {
            "close": 110.0,
            "candles": base_1d + [{"open": 100.2, "high": 110.1, "low": 100.0, "close": 109.9, "volume": 110.0, "is_closed": True}],
        }
        self.assertIsNone(detect_1d_marubozu_booster(maru_low_vol, is_long=True))

        # (b1) 4H Bullish SFP for Long
        candles_4h_sfp = [
            {"open": 101.0, "high": 102.0, "low": 100.0, "close": 101.2, "volume": 50.0, "is_closed": True}
            for _ in range(14)
        ] + [
            {"open": 100.4, "high": 101.6, "low": 98.8, "close": 101.4, "volume": 80.0, "is_closed": True}
        ]
        sfp_res = detect_4h_booster_cluster({"candles": candles_4h_sfp}, is_long=True)
        self.assertIsNotNone(sfp_res)
        self.assertEqual(sfp_res["code"], "BULLISH_SFP_4H")
        self.assertIsNone(detect_4h_booster_cluster({"candles": candles_4h_sfp}, is_long=False))

        # (b2) 4H Shooting Star for Short
        candles_4h_star = [
            {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 50.0, "is_closed": True}
            for _ in range(10)
        ] + [
            {"open": 100.5, "high": 106.0, "low": 99.8, "close": 100.0, "volume": 80.0, "is_closed": True}
        ]
        star_res = detect_4h_booster_cluster({"candles": candles_4h_star}, is_long=False)
        self.assertIsNotNone(star_res)
        self.assertEqual(star_res["code"], "SHOOTING_STAR_4H")
        self.assertIsNone(detect_4h_booster_cluster({"candles": candles_4h_star}, is_long=True))

        # End-to-end 60% Core auto-open -> 40% Booster scale-in in MarketStateService
        with tempfile.TemporaryDirectory() as tmp:
            st = OrdersStore(db_path=Path(tmp) / "scale.db")
            st.update_settings({"auto_five_strategies": True})
            with patch("src.web.state.CACHE_PATH", Path(tmp) / "none.json"):
                svc = MarketStateService(config=load_config(), orders_store=st, enable_background=False)
            svc.telegram = MagicMock(spec=TelegramNotifier)
            svc.telegram.is_configured = True
            svc.updated_at_local = datetime.now(ZoneInfo(svc.config.timezone)).strftime("%Y-%m-%d %H:%M:%S")

            # Seed an open 60% Core TREND_EMA_1D Short order (e.g., $2100 = 60% of $3500 max cap)
            core_order = st.create_order(
                {
                    "symbol": "BTC",
                    "timeframe": "1D",
                    "direction": "Short / [TREND_EMA_1D · 60% Core]",
                    "status": "Đang mở",
                    "entry": 95000.0,
                    "sl": 99000.0,
                    "tp1": 89000.0,
                    "tp2": 73000.0,
                    "capital_usd": 2100.0,
                    "note": "[TREND_EMA_1D | CORE_60] Bearish EMA20/50",
                    "is_auto": True,
                    "strategy": "TREND_EMA_1D",
                }
            )
            svc.live_prices = {"BTC": 94800.0}
            svc.asset_snapshots = {
                "BTC": {
                    "1D": {"candles": base_1d},  # No Marubozu yet
                    "4H": {"candles": candles_4h_star},  # 4H Shooting Star triggers condition (b)!
                }
            }
            events = svc._process_auto_trades()
            scale_events = [e for e in events if e.get("event_type") == "AUTO_SCALE_IN_40"]
            self.assertEqual(len(scale_events), 1)
            all_orders = st.list_orders()
            self.assertEqual(len(all_orders), 2)
            booster_orders = [o for o in all_orders if "BOOSTER_40" in (o.get("note") or "")]
            self.assertEqual(len(booster_orders), 1)
            self.assertAlmostEqual(float(booster_orders[0]["capital_usd"]), 1400.0, places=2)
            self.assertIn("40% Booster", booster_orders[0]["direction"])

            # Idempotent: calling _process_auto_trades again must NOT duplicate BOOSTER_40
            events2 = svc._process_auto_trades()
            self.assertEqual([e for e in events2 if e.get("event_type") == "AUTO_SCALE_IN_40"], [])
            self.assertEqual(len(st.list_orders()), 2)
            self.assertIsNotNone(core_order["id"])

    def test_2017_2026_calibration_crypto_asym_and_us_dca(self) -> None:
        from src.models import TradingPerformanceSummary
        from src.telegram.bot import format_bot_insight_html
        from src.web.bot_strategy import build_bot_insight, evaluate_us_stock_dca_zones

        def _mk(sym: str, cat: str, price: float, w_score: float, score_1d: float) -> AssetSummary:
            return AssetSummary(
                symbol=sym, name=sym, category=cat, currency="USD",
                current_price=price, change_1h_pct=0.0, change_1d_pct=-1.0, score_1m=1.0, score_1w=0.0,
                score_1d=score_1d, score_4h=w_score, score_1h=w_score, weighted_score=w_score, rating_5_tier="MILD SHORT" if w_score < 0 else "MILD LONG",
                trigger_1h="", rsi_4h=45.0, rsi_1d=45.0, ema20_4h=price, ema50_4h=price, atr_4h_pct=2.5,
                support_near=price * 0.96, resistance_near=price * 1.04, suggested_sl_pct=4.0,
                suggested_position_usd=2000.0, tp1_price=price * 1.05, tp2_price=price * 1.1,
                alerts="", source_summary="Test",
            )

        # 1. Crypto Short TREND_EMA_1D uses Asymmetric 100L/50S (Risk $75 vs Long $150, Max Notional $1,750 vs $3,500)
        eth_short = _mk("ETH", "crypto", 94.0, -5.0, -5.0)
        eth_long = _mk("ETH", "crypto", 106.0, 5.0, 5.0)
        eth_short_map = {
            "1D": {"ema20": 98.0, "ema50": 103.0, "adx14": 26.0, "pct_vs_ema20": -4.0, "atr_pct": 3.0, "rsi14": 42.0, "trama_state": "Dưới TRAMA (Giảm)"},
        }
        eth_long_map = {
            "1D": {"ema20": 102.0, "ema50": 97.0, "adx14": 26.0, "pct_vs_ema20": 3.8, "atr_pct": 3.0, "rsi14": 58.0, "trama_state": "Trên TRAMA (Tăng)"},
        }
        sigs_short = {s["strategy"]: s for s in scan_five_strategies([eth_short], [], {"ETH": eth_short_map}, {"ETH": 94.0}, risk_usd=100.0)}
        sigs_long = {s["strategy"]: s for s in scan_five_strategies([eth_long], [], {"ETH": eth_long_map}, {"ETH": 106.0}, risk_usd=100.0)}
        self.assertIn("TREND_EMA_1D", sigs_short)
        self.assertIn("TREND_EMA_1D", sigs_long)
        self.assertEqual(sigs_long["TREND_EMA_1D"]["risk_usd"], 150.0)
        self.assertEqual(sigs_short["TREND_EMA_1D"]["risk_usd"], 75.0)
        self.assertLessEqual(sigs_short["TREND_EMA_1D"]["capital_usd"], 1750.0)
        self.assertIn("Asym 100L/50S", sigs_short["TREND_EMA_1D"]["regime"])

        # 2. Cash-Cow US Stocks (MSFT, AVGO) never emit TREND_EMA_1D or Short; High-Risk AI (ANT) emits Short at 50% size
        msft_bear = _mk("MSFT", "us_stock", 94.0, -8.0, -8.0)
        msft_map = {
            "1D": {"ema20": 98.0, "ema50": 103.0, "adx14": 28.0, "pct_vs_ema20": -4.0, "atr_pct": 3.0, "rsi14": 42.0, "trama_state": "Dưới TRAMA (Giảm)",
                   "candles": [{"open": 125.0, "high": 125.0, "low": 93.0, "close": 94.0, "is_closed": True}]},
            "4H": {"adx14": 28.0, "ema20": 94.2, "ema50": 97.0, "r1": 94.3, "vol_ratio": 0.7, "atr_pct": 2.5, "trama_state": "Dưới TRAMA (Giảm)"},
        }
        avgo_dca = _mk("AVGO", "us_stock", 156.0, -3.0, -3.0)
        avgo_map = {
            "1W": {"candles": [{"open": 195.0, "high": 200.0, "low": 155.0, "close": 160.0, "is_closed": True}]},
            "1D": {"rsi14": 35.0, "candle_pattern": "Pinbar Bull (Rút chân)", "candles": [{"open": 155.0, "high": 158.0, "low": 152.0, "close": 156.0, "is_closed": True}]},
        }
        msft_sigs = scan_five_strategies([msft_bear, avgo_dca], [], {"MSFT": msft_map, "AVGO": avgo_map}, {"MSFT": 94.0, "AVGO": 156.0})
        self.assertEqual(msft_sigs, [])

        # High-Risk AI stock ANT unlocks ultra-cautious Short at 40% size when RSI 1D > 38 (no TREND_EMA_1D)
        ant_bear = _mk("ANT", "us_stock", 130.0, -5.0, -4.0)
        ant_map = {
            "1D": {"ema20": 136.0, "ema50": 142.0, "adx14": 28.0, "pct_vs_ema20": -4.4, "atr_pct": 4.0, "rsi14": 52.0, "ma_alignment": "Bearish Stack", "trama_state": "Dưới TRAMA (Giảm)"},
            "4H": {"adx14": 30.0, "ema20": 130.4, "ema50": 135.0, "r1": 130.6, "vol_ratio": 0.7, "atr_pct": 3.5, "trama_state": "Dưới TRAMA (Giảm)"},
        }
        ant_sigs = {s["strategy"]: s for s in scan_five_strategies([ant_bear], [], {"ANT": ant_map}, {"ANT": 130.0}, risk_usd=100.0)}
        self.assertNotIn("TREND_EMA_1D", ant_sigs)
        self.assertIn("PULLBACK", ant_sigs)
        self.assertEqual(ant_sigs["PULLBACK"]["direction"], "Short")
        self.assertEqual(ant_sigs["PULLBACK"]["asym_scale"], 0.4)
        self.assertLessEqual(ant_sigs["PULLBACK"]["risk_usd"], 55.0)
        self.assertIn("Short thận trọng 40%", ant_sigs["PULLBACK"]["reason"])

        # 3. US Stock DCA scanner detects -15%..-30% discount from 52W/cycle peak & skips Short MSFT in primary_call
        dca_scan = evaluate_us_stock_dca_zones(
            [msft_bear, avgo_dca],
            {"MSFT": msft_map, "AVGO": avgo_map},
            {"MSFT": 94.0, "AVGO": 156.0},
        )
        zones_by_sym = {z["symbol"]: z for z in dca_scan["active_zones"]}
        self.assertIn("MSFT", zones_by_sym)  # (125 - 94) / 125 = 24.8% -> Bậc 2
        self.assertAlmostEqual(zones_by_sym["MSFT"]["discount_pct"], 24.8, places=1)
        self.assertIn("AVGO", zones_by_sym)  # (200 - 156) / 200 = 22.0% -> Bậc 2 + Pinbar Bull
        self.assertTrue(zones_by_sym["AVGO"]["confirmed_reversal"])

        insight = build_bot_insight(
            summaries=[msft_bear, avgo_dca, eth_short],
            short_summaries=[],
            derivatives=[],
            tf_maps={"MSFT": msft_map, "AVGO": avgo_map, "ETH": eth_short_map},
            live_prices={"MSFT": 94.0, "AVGO": 156.0, "ETH": 94.0},
            perf=TradingPerformanceSummary(
                total_orders=0, closed_orders=0, open_orders=0, pending_orders=0,
                wins=0, losses=0, win_rate_pct=0.0, net_pnl_usd=0.0,
                gross_profit_usd=0.0, gross_loss_usd=0.0, profit_factor=0.0, avg_pnl_usd=0.0,
            ),
            all_orders=[],
            active_orders=[],
        )
        # Primary Call must NOT pick SHORT MSFT (-8.0); picks ETH Short instead
        self.assertIsNotNone(insight["primary_call"])
        self.assertEqual(insight["primary_call"]["symbol"], "ETH")
        tg_html = format_bot_insight_html(insight, "2026-12-14 10:55")
        self.assertIn("DCA Cổ phiếu Mỹ (-15% đến -30% từ đỉnh)", tg_html)
        self.assertIn("AVGO", tg_html)

        # 4. Manual close via update_order must preserve realized_partial_pnl after TP1 hit
        with tempfile.TemporaryDirectory() as tmp:
            st = OrdersStore(db_path=Path(tmp) / "partial_manual_close.db")
            ord_tp1 = st.create_order(
                {
                    "symbol": "GS", "timeframe": "4H", "direction": "Short / [PULLBACK]",
                    "status": "Đang mở", "entry": 810.2, "sl": 840.0, "tp1": 780.0,
                    "capital_usd": 2754.82, "strategy": "PULLBACK",
                }
            )
            st.process_live_executions({"GS": 780.0})
            mid = st.get_order(ord_tp1["id"])
            partial = float(mid["realized_partial_pnl"])
            self.assertGreater(partial, 40.0)
            closed = st.update_order(ord_tp1["id"], {"status": "Đóng tay", "exit_price": 796.2})
            self.assertGreater(float(closed["pnl_usd"]), partial + 20.0)

    def test_web_login_gate_and_password_change(self) -> None:
        import json
        from src.web.auth import WebAuthManager, hash_password

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "auth_config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "enabled": True,
                        "username": "haihoang",
                        "password_hash": hash_password("Secret@2026"),
                        "secret": "unit-test-secret-key-1234567890",
                    }
                ),
                encoding="utf-8",
            )
            store = OrdersStore(db_path=Path(tmp) / "orders.db")
            svc = MarketStateService(
                config=load_config(),
                orders_store=store,
                enable_background=False,
            )
            auth_mgr = WebAuthManager(config_path=cfg_path, max_attempts=3, window_sec=60)
            app = create_app(service=svc, enable_background=False, auth_manager=auth_mgr)
            client = TestClient(app)

            # Unauthenticated visitor is redirected on / and blocked on /api/* and /static/*
            r_root = client.get("/", follow_redirects=False)
            self.assertEqual(r_root.status_code, 302)
            self.assertEqual(r_root.headers.get("location"), "/login")

            r_login_page = client.get("/login")
            self.assertEqual(r_login_page.status_code, 200)
            self.assertIn("Đăng nhập", r_login_page.text)

            self.assertEqual(client.get("/api/snapshot").status_code, 401)
            self.assertEqual(client.get("/api/orders").status_code, 401)
            self.assertEqual(client.get("/static/app.js").status_code, 401)

            # /api/health remains minimal & public for KeepAlive without leaking sheet_sync/orders
            r_health = client.get("/api/health")
            self.assertEqual(r_health.status_code, 200)
            h_json = r_health.json()
            self.assertTrue(h_json["ok"])
            self.assertTrue(h_json["auth_required"])
            self.assertNotIn("sheet_sync", h_json)

            # Wrong password rejected
            r_bad = client.post("/api/auth/login", json={"username": "haihoang", "password": "wrong"})
            self.assertEqual(r_bad.status_code, 401)

            # Valid login sets HttpOnly cookie and unlocks UI + APIs
            r_ok = client.post("/api/auth/login", json={"username": "haihoang", "password": "Secret@2026", "remember": True})
            self.assertEqual(r_ok.status_code, 200)
            self.assertTrue(r_ok.json()["ok"])
            old_cookie = client.cookies.get("td_session")
            self.assertTrue(old_cookie)

            r_home = client.get("/")
            self.assertEqual(r_home.status_code, 200)
            self.assertIn("rankings-grid", r_home.text)
            self.assertIn("rank-hot-list", r_home.text)
            self.assertIn("breadth-card", r_home.text)

            self.assertEqual(client.get("/api/snapshot").status_code, 200)
            r_st = client.get("/api/auth/status")
            self.assertEqual(r_st.status_code, 200)
            self.assertTrue(r_st.json()["authenticated"])
            self.assertEqual(r_st.json()["username"], "haihoang")

            # Change password invalidates old session token & keeps current client logged in
            r_chg = client.post(
                "/api/auth/change-password",
                json={"current_password": "Secret@2026", "new_password": "NewStrong#2027", "new_username": "haihoang"},
            )
            self.assertEqual(r_chg.status_code, 200)
            self.assertIsNone(auth_mgr.verify_session_token(old_cookie))
            self.assertEqual(client.get("/api/snapshot").status_code, 200)

            # Logout locks the session again
            self.assertEqual(client.post("/api/auth/logout").status_code, 200)
            self.assertEqual(client.get("/api/snapshot").status_code, 401)

    def test_dotcom_ai_cautious_short_guards(self) -> None:
        # 1. Anti-chase Short: NVDA stretched -12.8% below EMA20 1D is blocked even if RSI > 35
        ok_nvda, msg_nvda = evaluate_symbol_tactic_gate(
            {"symbol": "NVDA", "strategy": "PULLBACK", "direction": "Short", "timeframe": "4H", "entry": 123.0},
            {"1D": {"ema20": 141.0, "ema50": 167.0, "rsi14": 40.0, "pct_vs_ema20": -12.8}},
            category="us_stock",
        )
        self.assertFalse(ok_nvda)
        self.assertIn("giãn xa EMA20 1D", msg_nvda)

        # 2. ANT post-IPO Bullish Stack blocks Pullback Short, allows SFP false-breakout rejection
        ok_ant_pb, msg_ant = evaluate_symbol_tactic_gate(
            {"symbol": "ANT", "strategy": "PULLBACK", "direction": "Short", "timeframe": "4H", "entry": 133.0},
            {"1D": {"ema20": 113.5, "ema50": 105.3, "rsi14": 45.0, "pct_vs_ema20": 15.7, "ma_alignment": "Bullish Stack"}},
            category="us_stock",
        )
        self.assertFalse(ok_ant_pb)
        self.assertIn("Bullish Stack 1D", msg_ant)
        ok_ant_sfp, _ = evaluate_symbol_tactic_gate(
            {"symbol": "ANT", "strategy": "SFP", "direction": "Short", "timeframe": "4H", "entry": 134.0},
            {"1D": {"ema20": 113.5, "ema50": 105.3, "rsi14": 45.0, "pct_vs_ema20": 15.7, "ma_alignment": "Bullish Stack"}},
            category="us_stock",
        )
        self.assertTrue(ok_ant_sfp)

        # 3. APP above EMA50 1D blocked from early Short
        ok_app, msg_app = evaluate_symbol_tactic_gate(
            {"symbol": "APP", "strategy": "PULLBACK", "direction": "Short", "timeframe": "4H", "entry": 448.0},
            {"1D": {"ema20": 410.0, "ema50": 373.5, "rsi14": 64.6, "pct_vs_ema20": 9.3}},
            category="us_stock",
        )
        self.assertFalse(ok_app)
        self.assertIn("EMA50 1D", msg_app)

        # 4. Conditional Dot-com Defensive Short (ASML): blocked in uptrend, unlocked ONLY in confirmed Bearish Stack + RSI>38 + near EMA20
        ok_asml_bull, _ = evaluate_symbol_tactic_gate(
            {"symbol": "ASML", "strategy": "PULLBACK", "direction": "Short", "timeframe": "4H", "entry": 1500.0},
            {"1D": {"ema20": 1460.0, "ema50": 1400.0, "rsi14": 58.0, "pct_vs_ema20": 2.7}},
            category="us_stock",
        )
        self.assertFalse(ok_asml_bull)
        ok_asml_bear, _ = evaluate_symbol_tactic_gate(
            {"symbol": "ASML", "strategy": "PULLBACK", "direction": "Short", "timeframe": "4H", "entry": 1329.0},
            {"1D": {"ema20": 1340.0, "ema50": 1448.0, "rsi14": 46.1, "pct_vs_ema20": -0.8}},
            category="us_stock",
        )
        self.assertTrue(ok_asml_bear)


if __name__ == "__main__":
    unittest.main()
