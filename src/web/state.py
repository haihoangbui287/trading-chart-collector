"""Realtime in-memory + cached market state engine with fast 10s price polling and 5m full analysis."""

from __future__ import annotations

import gc
import html
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from src.collectors.crypto import fetch_crypto_all, fetch_crypto_derivatives, fetch_market_sentiment
from src.collectors.equities_macro import fetch_equity_or_macro_all, get_us_23x5_session_state
from src.collectors.vn_stocks import fetch_vn_all
from src.config import AppConfig, AssetConfig, ROOT_DIR, load_config
from src.indicators.scoring import rate_5_tier, summarize_asset, summarize_short_timeframe
from src.indicators.technical import analyze_series
from src.models import (
    ActiveOrderStatus,
    AssetSummary,
    CryptoDerivativesSnapshot,
    MarketSentimentSnapshot,
    ShortTimeframeSummary,
    TimeframeSnapshot,
)
from src.sheets.webhook_client import AppsScriptWebhookClient
from src.telegram.bot import (
    AlertDeduplicator,
    TelegramBotPoller,
    TelegramNotifier,
    build_order_alert_keyboard,
    format_summary_html,
    format_year_end_review_html,
)
from src.utils.http import build_session
from src.web.bot_strategy import (
    AI_SHORT_BASKET_SYMBOLS,
    CORRELATED_CRYPTO_BASKET,
    MAX_AI_SHORT_RISK_USD,
    MAX_CONCURRENT_AI_SHORTS,
    PORTFOLIO_ALLOCATION_10K,
    assess_portfolio_context,
    build_bot_insight,
    build_year_end_2026_review,
    describe_timeframe_note,
    evaluate_asset_filters,
    evaluate_open_soft_sl,
    evaluate_open_trend_trailing,
    evaluate_pending_trailing,
    evaluate_symbol_tactic_gate,
    evaluate_trend_ema_scale_in,
    get_max_portfolio_heat_usd,
    get_symbol_strategy_profile,
    scan_five_strategies,
)
from src.web.gemini_ai import (
    ASSET_SYSTEM_INSTRUCTION,
    GeminiAdvisor,
    MARKET_SYSTEM_INSTRUCTION,
    markdown_to_telegram_html,
)
from src.web.orders_store import OrdersStore

logger = logging.getLogger(__name__)

CACHE_PATH = ROOT_DIR / "output" / "web_cache.json"


def _snap_to_dict(snap: TimeframeSnapshot, tz_name: str, bars_limit: int = 40) -> dict[str, Any]:
    """Serialize a TimeframeSnapshot (including compact recent candles for charts)."""
    d = {k: v for k, v in snap.__dict__.items() if k != "history_df"}
    candles: list[dict[str, Any]] = []
    if snap.history_df is not None and not snap.history_df.empty:
        tail = snap.history_df.tail(bars_limit)
        for _, row in tail.iterrows():
            ts = pd.Timestamp(row["open_time"]).tz_convert(tz_name)
            candles.append(
                {
                    "time": ts.strftime("%Y-%m-%d %H:%M"),
                    "ts": int(pd.Timestamp(row["open_time"]).timestamp()),
                    "open": round(float(row["open"]), 4),
                    "high": round(float(row["high"]), 4),
                    "low": round(float(row["low"]), 4),
                    "close": round(float(row["close"]), 4),
                    "volume": round(float(row["volume"]), 2),
                    "ema20": None if pd.isna(row.get("ema20")) else round(float(row["ema20"]), 4),
                    "ema50": None if pd.isna(row.get("ema50")) else round(float(row["ema50"]), 4),
                    "trama": None if pd.isna(row.get("trama")) else round(float(row["trama"]), 4),
                    "rsi14": None if pd.isna(row.get("rsi14")) else round(float(row["rsi14"]), 2),
                    "is_closed": bool(row.get("is_closed", True)),
                }
            )
    d["candles"] = candles
    return d


def fetch_fast_live_prices(session: Any, config: AppConfig) -> dict[str, float]:
    """Fetch fast live spot/23x5 prices for all tracked assets (~1-2 seconds total)."""
    prices: dict[str, float] = {}

    # 1. Binance 24/7 assets (Crypto spot) via Binance Vision -> OKX fallback
    crypto_assets = [a for a in config.assets if a.binance_symbol]
    if crypto_assets:
        try:
            symbols_json = json.dumps([a.binance_symbol for a in crypto_assets])
            resp = session.get(
                "https://data-api.binance.vision/api/v3/ticker/price",
                params={"symbols": symbols_json},
                timeout=6.0,
            )
            if resp.status_code == 200:
                by_bin = {a.binance_symbol: a.symbol for a in crypto_assets}
                for item in resp.json():
                    sym = by_bin.get(item.get("symbol"))
                    if sym and item.get("price"):
                        prices[sym] = float(item["price"])
        except Exception as exc:
            logger.debug("Fast Binance ticker failed: %s", exc)

        missing_crypto = [a for a in crypto_assets if a.symbol not in prices and a.okx_spot]
        for a in missing_crypto:
            try:
                resp = session.get(
                    "https://www.okx.com/api/v5/market/ticker",
                    params={"instId": a.okx_spot},
                    timeout=5.0,
                )
                if resp.status_code == 200:
                    data = resp.json().get("data") or []
                    if data and data[0].get("last"):
                        prices[a.symbol] = float(data[0]["last"])
            except Exception:
                pass

    # 1b. Binance USDⓈ-M Futures perpetual assets (XAU = XAUUSDT). No spot/OKX/Yahoo fallback: a stale or
    # missing price is better than silently mixing in spot (XAUT) prices.
    futures_assets = [a for a in config.assets if a.binance_futures_symbol]
    for a in futures_assets:
        for host in ("fapi.binance.com", "fapi1.binance.com", "fapi2.binance.com"):
            try:
                resp = session.get(
                    f"https://{host}/fapi/v1/ticker/price",
                    params={"symbol": a.binance_futures_symbol},
                    timeout=5.0,
                )
                if resp.status_code == 200:
                    px = resp.json().get("price")
                    if px:
                        prices[a.symbol] = float(px)
                        break
            except Exception as exc:
                logger.debug("Fast Binance futures ticker %s failed on %s: %s", a.symbol, host, exc)

    # 2. US 23/5 Stocks & Yahoo-only Commodities via Yahoo Spark in chunks of 15
    us_assets = [a for a in config.assets if a.category in {"us_stock", "commodity"} and not a.binance_symbol and not a.binance_futures_symbol and a.yahoo_symbol]
    for idx in range(0, len(us_assets), 15):
        chunk = us_assets[idx : idx + 15]
        try:
            syms_csv = ",".join(a.yahoo_symbol for a in chunk if a.yahoo_symbol)
            resp = session.get(
                "https://query1.finance.yahoo.com/v8/finance/spark",
                params={"symbols": syms_csv, "range": "1d", "interval": "5m"},
                timeout=8.0,
            )
            if resp.status_code == 200:
                payload = resp.json()
                for a in chunk:
                    item = payload.get(a.yahoo_symbol) or {}
                    fd = item.get("fulldayPrice")
                    if fd is not None and float(fd) > 0:
                        prices[a.symbol] = float(fd)
                        continue
                    closes = item.get("close") or []
                    for c in reversed(closes):
                        if c is not None:
                            prices[a.symbol] = float(c)
                            break
        except Exception as exc:
            logger.debug("Fast Yahoo spark chunk failed: %s", exc)

    # 3. VN Stocks via DNSE
    vn_assets = [a for a in config.assets if a.category == "vn_stock" and a.vn_symbol]
    now_sec = int(time.time())
    for a in vn_assets:
        try:
            resp = session.get(
                "https://api.dnse.com.vn/chart-api/v2/ohlcs/stock",
                params={"from": now_sec - 5 * 86400, "to": now_sec, "symbol": a.vn_symbol, "resolution": "1H"},
                timeout=6.0,
            )
            if resp.status_code == 200:
                d = resp.json()
                closes = d.get("c") or []
                if closes:
                    val = float(closes[-1])
                    prices[a.symbol] = round(val * 1000.0) if val < 1000 else val
        except Exception as exc:
            logger.debug("Fast DNSE quote failed for %s: %s", a.symbol, exc)

    return prices


class MarketStateService:
    """Coordinates background data collection, fast live prices, SQLite orders, and Telegram bot."""

    def __init__(
        self,
        config: AppConfig | None = None,
        orders_store: OrdersStore | None = None,
        enable_background: bool = True,
    ) -> None:
        self.config = config or load_config()
        self.orders_store = orders_store or OrdersStore(timezone_name=self.config.timezone)
        self.enable_background = enable_background
        self.fast_interval_sec = max(5, int(os.getenv("FAST_PRICE_INTERVAL_SEC", "10")))
        self.analysis_interval_sec = max(60, int(os.getenv("ANALYSIS_INTERVAL_SEC", "300")))
        self.sheet_sync_interval_sec = max(60, int(os.getenv("SHEET_SYNC_INTERVAL_SEC", "600")))

        self._lock = threading.RLock()
        self._trade_lock = threading.Lock()
        self._sheet_sync_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._analysis_thread: threading.Thread | None = None
        self._price_thread: threading.Thread | None = None
        self._sheet_sync_thread: threading.Thread | None = None
        self._refresh_in_progress = False
        self._version = 0
        self._sheet_dirty = False
        self._last_sheet_sync_ts = 0.0
        self.sheet_last_sync_at: str = ""
        self.sheet_last_restore_at: str = ""
        self.sheet_last_synced_count: int = 0
        self.sheet_last_error: str = ""

        self.updated_at_local: str = ""
        self.price_updated_at_local: str = ""
        self.live_prices: dict[str, float] = {}
        self.asset_snapshots: dict[str, dict[str, TimeframeSnapshot]] = {}
        self.macro_snapshots: dict[str, dict[str, TimeframeSnapshot]] = {}
        self.serialized_assets: dict[str, dict[str, dict[str, Any]]] = {}
        self.serialized_macros: dict[str, dict[str, dict[str, Any]]] = {}
        self.summaries: list[AssetSummary] = []
        self.short_summaries: list[ShortTimeframeSummary] = []
        self.derivatives: list[CryptoDerivativesSnapshot] = []
        self.sentiment: MarketSentimentSnapshot | None = None
        self.errors: list[str] = []

        cooldown_min = float(os.getenv("TELEGRAM_ALERT_COOLDOWN_MIN", "30"))
        self.auth_manager: Any = None
        self.gemini = GeminiAdvisor(timezone_name=self.config.timezone)
        self._ai_briefing_sent_slots: set[str] = set()
        self.telegram = TelegramNotifier()
        self.dedup = AlertDeduplicator(cooldown_seconds=cooldown_min * 60.0)
        self.bot_poller = TelegramBotPoller(
            notifier=self.telegram,
            state_provider=self.get_bot_state,
            action_handler=self.handle_telegram_callback,
            ai_handler=self.handle_telegram_ai_command,
        )
        self.last_telegram_alerts: list[dict[str, str]] = []
        self._strategy_alert_ts: dict[str, float] = {}

        self._load_disk_cache()

    def _now_local_str(self) -> str:
        return datetime.now(ZoneInfo(self.config.timezone)).strftime("%Y-%m-%d %H:%M:%S")

    def _load_disk_cache(self) -> None:
        if not CACHE_PATH.exists():
            return
        try:
            raw = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
            self.updated_at_local = raw.get("updated_at_local", "")
            self.price_updated_at_local = raw.get("price_updated_at_local", self.updated_at_local)
            self.live_prices = {k: float(v) for k, v in (raw.get("live_prices") or {}).items()}
            self.summaries = [AssetSummary(**s) for s in (raw.get("summaries") or [])]
            self.short_summaries = [ShortTimeframeSummary(**s) for s in (raw.get("short_summaries") or [])]
            self.derivatives = [CryptoDerivativesSnapshot(**d) for d in (raw.get("derivatives") or [])]
            if raw.get("sentiment"):
                self.sentiment = MarketSentimentSnapshot(**raw["sentiment"])
            self.serialized_assets = raw.get("serialized_assets") or {}
            self.serialized_macros = raw.get("serialized_macros") or {}
            self.errors = list(raw.get("errors") or [])
            logger.info("Loaded warm web cache from %s (%d assets)", CACHE_PATH, len(self.summaries))
        except Exception as exc:
            logger.debug("Could not load web cache: %s", exc)

    def _save_disk_cache(self) -> None:
        try:
            CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "updated_at_local": self.updated_at_local,
                "price_updated_at_local": self.price_updated_at_local,
                "live_prices": self.live_prices,
                "summaries": [asdict(s) for s in self.summaries],
                "short_summaries": [asdict(s) for s in self.short_summaries],
                "derivatives": [asdict(d) for d in self.derivatives],
                "sentiment": asdict(self.sentiment) if self.sentiment else None,
                "serialized_assets": self.serialized_assets,
                "serialized_macros": self.serialized_macros,
                "errors": self.errors,
            }
            CACHE_PATH.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except Exception as exc:
            logger.debug("Could not write web cache: %s", exc)

    def start(self) -> None:
        if not self.enable_background:
            return
        self._stop_event.clear()
        if AppsScriptWebhookClient.is_configured():
            try:
                res = self.restore_bot_state_from_sheet(only_if_empty=True, timeout=15.0)
                if res.get("restored_orders", 0) > 0:
                    logger.info(
                        "Restored %d orders, %d events from Google Sheet on startup.",
                        res.get("restored_orders", 0),
                        res.get("restored_events", 0),
                    )
            except Exception as exc:
                logger.warning("Startup Google Sheet restore skipped: %s", exc)
        self._analysis_thread = threading.Thread(target=self._analysis_loop, name="analysis-loop", daemon=True)
        self._price_thread = threading.Thread(target=self._price_loop, name="fast-price-loop", daemon=True)
        self._sheet_sync_thread = threading.Thread(target=self._sheet_sync_loop, name="sheet-sync-loop", daemon=True)
        self._analysis_thread.start()
        self._price_thread.start()
        self._sheet_sync_thread.start()
        self.bot_poller.start()

    def stop(self) -> None:
        self._stop_event.set()
        self.bot_poller.stop()

    def _collect_asset_series(self, session: Any, asset: AssetConfig) -> dict[str, Any]:
        if asset.category == "crypto" or asset.binance_symbol or asset.binance_futures_symbol:
            return fetch_crypto_all(session, asset)
        if asset.category in {"us_stock", "macro_yahoo", "commodity"}:
            return fetch_equity_or_macro_all(session, asset)
        if asset.category in {"vn_stock", "vn_index"}:
            return fetch_vn_all(session, asset)
        raise ValueError(f"Unsupported category: {asset.category}")

    def run_full_refresh(self) -> dict[str, Any]:
        """Collect all 10 assets, 6 macros, derivatives, sentiment, and update state."""
        with self._lock:
            if self._refresh_in_progress:
                return {"started": False, "reason": "Đang làm mới dữ liệu"}
            self._refresh_in_progress = True

        try:
            updated_at = self._now_local_str()
            asset_snaps: dict[str, dict[str, TimeframeSnapshot]] = {}
            macro_snaps: dict[str, dict[str, TimeframeSnapshot]] = {}
            ser_assets: dict[str, dict[str, dict[str, Any]]] = {}
            ser_macros: dict[str, dict[str, dict[str, Any]]] = {}
            summaries_by_sym: dict[str, AssetSummary] = {}
            short_by_sym: dict[str, ShortTimeframeSummary] = {}
            derivs_by_sym: dict[str, CryptoDerivativesSnapshot] = {}
            errors: list[str] = []

            def _collect_one_asset(asset: AssetConfig) -> tuple[str, dict[str, TimeframeSnapshot] | None, dict[str, dict[str, Any]] | None, AssetSummary | None, ShortTimeframeSummary | None, CryptoDerivativesSnapshot | None, str | None]:
                local_sess = build_session()
                err_msg: str | None = None
                snaps: dict[str, TimeframeSnapshot] | None = None
                ser_tf: dict[str, dict[str, Any]] | None = None
                summ: AssetSummary | None = None
                short_s: ShortTimeframeSummary | None = None
                deriv: CryptoDerivativesSnapshot | None = None
                try:
                    raw_map = self._collect_asset_series(local_sess, asset)
                    snaps = {tf: analyze_series(asset, s, tz_name=self.config.timezone) for tf, s in raw_map.items()}
                    summ = summarize_asset(
                        asset=asset,
                        snapshots=snaps,
                        weights=self.config.timeframe_weights,
                        fixed_risk_usd=self.config.fixed_risk_usd,
                    )
                    short_s = summarize_short_timeframe(
                        asset=asset,
                        snapshots=snaps,
                        short_weights=self.config.short_timeframe_weights,
                        short_fixed_risk_usd=self.config.short_fixed_risk_usd,
                    )
                    ser_tf = {tf: _snap_to_dict(snap, self.config.timezone, bars_limit=48) for tf, snap in snaps.items()}
                    for snap in snaps.values():
                        snap.history_df = None
                except Exception as exc:
                    err_msg = f"{asset.symbol}: {exc}"
                    logger.warning("Full refresh failed for %s", err_msg)

                if asset.category == "crypto":
                    try:
                        deriv = fetch_crypto_derivatives(local_sess, asset)
                    except Exception as exc:
                        logger.debug("Derivatives fetch failed for %s: %s", asset.symbol, exc)
                return asset.symbol, snaps, ser_tf, summ, short_s, deriv, err_msg

            def _collect_one_macro(macro: AssetConfig) -> tuple[str, dict[str, TimeframeSnapshot] | None, dict[str, dict[str, Any]] | None, str | None]:
                local_sess = build_session()
                try:
                    raw_map = self._collect_asset_series(local_sess, macro)
                    snaps = {tf: analyze_series(macro, s, tz_name=self.config.timezone) for tf, s in raw_map.items()}
                    ser_tf = {tf: _snap_to_dict(snap, self.config.timezone, bars_limit=24) for tf, snap in snaps.items()}
                    for snap in snaps.values():
                        snap.history_df = None
                    return macro.symbol, snaps, ser_tf, None
                except Exception as exc:
                    msg = f"Macro {macro.symbol}: {exc}"
                    logger.warning("Full refresh failed for %s", msg)
                    return macro.symbol, None, None, msg

            workers = max(1, int(os.getenv("ANALYSIS_WORKERS", "4" if os.getenv("RENDER") else "6")))
            is_cold_boot = len(self.summaries) < len(self.config.assets)
            done_count = 0
            with ThreadPoolExecutor(max_workers=workers) as pool:
                asset_futs = [pool.submit(_collect_one_asset, a) for a in self.config.assets]
                macro_futs = [pool.submit(_collect_one_macro, m) for m in self.config.macro_assets]
                sent_fut = pool.submit(fetch_market_sentiment, build_session())

                for fut in as_completed(asset_futs):
                    sym, snaps, ser_tf, summ, short_s, deriv, err_msg = fut.result()
                    if snaps is not None:
                        asset_snaps[sym] = snaps
                    if ser_tf is not None:
                        ser_assets[sym] = ser_tf
                    if summ is not None:
                        summaries_by_sym[sym] = summ
                    if short_s is not None:
                        short_by_sym[sym] = short_s
                    if deriv is not None:
                        derivs_by_sym[sym] = deriv
                    if err_msg:
                        errors.append(err_msg)
                    done_count += 1
                    if is_cold_boot and (done_count % 6 == 0):
                        partial_sum = [summaries_by_sym[a.symbol] for a in self.config.assets if a.symbol in summaries_by_sym]
                        partial_short = [short_by_sym[a.symbol] for a in self.config.assets if a.symbol in short_by_sym]
                        partial_deriv = [derivs_by_sym[a.symbol] for a in self.config.assets if a.symbol in derivs_by_sym]
                        with self._lock:
                            self.updated_at_local = updated_at
                            self.asset_snapshots.update(asset_snaps)
                            self.serialized_assets.update(ser_assets)
                            self.summaries = partial_sum
                            self.short_summaries = partial_short
                            self.derivatives = partial_deriv
                            for s in partial_sum:
                                self.live_prices[s.symbol] = s.current_price
                            self._version += 1

                for fut in as_completed(macro_futs):
                    sym, snaps, ser_tf, err_msg = fut.result()
                    if snaps is not None:
                        macro_snaps[sym] = snaps
                    if ser_tf is not None:
                        ser_macros[sym] = ser_tf
                    if err_msg:
                        errors.append(err_msg)

                sentiment = sent_fut.result()

            # Preserve deterministic asset order from config/assets.json
            summaries = [summaries_by_sym[a.symbol] for a in self.config.assets if a.symbol in summaries_by_sym]
            short_summaries = [short_by_sym[a.symbol] for a in self.config.assets if a.symbol in short_by_sym]
            derivatives = [derivs_by_sym[a.symbol] for a in self.config.assets if a.symbol in derivs_by_sym]

            with self._lock:
                self.updated_at_local = updated_at
                self.price_updated_at_local = updated_at
                self.asset_snapshots = asset_snaps
                self.macro_snapshots = macro_snaps
                self.serialized_assets = ser_assets
                self.serialized_macros = ser_macros
                self.summaries = summaries
                self.short_summaries = short_summaries
                self.derivatives = derivatives
                self.sentiment = sentiment
                self.errors = errors
                for s in summaries:
                    self.live_prices[s.symbol] = s.current_price
                self._version += 1
                self._save_disk_cache()

            self._process_auto_trades()
            self._evaluate_auto_signals()
            self._evaluate_and_dispatch_alerts()
            self.maybe_dispatch_yearend_2026_review()
            self.mark_sheet_dirty()
            logger.info("Web full refresh complete (%d/%d assets, %d errors)", len(summaries), len(self.config.assets), len(errors))
            gc.collect()
            return {"started": True, "updated_at": updated_at, "assets_ok": len(summaries), "errors": errors}
        finally:
            with self._lock:
                self._refresh_in_progress = False

    def refresh_fast_prices_once(self) -> dict[str, float]:
        session = build_session()
        new_prices = fetch_fast_live_prices(session, self.config)
        if not new_prices:
            return {}
        now_local = self._now_local_str()
        with self._lock:
            self.live_prices.update(new_prices)
            self.price_updated_at_local = now_local
            for s in self.summaries:
                if s.symbol in new_prices:
                    s.current_price = new_prices[s.symbol]
            for ss in self.short_summaries:
                if ss.symbol in new_prices:
                    ss.current_price = new_prices[ss.symbol]
            self._version += 1
        self._process_auto_trades()
        self._evaluate_and_dispatch_alerts()
        return new_prices

    def _notify_execution_event(self, ev: dict[str, Any], reply_markup: dict[str, Any] | None = None) -> None:
        if not self.telegram.is_configured:
            return
        icon_map = {
            "AUTO_FILL": "✅ <b>TỰ ĐỘNG KHỚP LỆNH</b>",
            "AUTO_TP1_50PCT": "🎯 <b>TỰ ĐỘNG CHỐT 50% TP1 + DỜI SL HÒA VỐN</b>",
            "AUTO_TP2": "🏆 <b>TỰ ĐỘNG CHỐT LỜI TP2</b>",
            "AUTO_BE_CLOSE": "🛡️ <b>TỰ ĐỘNG ĐÓNG LỆNH TẠI HÒA VỐN (SAU TP1)</b>",
            "AUTO_SL": "🛑 <b>TỰ ĐỘNG CẮT LỖ (SL)</b>",
            "AUTO_SIGNAL_OPEN": "🤖 <b>BOT MỞ LỆNH ĐA KHUNG (4H)</b>",
            "AUTO_SIGNAL_SHORT": "⚡ <b>BOT MỞ LỆNH KHUNG NGẮN (15P-1H)</b>",
            "AUTO_SIGNAL_FIVE": "🎯 <b>BOT 5 PHƯƠNG THỨC MỞ LỆNH</b>",
            "AUTO_TRAIL_PENDING": "🧲 <b>TỰ ĐỘNG DỜI LỆNH CHỜ (EMA7 4H)</b>",
            "AUTO_TRAIL_TREND_SL": "📈 <b>TỰ ĐỘNG TRAILING SL XU HƯỚNG (1D)</b>",
            "AUTO_SCALE_IN_40": "🔥 <b>NẠP NỐT 40% CỤM NẾN [TREND 1D]</b>",
            "AUTO_SOFT_SL": "🛡️ <b>TỰ ĐỘNG ĐÓNG LỆNH SOFT SL</b>",
            "SOFT_SL_WARNING": "⚠️ <b>CẢNH BÁO SOFT SL CHỦ ĐỘNG</b>",
            "SPOT_DCA_ALERT": "💎 <b>CẢNH BÁO MUA SPOT DCA BTC</b>",
        }
        title = icon_map.get(ev.get("event_type", ""), "🔔 <b>CẬP NHẬT LỆNH TỰ ĐỘNG</b>")
        sym_html = html.escape(str(ev.get("symbol") or ""), quote=False)
        detail_html = html.escape(str(ev.get("detail") or ""), quote=False)
        msg = f"{title}\nMã: <b>{sym_html}</b> (#{ev.get('order_id')})\n{detail_html}"
        try:
            self.telegram.send_message(msg, reply_markup=reply_markup)
            with self._lock:
                self.last_telegram_alerts.insert(
                    0,
                    {"time": self._now_local_str(), "level": ev.get("event_type", "AUTO"), "order_key": str(ev.get("symbol"))},
                )
                self.last_telegram_alerts = self.last_telegram_alerts[:20]
        except Exception as exc:
            logger.warning("Failed sending Telegram execution event: %s", exc)

    def attach_auth_manager(self, auth_manager: Any) -> None:
        """Connect WebAuthManager so approved users receive Telegram broadcasts & read-only commands."""
        self.auth_manager = auth_manager
        self.telegram.subscriber_chat_ids_provider = lambda: auth_manager.get_approved_telegram_chat_ids(
            exclude_chat_id=self.telegram.chat_id
        )
        self.bot_poller.subscriber_lookup = auth_manager.get_user_by_telegram_chat_id

    def notify_admin_new_registration(self, user_info: dict[str, Any], site_url: str = "") -> bool:
        """Notify owner on Telegram with 1-tap inline buttons to approve/reject a new registrant."""
        if not self.telegram.is_configured:
            return False
        uname = str(user_info.get("username") or "")
        note = str(user_info.get("note") or "Không có")
        tg_cid = str(user_info.get("telegram_chat_id") or "")
        tg_line = f"Telegram Chat ID: <code>{html.escape(tg_cid)}</code> (sẽ nhận thông báo sau khi duyệt)" if tg_cid else "Telegram Chat ID: <i>Chưa cung cấp</i>"
        msg = (
            "🆕 <b>YÊU CẦU ĐĂNG KÝ TÀI KHOẢN MỚI</b>\n"
            f"• Tên đăng nhập: <b>{html.escape(uname)}</b>\n"
            f"• Ghi chú / Họ tên: {html.escape(note)}\n"
            f"• {tg_line}\n"
            + (f"• Web: {html.escape(site_url)}\n" if site_url else "")
            + "\nChọn quyền để phê duyệt ngay bên dưới (hoặc duyệt trong mục <b>+ Tạo tài khoản</b> trên web):"
        )
        keyboard = {
            "inline_keyboard": [
                [
                    {"text": "✅ Duyệt (Chỉ xem)", "callback_data": f"reg:approve:viewer:{uname}"},
                    {"text": "👑 Duyệt (Quản trị)", "callback_data": f"reg:approve:admin:{uname}"},
                ],
                [{"text": "❌ Từ chối & Xóa", "callback_data": f"reg:reject:{uname}"}],
            ]
        }
        try:
            self.telegram.send_message(msg, chat_id=self.telegram.chat_id, reply_markup=keyboard, broadcast=False)
            return True
        except Exception as exc:
            logger.warning("Could not notify admin on Telegram about registration '%s': %s", uname, exc)
            return False

    def notify_user_approved(self, user_info: dict[str, Any], site_url: str = "") -> bool:
        """Send a Welcome Telegram message to an approved user who linked their Telegram Chat ID."""
        if not self.telegram.has_token:
            return False
        cid = str(user_info.get("telegram_chat_id") or "").strip()
        if not cid or not user_info.get("telegram_enabled", True):
            return False
        uname = str(user_info.get("username") or "")
        role_txt = "Quản trị (Admin)" if user_info.get("role") == "admin" else "Chỉ xem (Viewer)"
        url_line = f"🌐 Truy cập web: {html.escape(site_url)}\n" if site_url else ""
        msg = (
            "🎉 <b>TÀI KHOẢN TRADING DESK 24/7 ĐÃ ĐƯỢC DUYỆT!</b>\n\n"
            f"• Tài khoản: <b>{html.escape(uname)}</b>\n"
            f"• Quyền hạn: <b>{html.escape(role_txt)}</b>\n"
            f"{url_line}\n"
            "📩 Từ giờ bạn sẽ tự động nhận tín hiệu, cảnh báo lệnh &amp; bản tin Gemini AI sáng/tối (08:00 &amp; 20:30) tại đây.\n"
            "💡 Bạn có thể nhắn các lệnh: <code>/ai</code>, <code>/ai ANT</code>, <code>/tomtat</code>, <code>/gia BTC</code>, <code>/lenh</code>."
        )
        try:
            self.telegram.send_message(msg, chat_id=cid, broadcast=False)
            return True
        except Exception as exc:
            logger.warning("Could not send approval welcome to Telegram chat_id=%s: %s", cid, exc)
            return False

    def handle_telegram_callback(self, callback_data: str) -> dict[str, Any]:
        """Execute an interactive Telegram inline button click and sync Web UI + Google Sheet."""
        parts = str(callback_data or "").strip().split(":")
        if parts and parts[0] == "reg":
            if self.auth_manager is None:
                return {
                    "ok": False,
                    "changed": False,
                    "clear_buttons": False,
                    "show_alert": True,
                    "toast": "Chức năng duyệt tài khoản chưa sẵn sàng.",
                }
            if len(parts) == 4 and parts[1] == "approve" and parts[2] in {"viewer", "admin"}:
                role = parts[2]
                uname = parts[3].strip()
                ok, info = self.auth_manager.approve_user(uname, role=role)
                if not ok:
                    return {
                        "ok": False,
                        "changed": False,
                        "clear_buttons": True,
                        "show_alert": True,
                        "toast": str(info),
                    }
                sent_welcome = self.notify_user_approved(info)
                role_lbl = "Quản trị (Admin)" if role == "admin" else "Chỉ xem (Viewer)"
                tg_note = " · Đã gửi thông báo Telegram cho khách." if sent_welcome else ""
                return {
                    "ok": True,
                    "changed": True,
                    "clear_buttons": True,
                    "show_alert": False,
                    "toast": f"Đã duyệt {uname} ({role_lbl})",
                    "reply_html": f"✅ <b>Đã duyệt tài khoản {html.escape(uname)}</b> với quyền <b>{role_lbl}</b>{tg_note}",
                }
            if len(parts) == 3 and parts[1] == "reject":
                uname = parts[2].strip()
                ok, info = self.auth_manager.reject_user(uname)
                if not ok:
                    return {
                        "ok": False,
                        "changed": False,
                        "clear_buttons": True,
                        "show_alert": True,
                        "toast": str(info),
                    }
                cid = str(info.get("telegram_chat_id") or "").strip() if isinstance(info, dict) else ""
                if cid and self.telegram.has_token:
                    try:
                        self.telegram.send_message(
                            f"❌ Yêu cầu đăng ký tài khoản <b>{html.escape(uname)}</b> trên Trading Desk 24/7 đã không được phê duyệt.",
                            chat_id=cid,
                            broadcast=False,
                        )
                    except Exception:
                        pass
                return {
                    "ok": True,
                    "changed": True,
                    "clear_buttons": True,
                    "show_alert": False,
                    "toast": f"Đã từ chối {uname}",
                    "reply_html": f"❌ <b>Đã từ chối &amp; xóa yêu cầu đăng ký {html.escape(uname)}</b>.",
                }
            return {
                "ok": False,
                "changed": False,
                "clear_buttons": False,
                "show_alert": True,
                "toast": "Yêu cầu duyệt tài khoản không hợp lệ.",
            }
        if len(parts) != 3 or parts[0] != "ord":
            return {
                "ok": False,
                "changed": False,
                "clear_buttons": False,
                "show_alert": True,
                "toast": "Yêu cầu nút bấm không hợp lệ.",
            }
        action = parts[1].strip().lower()
        try:
            order_id = int(parts[2])
        except ValueError:
            order_id = 0
        if order_id <= 0:
            return {
                "ok": False,
                "changed": False,
                "clear_buttons": False,
                "show_alert": True,
                "toast": "Mã lệnh không hợp lệ.",
            }

        existing = self.orders_store.get_order(order_id)
        live_p: float | None = None
        if existing:
            sym = str(existing["symbol"]).upper()
            with self._lock:
                live_p = self.live_prices.get(sym)
                if live_p is None:
                    live_p = next((float(s.current_price) for s in self.summaries if s.symbol.upper() == sym), None)

        res = self.orders_store.confirm_order_from_telegram(order_id=order_id, action=action, live_price=live_p)
        if res.get("changed"):
            with self._lock:
                self._version += 1
            self.mark_sheet_dirty()
            sheet_configured = AppsScriptWebhookClient.is_configured()
            sheet_sync_note = "Chưa cấu hình Webhook Google Sheet."
            if sheet_configured:
                if self.enable_background:
                    threading.Thread(
                        target=self.sync_bot_state_to_sheet,
                        kwargs={"force_empty": False},
                        name=f"tg-sync-{order_id}",
                        daemon=True,
                    ).start()
                    sheet_sync_note = "Đang đồng bộ ngay lên Google Sheet (Bot So Lenh & Bot Hieu Suat 5 PP)."
                else:
                    sync_out = self.sync_bot_state_to_sheet(force_empty=False)
                    sheet_sync_note = (
                        "Đã đồng bộ ngay lên Google Sheet."
                        if sync_out.get("ok")
                        else f"Lỗi đồng bộ Sheet: {sync_out.get('error', '')}"
                    )
                res["sheet_sync_triggered"] = True

            sym_txt = html.escape(str(res.get("symbol") or ""))
            status_txt = html.escape(str(res.get("status") or ""))
            exit_p = res.get("exit_price")
            pnl = res.get("pnl_usd")
            price_part = f" @ <code>{exit_p}</code>" if exit_p is not None else ""
            pnl_part = f" | PnL: <b>${pnl:+.2f}</b>" if pnl is not None else ""
            res["reply_html"] = (
                f"✅ <b>ĐÃ XÁC NHẬN QUA TELEGRAM — #{order_id} ({sym_txt})</b>\n"
                f"Trạng thái mới: <b>{status_txt}</b>{price_part}{pnl_part}\n"
                f"🌐 Website đã cập nhật Realtime · 📊 {html.escape(sheet_sync_note)}"
            )
        elif res.get("ok") and action == "keep":
            sym_txt = html.escape(str(res.get("symbol") or ""))
            res["reply_html"] = f"👌 Đã chọn giữ nguyên lệnh <b>#{order_id} ({sym_txt})</b>."
        return res

    def get_sheet_sync_status(self) -> dict[str, Any]:
        return {
            "configured": AppsScriptWebhookClient.is_configured(),
            "interval_sec": self.sheet_sync_interval_sec,
            "last_sync_at": self.sheet_last_sync_at,
            "last_restore_at": self.sheet_last_restore_at,
            "last_synced_count": self.sheet_last_synced_count,
            "last_error": self.sheet_last_error,
            "dirty": self._sheet_dirty,
        }

    def mark_sheet_dirty(self) -> None:
        self._sheet_dirty = True

    def restore_bot_state_from_sheet(self, only_if_empty: bool = True, timeout: float = 25.0) -> dict[str, Any]:
        """Restore saved Bot orders, settings, and events from Google Sheet tabs."""
        if not AppsScriptWebhookClient.is_configured():
            return {"ok": False, "configured": False, "restored_orders": 0}
        with self._sheet_sync_lock:
            try:
                client = AppsScriptWebhookClient(timeout=timeout, max_attempts=2, retry_delay_sec=3.0)
                data = client.load_bot_state()
                res = self.orders_store.restore_state(
                    orders=list(data.get("orders") or []),
                    settings=data.get("settings") or None,
                    execution_events=list(data.get("execution_events") or []),
                    only_if_empty=only_if_empty,
                )
                self.sheet_last_restore_at = self._now_local_str()
                self.sheet_last_error = ""
                if res.get("restored_orders", 0) > 0:
                    with self._lock:
                        self._version += 1
                return {"ok": True, "configured": True, **res}
            except Exception as exc:
                self.sheet_last_error = str(exc)
                logger.warning("Failed restoring bot state from Google Sheet: %s", exc)
                return {"ok": False, "configured": True, "error": str(exc), "restored_orders": 0}

    def sync_bot_state_to_sheet(self, force_empty: bool = False, timeout: float = 35.0) -> dict[str, Any]:
        """Push full Bot order journal + 5-strategy leaderboard to Google Sheet."""
        if not AppsScriptWebhookClient.is_configured():
            return {"ok": False, "configured": False, "error": "Chưa cấu hình APPS_SCRIPT_WEBHOOK_URL / APPS_SCRIPT_SECRET."}
        with self._sheet_sync_lock:
            try:
                exported = self.orders_store.export_state()
                now_str = self._now_local_str()
                client = AppsScriptWebhookClient(timeout=timeout, max_attempts=2, retry_delay_sec=4.0)
                res = client.sync_bot_state(
                    orders=exported["orders"],
                    performance=exported["performance"],
                    settings=exported["settings"],
                    execution_events=exported["execution_events"],
                    updated_at_local=now_str,
                    force_empty=force_empty,
                )
                self._sheet_dirty = False
                self._last_sheet_sync_ts = time.time()
                self.sheet_last_sync_at = now_str
                self.sheet_last_synced_count = len(exported["orders"])
                self.sheet_last_error = ""
                with self._lock:
                    self._version += 1
                logger.info(
                    "Synced bot state to Google Sheet (%d orders, skipped_empty=%s)",
                    len(exported["orders"]),
                    bool(res.get("skipped_empty_overwrite")),
                )
                return {
                    "ok": True,
                    "configured": True,
                    "synced_orders": len(exported["orders"]),
                    "synced_at": now_str,
                    "skipped_empty_overwrite": bool(res.get("skipped_empty_overwrite")),
                }
            except Exception as exc:
                self.sheet_last_error = str(exc)
                logger.warning("Failed syncing bot state to Google Sheet: %s", exc)
                return {"ok": False, "configured": True, "error": str(exc)}

    def _sheet_sync_loop(self) -> None:
        self._stop_event.wait(20.0)
        while not self._stop_event.is_set():
            try:
                if AppsScriptWebhookClient.is_configured():
                    elapsed = time.time() - self._last_sheet_sync_ts
                    if (self._sheet_dirty and elapsed >= 8.0) or (elapsed >= self.sheet_sync_interval_sec):
                        self.sync_bot_state_to_sheet(force_empty=False)
            except Exception as exc:
                logger.debug("Sheet sync loop error: %s", exc)
            self._stop_event.wait(15.0)

    def get_health_payload(self) -> dict[str, Any]:
        """Lock-free, zero-allocation health status so cloud liveness probes never time out."""
        return {
            "ok": True,
            "assets_ok": len(self.summaries),
            "assets_total": len(self.config.assets),
            "updated_at_local": self.updated_at_local,
            "price_updated_at_local": self.price_updated_at_local,
            "telegram_configured": self.telegram.is_configured,
            "refresh_in_progress": self._refresh_in_progress,
            "sheet_sync": self.get_sheet_sync_status(),
        }

    def _get_tf_maps_copy(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            out: dict[str, dict[str, Any]] = {}
            for s in self.summaries:
                if s.symbol in self.serialized_assets:
                    out[s.symbol] = self.serialized_assets[s.symbol]
                elif s.symbol in self.asset_snapshots:
                    out[s.symbol] = self.asset_snapshots[s.symbol]
            for sym, val in self.serialized_assets.items():
                out.setdefault(sym, val)
            for sym, val in self.asset_snapshots.items():
                out.setdefault(sym, val)
            return out

    def _process_auto_trades(self) -> list[dict[str, Any]]:
        with self._trade_lock:
            settings = self.orders_store.get_settings()
            if not settings.get("auto_execute", True):
                return []
            with self._lock:
                prices_copy = dict(self.live_prices)
            events = self.orders_store.process_live_executions(prices_copy)
            just_filled_ids = {int(ev["order_id"]) for ev in events if ev.get("event_type") == "AUTO_FILL"}

            if settings.get("auto_soft_sl", True):
                with self._lock:
                    summ_map = {s.symbol: s for s in self.summaries}
                    short_map = {s.symbol: s for s in self.short_summaries}
                    deriv_map = {d.symbol: d for d in self.derivatives}
                tf_maps = self._get_tf_maps_copy()
                active_now = self.orders_store.evaluate_active(prices_copy)
                flt_map = {
                    o.symbol: evaluate_asset_filters(
                        o.symbol,
                        tf_maps.get(o.symbol),
                        deriv_map.get(o.symbol),
                        summ_map.get(o.symbol),
                        short_map.get(o.symbol),
                    )
                    for o in active_now
                    if o.status == "Đang mở"
                }
                for w in evaluate_open_soft_sl(
                    active_now,
                    flt_map,
                    skip_order_ids=just_filled_ids,
                    min_adverse_r=-0.35,
                ):
                    live_p = float(prices_copy.get(w["symbol"]) or 0.0)
                    if live_p > 0:
                        closed_ev = self.orders_store.close_order_soft_sl(w["order_id"], live_p, w["reason"])
                        if closed_ev:
                            events.append(closed_ev)

            if settings.get("auto_trail_pending", True):
                tf_maps = self._get_tf_maps_copy()
                proposals = evaluate_pending_trailing(
                    self.orders_store.list_orders(),
                    prices_copy,
                    tf_maps,
                )
                for p in proposals:
                    trailed = self.orders_store.trail_pending_order(
                        order_id=p["order_id"],
                        new_entry=p["new_entry"],
                        new_sl=p["new_sl"],
                        new_tp1=p["new_tp1"],
                        new_tp2=p["new_tp2"],
                        new_capital_usd=p["new_capital_usd"],
                        detail=p["detail"],
                    )
                    if trailed:
                        events.append(trailed)

            trend_tf_maps = self._get_tf_maps_copy()
            trend_trails = evaluate_open_trend_trailing(
                self.orders_store.list_orders(),
                prices_copy,
                trend_tf_maps,
            )
            for p in trend_trails:
                trailed = self.orders_store.trail_open_order_sl(
                    order_id=p["order_id"],
                    new_sl=p["new_sl"],
                    detail=p["detail"],
                    anchor_price=p.get("live"),
                )
                if trailed:
                    events.append(trailed)

            if settings.get("auto_five_strategies", True):
                cur_orders = self.orders_store.list_orders()
                cur_heat = 0.0
                for _o in cur_orders:
                    if _o.get("status") != "Đang mở":
                        continue
                    _cap = float(_o.get("capital_usd") or 0.0)
                    _ent = float(_o.get("entry") or 0.0)
                    _sl = float(_o.get("sl") or 0.0)
                    if _cap > 0 and _ent > 0 and _sl > 0:
                        cur_heat += _cap * abs(_ent - _sl) / _ent
                max_heat = get_max_portfolio_heat_usd()
                scale_proposals = evaluate_trend_ema_scale_in(
                    cur_orders,
                    trend_tf_maps,
                    prices_copy,
                    open_heat_usd=cur_heat,
                    max_heat_usd=max_heat,
                )
                for p in scale_proposals:
                    dec = 0 if p["symbol"] == "FPT" else 2
                    scale_order = self.orders_store.create_order(
                        {
                            "symbol": p["symbol"],
                            "timeframe": p.get("timeframe", "1D"),
                            "direction": f"{p['direction']} / [TREND_EMA_1D · 40% Booster]",
                            "status": "Đang mở",
                            "entry": p["entry"],
                            "sl": p["sl"],
                            "tp1": p["tp1"],
                            "tp2": p["tp2"],
                            "capital_usd": p["capital_usd"],
                            "note": (
                                f"[TREND_EMA_1D | BOOSTER_40 | Nạp nốt 40% từ Core #{p['core_order_id']} | "
                                f"Risk ${p['risk_usd']:.0f}/$10k] {p['booster_label']} | "
                                f"SL {p['sl_pct']:.1f}% (>=1.8x ATR), TP1=1.5R (50%+BE), TP2=5.5R Trailing"
                            ),
                            "is_auto": True,
                            "strategy": "TREND_EMA_1D",
                        }
                    )
                    scale_ev = self.orders_store.record_execution_event(
                        order_id=int(scale_order["id"]),
                        symbol=p["symbol"],
                        event_type="AUTO_SCALE_IN_40",
                        price=p["entry"],
                        pnl_usd=None,
                        detail=(
                            f"[TREND_EMA_1D · Nạp nốt 40% Booster từ Core #{p['core_order_id']}] "
                            f"{p['direction']} @ {p['entry']:.{dec}f} | Cụm nến: {p['booster_label']} | "
                            f"SL {p['sl']:.{dec}f} | TP1 {p['tp1']:.{dec}f} | Risk +${p['risk_usd']:.0f}"
                        ),
                    )
                    events.append(scale_ev)

            if events:
                with self._lock:
                    self._version += 1
                self.mark_sheet_dirty()
                for ev in events:
                    logger.info("Auto-execution event: %s", ev)
                    self._notify_execution_event(ev)
            return events

    def _evaluate_auto_signals(self) -> list[dict[str, Any]]:
        with self._trade_lock:
            return self._evaluate_auto_signals_locked()

    def _is_data_fresh_for_auto_trade(self, max_age_min: float = 30.0) -> tuple[bool, str]:
        """Reject auto-trading on stale chart snapshots (>30m old) to prevent phantom-price entries."""
        raw_ts = (self.updated_at_local or "").strip()
        if not raw_ts:
            return False, "chưa có dữ liệu đồ thị mới"
        try:
            tz = ZoneInfo(self.config.timezone)
            dt = datetime.strptime(raw_ts[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz)
            age_min = (datetime.now(tz) - dt).total_seconds() / 60.0
            if age_min > max_age_min:
                return False, f"dữ liệu đồ thị đã cũ {age_min:.0f} phút (>{max_age_min:.0f}p)"
            return True, ""
        except Exception:
            return False, f"không đọc được thời gian cập nhật ({raw_ts})"

    def _evaluate_auto_signals_locked(self) -> list[dict[str, Any]]:
        settings = self.orders_store.get_settings()
        # Only the 5 core trading methods execute auto-orders across timeframes
        # (15M/30M/1H short, 4H, 1D, 1W, 1M). Timeframes are parameters/notes, not methods.
        run_five = bool(settings.get("auto_five_strategies", True))
        if not run_five:
            return []

        fresh_ok, stale_reason = self._is_data_fresh_for_auto_trade(max_age_min=30.0)
        if not fresh_ok:
            logger.info("Skipping auto-signal scan (Stale Data Guard): %s", stale_reason)
            return []

        with self._lock:
            prices_copy = dict(self.live_prices)
            summaries_copy = list(self.summaries)
            short_by_sym = {s.symbol: s for s in self.short_summaries}
            deriv_by_sym = {d.symbol: d for d in self.derivatives}
        tf_maps = self._get_tf_maps_copy()

        all_orders = self.orders_store.list_orders()
        active = self.orders_store.evaluate_active(prices_copy)
        perf = self.orders_store.summarize_performance()
        gov = assess_portfolio_context(
            perf=perf,
            all_orders=all_orders,
            active_orders=active,
            base_4h_risk=self.config.fixed_risk_usd,
            base_short_risk=self.config.short_fixed_risk_usd,
            tz_name=self.config.timezone,
            cb_reset_at=str(settings.get("circuit_breaker_reset_at", "") or ""),
        )
        if gov.circuit_breaker_active:
            logger.info("Bot paused by Circuit Breaker (%d consecutive losses today).", gov.consecutive_losses_today)
            return []

        max_pos = int(settings.get("max_open_positions", 10))
        active_syms = {o.symbol for o in active}
        strat_counts: dict[str, int] = {}
        for o in active:
            if o.strategy:
                strat_counts[o.strategy] = strat_counts.get(o.strategy, 0) + 1
        max_per_strat = {
            t["strategy"]: int(t.get("max_positions", 1))
            for t in PORTFOLIO_ALLOCATION_10K.get("tiers", [])
        }
        open_risk = gov.open_heat_usd
        corr_dirs = set(gov.active_correlated_directions)
        active_ai_shorts = 0
        active_ai_short_risk = 0.0
        for o in active:
            if o.symbol in AI_SHORT_BASKET_SYMBOLS and str(o.direction or "").upper().startswith("SHORT"):
                active_ai_shorts += 1
                if o.capital_usd and o.entry > 0:
                    active_ai_short_risk += float(o.capital_usd) * abs(float(o.entry) - float(o.sl)) / float(o.entry)
        created_events: list[dict[str, Any]] = []

        # 0. High-Probability 7-Method Auto-Bot calibrated for $10,000 portfolio
        # Enforces SL >= 1.8x ATR and per-strategy risk weighting ($100/$80/$75/$50/$35)
        if run_five:
            strat_risk = min(gov.effective_4h_risk_usd, 50.0) if gov.downscaled_to_50 else gov.effective_4h_risk_usd
            summ_map = {s.symbol: s for s in summaries_copy}
            five_signals = scan_five_strategies(
                summaries=summaries_copy,
                derivatives=list(deriv_by_sym.values()),
                tf_maps=tf_maps,
                live_prices=prices_copy,
                risk_usd=strat_risk,
            )
            for sig in five_signals:
                if len(active_syms) >= max_pos:
                    break
                sym = sig["symbol"]
                st_code = sig["strategy"]
                cap_for_strat = max_per_strat.get(st_code, 1)
                if cap_for_strat <= 0 or sym in active_syms or strat_counts.get(st_code, 0) >= cap_for_strat:
                    continue
                if st_code in {"SFP", "MEAN_REV"}:
                    s1d_snap = (tf_maps.get(sym) or {}).get("1D")
                    atr_1d_val = s1d_snap.get("atr_pct") if isinstance(s1d_snap, dict) else getattr(s1d_snap, "atr_pct", None)
                    if atr_1d_val is not None and float(atr_1d_val) >= 4.5:
                        continue
                is_long = sig["direction"] == "Long"
                dir_key = "LONG" if is_long else "SHORT"
                if sym in CORRELATED_CRYPTO_BASKET and dir_key in corr_dirs:
                    continue
                s_cat = summ_map[sym].category if sym in summ_map else "us_stock"
                tactic_ok, tactic_reason = evaluate_symbol_tactic_gate(
                    sig,
                    tf_maps.get(sym) or {},
                    category=s_cat,
                    enforce_soft_blocks=True,
                )
                if not tactic_ok:
                    logger.info("Skipping %s [%s] by tactic gate: %s", sym, st_code, tactic_reason)
                    continue
                flt = evaluate_asset_filters(sym, tf_maps.get(sym), deriv_by_sym.get(sym), summ_map.get(sym), short_by_sym.get(sym))
                if st_code not in {"SFP", "MEAN_REV", "ORDERFLOW"} and ((not is_long and flt.block_short) or (is_long and flt.block_long_chase)):
                    continue
                sig_risk = float(sig.get("risk_usd") or strat_risk)
                is_core_split = st_code == "TREND_EMA_1D"
                is_asym_short = is_core_split and float(sig.get("asym_scale") or 1.0) < 0.99
                eff_risk = round(sig_risk * 0.60, 2) if is_core_split else sig_risk
                eff_cap = round(float(sig["capital_usd"]) * 0.60, 2) if is_core_split else float(sig["capital_usd"])
                if is_core_split:
                    dir_tag = "TREND_EMA_1D · Asym 50S · 60% Core" if is_asym_short else "TREND_EMA_1D · 60% Core"
                    eff_dir = f"{sig['direction']} / [{dir_tag}]"
                else:
                    eff_dir = f"{sig['direction']} / [{st_code}]"
                core_tag = (
                    " | [CORE_60: Vào 60% khi đóng 1D EMA20/50, chờ nạp 40% nếu có 1D Marubozu Vol>1.3x hoặc 4H Shooting Star/Bullish SFP]"
                    if is_core_split
                    else ""
                )
                if open_risk + eff_risk > gov.max_heat_usd:
                    continue
                if (not is_long) and sym in AI_SHORT_BASKET_SYMBOLS:
                    if active_ai_shorts >= MAX_CONCURRENT_AI_SHORTS or (active_ai_short_risk + eff_risk) > MAX_AI_SHORT_RISK_USD:
                        logger.info(
                            "Skipping AI Short %s by Dot-com basket cap (count=%d/%d, risk=%.1f/%.1f)",
                            sym, active_ai_shorts, MAX_CONCURRENT_AI_SHORTS, active_ai_short_risk, MAX_AI_SHORT_RISK_USD,
                        )
                        continue
                live_p = float(prices_copy.get(sym) or 0.0)
                if live_p > 0 and abs(float(sig["entry"]) - live_p) / live_p > 0.015:
                    logger.info("Skipping %s [%s] entry %.4f due to >1.5%% deviation from live %.4f", sym, st_code, float(sig["entry"]), live_p)
                    continue
                dec = 0 if sym == "FPT" else 2
                tf_note = sig.get("timeframe_note") or describe_timeframe_note(sig.get("timeframe", "4H"))
                tactic_txt = str(sig.get("tactic_note") or get_symbol_strategy_profile(sym, s_cat).get("note") or "")
                tp1_lbl = (
                    "TP1=1.5R (50%+BE), TP2=5R+ Trailing"
                    if st_code in {"TREND_EMA_1D", "DONCHIAN_1D"}
                    else "TP1=1.0R (50%+BE)"
                )
                order = self.orders_store.create_order(
                    {
                        "symbol": sym,
                        "timeframe": sig["timeframe"],
                        "direction": eff_dir,
                        "status": "Đang mở",
                        "entry": sig["entry"],
                        "sl": sig["sl"],
                        "tp1": sig["tp1"],
                        "tp2": sig["tp2"],
                        "capital_usd": eff_cap,
                        "note": (
                            f"[{st_code} | Khung sử dụng: {tf_note} | Risk ${eff_risk:.0f}/$10k] {sig['label']} | "
                            f"{sig['reason']} | SL {sig['sl_pct']:.1f}% (>=1.8x ATR), {tp1_lbl}"
                            + core_tag
                            + (f" | [Chiến thuật mã: {tactic_txt}]" if tactic_txt else "")
                        ),
                        "is_auto": True,
                        "strategy": st_code,
                    }
                )
                ev = self.orders_store.record_execution_event(
                    order_id=int(order["id"]),
                    symbol=sym,
                    event_type="AUTO_SIGNAL_FIVE",
                    price=sig["entry"],
                    pnl_usd=None,
                    detail=(
                        f"[{st_code}{' · 60% Core' if is_core_split else ''} · {tf_note}] {sig['direction']} @ {sig['entry']:.{dec}f} | "
                        f"SL {sig['sl']:.{dec}f} ({sig['sl_pct']:.1f}%) | TP1 {sig['tp1']:.{dec}f} | Risk ${eff_risk:.0f} | {sig['reason']}"
                    ),
                )
                created_events.append(ev)
                self._notify_execution_event(ev)
                active_syms.add(sym)
                strat_counts[st_code] = strat_counts.get(st_code, 0) + 1
                if sym in CORRELATED_CRYPTO_BASKET:
                    corr_dirs.add(dir_key)
                if (not is_long) and sym in AI_SHORT_BASKET_SYMBOLS:
                    active_ai_shorts += 1
                    active_ai_short_risk += eff_risk
                open_risk += eff_risk

        # Note: Legacy standalone MULTI_TF_4H & SHORT_15M_1H bots are retired;
        # timeframes (15M/30M/1H, 4H, 1D, 1W, 1M) are scanned inside the 5 core methods above.

        if created_events:
            with self._lock:
                self._version += 1
            self.mark_sheet_dirty()
        return created_events

    def _compute_bot_insight_locked(self) -> dict[str, Any]:
        prices = dict(self.live_prices)
        all_orders = self.orders_store.list_orders()
        active_orders = self.orders_store.evaluate_active(prices)
        perf = self.orders_store.summarize_performance()
        settings = self.orders_store.get_settings()
        tf_maps = self._get_tf_maps_copy()
        return build_bot_insight(
            summaries=list(self.summaries),
            short_summaries=list(self.short_summaries),
            derivatives=list(self.derivatives),
            tf_maps=tf_maps,
            live_prices=prices,
            perf=perf,
            all_orders=all_orders,
            active_orders=active_orders,
            base_4h_risk=self.config.fixed_risk_usd,
            base_short_risk=self.config.short_fixed_risk_usd,
            tz_name=self.config.timezone,
            cb_reset_at=str(settings.get("circuit_breaker_reset_at", "") or ""),
        )

    def _evaluate_and_dispatch_alerts(self) -> None:
        if not self.telegram.is_configured:
            return
        with self._lock:
            prices_copy = dict(self.live_prices)
            insight = self._compute_bot_insight_locked()
        active = self.orders_store.evaluate_active(prices_copy)
        decisions = self.dedup.evaluate(active)
        for d in decisions:
            try:
                self.telegram.send_message(d.message, reply_markup=d.reply_markup)
                with self._lock:
                    self.last_telegram_alerts.insert(
                        0,
                        {"time": self._now_local_str(), "level": d.level, "order_key": d.order_key},
                    )
                    self.last_telegram_alerts = self.last_telegram_alerts[:20]
            except Exception as exc:
                logger.warning("Failed sending Telegram alert (%s): %s", d.level, exc)

        # Deduplicated Soft SL & BTC Spot DCA alerts (30 min cooldown)
        now_ts = time.time()
        for w in insight.get("soft_sl_warnings", []):
            key = f"SOFT_SL:{w['order_id']}:{w['level']}"
            if now_ts - self._strategy_alert_ts.get(key, 0.0) >= 1800.0:
                self._strategy_alert_ts[key] = now_ts
                oid = int(w.get("order_id") or 0)
                self._notify_execution_event(
                    {
                        "event_type": "SOFT_SL_WARNING",
                        "symbol": w["symbol"],
                        "order_id": oid,
                        "detail": f"{w['reason']}\n👉 {w['action']}",
                    },
                    reply_markup=build_order_alert_keyboard(oid, "SOFT_SL_WARNING"),
                )
        dca = insight.get("btc_dca") or {}
        if dca.get("active"):
            key = f"SPOT_DCA:{dca.get('zone_price')}"
            if now_ts - self._strategy_alert_ts.get(key, 0.0) >= 3600.0:
                self._strategy_alert_ts[key] = now_ts
                self._notify_execution_event(
                    {
                        "event_type": "SPOT_DCA_ALERT",
                        "symbol": "BTC",
                        "order_id": 0,
                        "detail": dca.get("message", ""),
                    }
                )

    def _analysis_loop(self) -> None:
        self._stop_event.wait(3.0)
        while not self._stop_event.is_set():
            try:
                self.run_full_refresh()
                self._maybe_send_scheduled_ai_briefing()
            except Exception as exc:
                logger.error("Unhandled error in analysis loop: %s", exc)
            self._stop_event.wait(self.analysis_interval_sec)

    def _price_loop(self) -> None:
        # Short initial delay so startup fast price fetch doesn't fight initial boot.
        self._stop_event.wait(2.0)
        while not self._stop_event.is_set():
            try:
                self.refresh_fast_prices_once()
            except Exception as exc:
                logger.debug("Fast price loop error: %s", exc)
            self._stop_event.wait(self.fast_interval_sec)

    def get_year_end_review(self) -> dict[str, Any]:
        with self._lock:
            perf = self.orders_store.summarize_performance()
            all_orders = self.orders_store.list_orders()
            summaries = list(self.summaries)
            macro_snaps = dict(self.macro_snapshots)
        return build_year_end_2026_review(
            perf=perf,
            all_orders=all_orders,
            summaries=summaries,
            macro_snapshots=macro_snaps,
            tz_name=self.config.timezone,
        )

    def maybe_dispatch_yearend_2026_review(self, now_override: datetime | None = None) -> bool:
        tz = ZoneInfo(self.config.timezone)
        if now_override is not None:
            now = now_override.replace(tzinfo=tz) if now_override.tzinfo is None else now_override.astimezone(tz)
        else:
            now = datetime.now(tz)
        cutoff = datetime(2026, 12, 31, 23, 55, tzinfo=tz)
        settings = self.orders_store.get_settings()
        if now < cutoff or settings.get("yearend_2026_sent") or not self.telegram.is_configured:
            return False
        try:
            review = self.get_year_end_review()
            msg = format_year_end_review_html(review)
            self.telegram.send_message(msg)
            self.orders_store.update_settings({"yearend_2026_sent": now.strftime("%Y-%m-%d %H:%M:%S")})
            self.mark_sheet_dirty()
            return True
        except Exception as exc:
            logger.warning("Failed dispatching 2026 year-end review to Telegram: %s", exc)
            return False

    def get_bot_state(self) -> dict[str, Any]:
        with self._lock:
            active_orders = self.orders_store.evaluate_active(dict(self.live_prices))
            return {
                "updated_at_local": self.price_updated_at_local or self.updated_at_local,
                "summaries": list(self.summaries),
                "short_summaries": list(self.short_summaries),
                "active_orders": active_orders,
                "sentiment": self.sentiment,
                "macro_snapshots": dict(self.macro_snapshots),
                "asset_snapshots": dict(self.asset_snapshots),
                "bot_insight": self._compute_bot_insight_locked(),
                "performance": asdict(self.orders_store.summarize_performance()),
                "year_end_review": self.get_year_end_review(),
            }

    def get_snapshot_payload(self) -> dict[str, Any]:
        with self._lock:
            prices = dict(self.live_prices)
            active_orders = self.orders_store.evaluate_active(prices)
            perf = self.orders_store.summarize_performance()
            avg_score = round(sum(s.weighted_score for s in self.summaries) / len(self.summaries), 1) if self.summaries else 0.0
            avg_short = (
                round(sum(s.short_weighted_score for s in self.short_summaries) / len(self.short_summaries), 1)
                if self.short_summaries
                else 0.0
            )

            total_risk = 0.0
            total_unreal_pnl = 0.0
            open_notional = 0.0
            pending_notional = 0.0
            open_cnt = 0
            pending_cnt = 0
            for o in active_orders:
                cap = float(o.capital_usd or 0.0)
                if o.status == "Đang mở":
                    open_cnt += 1
                    open_notional += cap
                    if o.capital_usd and o.entry > 0:
                        total_risk += o.capital_usd * abs(o.entry - o.sl) / o.entry
                    if o.unrealized_pnl_usd is not None:
                        total_unreal_pnl += o.unrealized_pnl_usd
                elif o.status == "Chờ khớp":
                    pending_cnt += 1
                    pending_notional += cap

            # Attach market_state and compact 24-bar 1H sparkline closes per asset
            us_syms = {a.symbol for a in self.config.assets if a.category == "us_stock"}
            live_us_state = get_us_23x5_session_state()
            market_states: dict[str, str] = {}
            sparklines: dict[str, list[float]] = {}
            for sym, tf_map in self.serialized_assets.items():
                ref = tf_map.get("15M") or tf_map.get("1H") or tf_map.get("4H") or {}
                raw_ms = str(ref.get("market_state") or "")
                if sym in us_syms and raw_ms in {"", "CLOSED", "POST", "PRE", "REGULAR", "OVERNIGHT (23/5)"}:
                    market_states[sym] = live_us_state
                else:
                    market_states[sym] = raw_ms
                spark_ref = tf_map.get("1H") or tf_map.get("15M") or tf_map.get("4H") or {}
                candles = spark_ref.get("candles") or []
                sparklines[sym] = [round(float(c["close"]), 4) for c in candles[-24:] if c.get("close") is not None]

            macros_compact = []
            for macro in self.config.macro_assets:
                tf_map = self.serialized_macros.get(macro.symbol) or {}
                snap = tf_map.get("1H") or tf_map.get("1D") or tf_map.get("15M")
                if snap:
                    macros_compact.append(
                        {
                            "symbol": macro.symbol,
                            "name": macro.name,
                            "currency": macro.currency,
                            "timeframe": snap.get("timeframe"),
                            "close": snap.get("close"),
                            "change_pct": snap.get("change_pct"),
                            "rsi14": snap.get("rsi14"),
                            "structure": snap.get("structure"),
                            "tf_score": snap.get("tf_score"),
                            "candle_time_local": snap.get("candle_time_local"),
                            "source": snap.get("source"),
                        }
                    )

            bot_insight = self._compute_bot_insight_locked()
            max_heat_usd = get_max_portfolio_heat_usd()
            return {
                "version": self._version,
                "updated_at_local": self.updated_at_local,
                "price_updated_at_local": self.price_updated_at_local,
                "refresh_in_progress": self._refresh_in_progress,
                "assets_total": len(self.config.assets),
                "assets_ok": len(self.summaries),
                "avg_score": avg_score,
                "overall_rating": rate_5_tier(avg_score),
                "avg_short_score": avg_short,
                "overall_short_rating": rate_5_tier(avg_short),
                "fixed_risk_usd": self.config.fixed_risk_usd,
                "short_fixed_risk_usd": self.config.short_fixed_risk_usd,
                "live_prices": prices,
                "market_states": market_states,
                "sparklines": sparklines,
                "summaries": [asdict(s) for s in self.summaries],
                "short_summaries": [asdict(s) for s in self.short_summaries],
                "derivatives": [asdict(d) for d in self.derivatives],
                "sentiment": asdict(self.sentiment) if self.sentiment else None,
                "macros": macros_compact,
                "active_orders": [asdict(o) for o in active_orders],
                "all_orders": self.orders_store.list_orders(),
                "execution_events": self.orders_store.list_execution_events(limit=25),
                "settings": self.orders_store.get_settings(),
                "performance": asdict(perf),
                "bot_insight": bot_insight,
                "portfolio_heat": {
                    "open_risk_usd": round(total_risk, 2),
                    "max_risk_usd": max_heat_usd,
                    "heat_pct": round((total_risk / max_heat_usd) * 100.0, 1),
                    "open_notional_usd": round(open_notional, 2),
                    "pending_notional_usd": round(pending_notional, 2),
                    "total_notional_usd": round(open_notional + pending_notional, 2),
                    "unrealized_pnl_usd": round(total_unreal_pnl, 2),
                    "open_count": open_cnt,
                    "pending_count": pending_cnt,
                },
                "telegram": {
                    "configured": self.telegram.is_configured,
                    "has_token": self.telegram.has_token,
                    "bot_username": self.bot_poller.bot_username,
                    "last_error": self.bot_poller.last_error,
                    "recent_alerts": list(self.last_telegram_alerts[:5]),
                },
                "gemini": self.gemini.get_status(),
                "sheet_sync": self.get_sheet_sync_status(),
                "errors": list(self.errors),
            }

    def get_asset_detail(self, symbol: str) -> dict[str, Any] | None:
        sym = symbol.upper()
        with self._lock:
            tf_map = self.serialized_assets.get(sym)
            summary = next((asdict(s) for s in self.summaries if s.symbol == sym), None)
            short_s = next((asdict(s) for s in self.short_summaries if s.symbol == sym), None)
            if not tf_map and not summary:
                return None
            return {
                "symbol": sym,
                "live_price": self.live_prices.get(sym),
                "updated_at_local": self.updated_at_local,
                "summary": summary,
                "short_summary": short_s,
                "timeframes": tf_map or {},
            }

    def build_gemini_prompt(self) -> str:
        """Build a clean, copy-ready Vietnamese market briefing for Gemini."""
        snap = self.get_snapshot_payload()
        lines = [
            f"Dữ liệu thị trường Realtime lúc {snap['price_updated_at_local'] or snap['updated_at_local']} GMT+7 "
            f"(Đồ thị đầy đủ: {snap['updated_at_local']} GMT+7):",
            f"- Điểm TB {len(snap.get('summaries', []))} mã: {snap['avg_score']:+.1f} ({snap['overall_rating']}) | Khung ngắn: {snap['avg_short_score']:+.1f}",
        ]
        bi = snap.get("bot_insight") or {}
        gov = bi.get("governance") or {}
        pc = bi.get("primary_call")
        dca = bi.get("btc_dca") or {}
        if gov:
            lines.append(
                f"- PortfolioContext: Risk 4H hiện tại ${gov.get('effective_4h_risk_usd', 100):.0f} "
                f"({gov.get('downscale_reason', '')}) | Circuit Breaker: "
                f"{'ĐANG NGẮT MẠCH 24H' if gov.get('circuit_breaker_active') else 'An toàn'} "
                f"({gov.get('consecutive_losses_today', 0)} SL liên tiếp hôm nay)"
            )
        if pc:
            lines.append(
                f"- KÈO CHỦ ĐẠO (Primary Call): {pc['direction']} {pc['symbol']} ({pc['rating']} {pc['weighted_score']:+.1f}) | "
                f"{pc['entry_text']} | SL {pc['sl']} ({pc['sl_pct']:.1f}%) | TP1 {pc['tp1']} | TP2 {pc['tp2']} | "
                f"Flip: {pc['flip_trigger']}"
            )
        if dca.get("message"):
            lines.append(f"- Spot DCA BTC: {dca['message']}")
        sent = snap.get("sentiment")
        if sent and sent.get("fear_greed_value") is not None:
            lines.append(
                f"- Fear & Greed: {sent['fear_greed_value']} ({sent['fear_greed_label']}) | BTC.D: {sent.get('btc_dominance_pct', 0):.2f}%"
            )
        macro_txt = " | ".join(
            f"{m['symbol']}: {m['close']:.2f} ({m['change_pct']:+.2f}%)"
            for m in snap.get("macros", [])
            if m.get("close") is not None and m.get("change_pct") is not None
        )
        if macro_txt:
            lines.append(f"- Vĩ mô: {macro_txt}")

        lines.append(f"\n1. MA TRẬN {len(snap.get('summaries', []))} MÃ (Đa khung + Khung ngắn):")
        short_by_sym = {s["symbol"]: s for s in snap.get("short_summaries", [])}
        for s in snap.get("summaries", []):
            sh = short_by_sym.get(s["symbol"], {})
            state = snap.get("market_states", {}).get(s["symbol"], "")
            vr1d = s.get("vol_ratio_1d")
            dv1d = s.get("dollar_vol_1d")
            vol_txt = ""
            if dv1d is not None and dv1d > 0:
                dv_s = f"${dv1d / 1e9:.2f}B" if dv1d >= 1e9 else (f"${dv1d / 1e6:.1f}M" if dv1d >= 1e6 else f"${dv1d / 1e3:.0f}K")
                vol_txt = f" | Vol 1D: {dv_s}" + (f" ({vr1d:.2f}x)" if vr1d is not None else "")
            elif vr1d is not None:
                vol_txt = f" | VolR 1D: {vr1d:.2f}x"
            lines.append(
                f"- {s['symbol']} [{state}]: Giá {s['current_price']:.2f} {s['currency']} | "
                f"1D {s['change_1d_pct']:+.2f}%{vol_txt} | Điểm {s['weighted_score']:+.1f} ({s['rating_5_tier']}) | "
                f"Ngắn 15p-1H: {sh.get('short_weighted_score', 0):+.1f} | "
                f"RSI 4H: {s.get('rsi_4h') or 'N/A'} | HT/KC: {s.get('support_near')}/{s.get('resistance_near')} | "
                f"Trigger 1H: {s.get('trigger_1h')}"
                if s.get("change_1d_pct") is not None
                else f"- {s['symbol']} [{state}]: Giá {s['current_price']:.2f}{vol_txt} | Điểm {s['weighted_score']:+.1f} ({s['rating_5_tier']})"
            )

        lines.append("\n2. LỆNH ĐANG MỞ & PORTFOLIO HEAT:")
        heat = snap["portfolio_heat"]
        lines.append(
            f"- Portfolio Heat: ${heat['open_risk_usd']:.2f} / ${heat['max_risk_usd']:.0f} ({heat['heat_pct']:.1f}%) | "
            f"Tổng vị thế mở: ${heat.get('open_notional_usd', 0):,.0f} (Chờ: ${heat.get('pending_notional_usd', 0):,.0f}) | "
            f"PnL tạm tính: ${heat['unrealized_pnl_usd']:+.2f} | Mở: {heat['open_count']}, Chờ: {heat['pending_count']}"
        )
        for o in snap.get("active_orders", []):
            lines.append(
                f"- {o['symbol']} ({o['timeframe']}) {o['direction']} [{o['status']}]: "
                f"Entry {o['entry']} | SL {o['sl']} | TP1 {o['tp1']} | Live {o['live_price']} | "
                f"PnL ${o['unrealized_pnl_usd'] or 0:+.2f} ({o['unrealized_r'] or 0:+.2f}R) | {o['alert']}"
            )

        lines.append(
            "\nYêu cầu phân tích theo quản trị rủi ro cố định $100 (4H/1D) hoặc $50 (15M-1H): "
            "Đánh giá lệnh đang mở có cần dời SL/chốt lời hay không, và chỉ ra tối đa 1-2 kèo R:R >= 2.0 (hoặc khuyến nghị đứng ngoài)."
        )
        return "\n".join(lines)

    def build_asset_gemini_prompt(self, symbol: str) -> str:
        """Build a focused single-asset technical + portfolio prompt for Gemini."""
        sym = symbol.strip().upper()
        detail = self.get_asset_detail(sym)
        if not detail or not detail.get("summary"):
            raise KeyError(f"Không tìm thấy dữ liệu cho mã {sym}")

        snap = self.get_snapshot_payload()
        s = detail["summary"]
        sh = detail.get("short_summary") or {}
        tfs = detail.get("timeframes") or {}
        live_p = detail.get("live_price") or s.get("current_price")
        market_state = snap.get("market_states", {}).get(sym, "")
        prof = get_symbol_strategy_profile(sym, s.get("category", ""))

        lines = [
            f"Phân tích chuyên sâu mã {sym} ({s.get('name', sym)}) lúc {snap['price_updated_at_local'] or snap['updated_at_local']} GMT+7:",
            f"- Trạng thái phiên: {market_state or 'N/A'} | Giá live: {live_p} {s.get('currency', 'USD')} | 1H: {s.get('change_1h_pct')}% | 1D: {s.get('change_1d_pct')}%",
            f"- Hội tụ đa khung: {s.get('weighted_score', 0):+.1f} ({s.get('rating_5_tier', 'N/A')}) | Khung ngắn 15p-1H: {sh.get('short_weighted_score', 0):+.1f} ({sh.get('short_rating', 'N/A')})",
            f"- Điểm thành phần: 1M={s.get('score_1m')} | 1W={s.get('score_1w')} | 1D={s.get('score_1d')} | 4H={s.get('score_4h')} | 1H={s.get('score_1h')}",
            f"- RSI 4H={s.get('rsi_4h')} | RSI 1D={s.get('rsi_1d')} | EMA20(4H)={s.get('ema20_4h')} | VolR 1D={s.get('vol_ratio_1d')}x | DollarVol 1D=${s.get('dollar_vol_1d') or 0:,.0f}",
            f"- Hỗ trợ gần: {s.get('support_near')} | Kháng cự gần: {s.get('resistance_near')} | Trigger 1H: {s.get('trigger_1h')}",
            f"- Gợi ý Risk $100: SL {s.get('suggested_sl_pct')}% | Vốn ${s.get('suggested_position_usd')} | TP1={s.get('tp1_price')} | TP2={s.get('tp2_price')}",
            f"- Chiến thuật tối ưu Backtest: Ưu tiên {', '.join(prof.get('preferred') or ())} | Chặn: {', '.join(prof.get('blocked') or ()) or 'Không'} | Ghi chú: {prof.get('note', '')}",
        ]
        if sh:
            lines.append(
                f"- Khung ngắn chi tiết: 15M={sh.get('score_15m')} (RSI {sh.get('rsi_15m')}), "
                f"30M={sh.get('score_30m')}, 1H={sh.get('score_1h')} (RSI {sh.get('rsi_1h')}), "
                f"S1/R1(1H)={sh.get('s1_1h')}/{sh.get('r1_1h')} | Tín hiệu: {sh.get('short_signal')}"
            )
        for tf_name in ("1D", "4H", "1H", "15M"):
            tf_obj = tfs.get(tf_name)
            if tf_obj:
                lines.append(
                    f"  · [{tf_name}] Close={tf_obj.get('close')} | EMA20={tf_obj.get('ema20')} | EMA50={tf_obj.get('ema50')} | "
                    f"RSI14={tf_obj.get('rsi14')} | ADX={tf_obj.get('adx14')} | VolR={tf_obj.get('vol_ratio')} | Struct={tf_obj.get('structure')}"
                )

        sym_orders = [o for o in snap.get("active_orders", []) if str(o.get("symbol", "")).upper() == sym]
        if sym_orders:
            lines.append("\nLệnh đang mở / chờ khớp của mã này:")
            for o in sym_orders:
                lines.append(
                    f"- #{o['row_num']} ({o['timeframe']}) {o['direction']} [{o['status']}]: "
                    f"Entry={o['entry']} | SL={o['sl']} | TP1={o['tp1']} | TP2={o['tp2']} | "
                    f"Live={o['live_price']} | PnL=${o.get('unrealized_pnl_usd') or 0:+.2f} ({o.get('unrealized_r') or 0:+.2f}R) | {o.get('alert')}"
                )
        else:
            lines.append("\nHiện chưa có lệnh mở/chờ nào cho mã này.")

        sent = snap.get("sentiment") or {}
        heat = snap.get("portfolio_heat") or {}
        lines.append(
            f"\nBối cảnh chung: Điểm TB {len(snap.get('summaries', []))} mã={snap.get('avg_score', 0):+.1f} ({snap.get('overall_rating')}) | "
            f"F&G={sent.get('fear_greed_value')} ({sent.get('fear_greed_label')}) | "
            f"Portfolio Heat=${heat.get('open_risk_usd', 0):.0f}/${heat.get('max_risk_usd', 1000):.0f}."
        )
        return "\n".join(lines)

    def run_ai_market_analysis(self, force: bool = False) -> dict[str, Any]:
        """Run full-market Gemini AI analysis grounded on current live snapshot."""
        prompt = self.build_gemini_prompt()
        res = self.gemini.generate(
            prompt,
            cache_key="market",
            system_instruction=MARKET_SYSTEM_INSTRUCTION,
            max_output_tokens=2400,
            force=force,
            cache_ttl_sec=180.0,
        )
        res["scope"] = "market"
        res["symbol"] = None
        return res

    def run_ai_asset_analysis(self, symbol: str, force: bool = False) -> dict[str, Any]:
        """Run single-asset Gemini AI analysis grounded on current live snapshot."""
        sym = symbol.strip().upper()
        prompt = self.build_asset_gemini_prompt(sym)
        res = self.gemini.generate(
            prompt,
            cache_key=f"asset:{sym}",
            system_instruction=ASSET_SYSTEM_INSTRUCTION,
            max_output_tokens=1600,
            force=force,
            cache_ttl_sec=120.0,
        )
        res["scope"] = "asset"
        res["symbol"] = sym
        return res

    def handle_telegram_ai_command(self, symbol: str | None = None) -> str:
        """Handle Telegram `/ai` and `/ai <SYMBOL>` commands cleanly."""
        if not self.gemini.is_configured:
            return "⚠️ Chưa cấu hình <code>GEMINI_API_KEY</code> trên máy chủ."
        try:
            if symbol:
                sym = symbol.strip().upper()
                res = self.run_ai_asset_analysis(sym, force=False)
                header = f"🤖 <b>GEMINI AI SOI MÃ {html.escape(sym)}</b> ({html.escape(res['generated_at'])} GMT+7)"
            else:
                res = self.run_ai_market_analysis(force=False)
                header = f"🤖 <b>BẢN TIN PHÂN TÍCH AI TOÀN THỊ TRƯỜNG</b> ({html.escape(res['generated_at'])} GMT+7)"
            body = markdown_to_telegram_html(res["text"])
            cache_tag = " · cache" if res.get("cached") else ""
            footer = f"\n\n<i>Model: {html.escape(res['model'])}{cache_tag} · Hôm nay: {res['calls_today']} lượt</i>"
            return f"{header}\n\n{body}{footer}"
        except KeyError as exc:
            return f"⚠️ {html.escape(str(exc).strip(chr(39)))}"
        except Exception as exc:
            logger.warning("Telegram /ai command failed: %s", exc)
            return f"⚠️ Không gọi được Gemini AI lúc này: <code>{html.escape(str(exc)[:220])}</code>"

    def send_ai_briefing_to_telegram(
        self,
        title: str = "BẢN TIN PHÂN TÍCH AI",
        force: bool = True,
    ) -> dict[str, Any]:
        """Generate AI market briefing and push to Telegram."""
        if not self.telegram.is_configured:
            raise ValueError("Chưa cấu hình TELEGRAM_BOT_TOKEN và TELEGRAM_CHAT_ID.")
        res = self.run_ai_market_analysis(force=force)
        body = markdown_to_telegram_html(res["text"])
        msg = (
            f"🤖 <b>{html.escape(title)}</b> ({html.escape(res['generated_at'])} GMT+7)\n\n"
            f"{body}\n\n"
            f"<i>Model: {html.escape(res['model'])} · Hôm nay: {res['calls_today']} lượt · Gõ /ai [MÃ] để soi riêng từng mã</i>"
        )
        self.telegram.send_message(msg)
        return res

    def _maybe_send_scheduled_ai_briefing(self, now_dt: datetime | None = None) -> bool:
        """Send automatic morning (08:00) and evening (20:30) GMT+7 AI briefings via Telegram."""
        if not self.gemini.is_configured or not self.telegram.is_configured:
            return False
        if not self.summaries:
            return False

        raw_sched = os.getenv("AI_BRIEFING_SCHEDULE", "08:00,20:30").strip()
        if not raw_sched or raw_sched.lower() in {"off", "none", "false", "0"}:
            return False

        now = now_dt or datetime.now(ZoneInfo(self.config.timezone))
        today_str = now.strftime("%Y-%m-%d")
        now_mins = now.hour * 60 + now.minute

        # Prune old day keys to keep set tiny
        self._ai_briefing_sent_slots = {k for k in self._ai_briefing_sent_slots if k.startswith(today_str)}

        for token in raw_sched.split(","):
            slot = token.strip()
            if ":" not in slot:
                continue
            try:
                hh_s, mm_s = slot.split(":", 1)
                slot_mins = int(hh_s) * 60 + int(mm_s)
            except ValueError:
                continue
            slot_key = f"{today_str} {slot}"
            # Fire once within [slot, slot + 15 min]
            if slot_mins <= now_mins <= slot_mins + 15 and slot_key not in self._ai_briefing_sent_slots:
                self._ai_briefing_sent_slots.add(slot_key)
                label = "BẢN TIN AI SÁNG" if int(hh_s) < 12 else "BẢN TIN AI TỐI"
                try:
                    self.send_ai_briefing_to_telegram(title=f"{label} ({slot})", force=True)
                    logger.info("Sent scheduled Telegram AI briefing for slot %s", slot_key)
                    return True
                except Exception as exc:
                    logger.warning("Scheduled AI briefing (%s) failed: %s", slot_key, exc)
                    self._ai_briefing_sent_slots.discard(slot_key)
                    return False
        return False
