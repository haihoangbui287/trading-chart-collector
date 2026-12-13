"""Realtime in-memory + cached market state engine with fast 10s price polling and 5m full analysis."""

from __future__ import annotations

import gc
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
from src.collectors.equities_macro import fetch_equity_or_macro_all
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
    format_summary_html,
)
from src.utils.http import build_session
from src.web.bot_strategy import (
    CORRELATED_CRYPTO_BASKET,
    assess_portfolio_context,
    build_bot_insight,
    compute_4h_bot_levels,
    compute_short_tf_levels,
    evaluate_asset_filters,
    evaluate_open_soft_sl,
    evaluate_pending_trailing,
    get_max_portfolio_heat_usd,
    pick_4h_entry_plan,
    scan_five_strategies,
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

    # 1. Crypto batch via Binance Vision -> OKX fallback
    crypto_assets = [a for a in config.assets if a.category == "crypto" and a.binance_symbol]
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

    # 2. US 23/5 Stocks via Yahoo Spark in chunks of 15 (fulldayPrice includes Overnight / Pre / Post)
    us_assets = [a for a in config.assets if a.category == "us_stock" and a.yahoo_symbol]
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
        self.telegram = TelegramNotifier()
        self.dedup = AlertDeduplicator(cooldown_seconds=cooldown_min * 60.0)
        self.bot_poller = TelegramBotPoller(
            notifier=self.telegram,
            state_provider=self.get_bot_state,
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
        if asset.category == "crypto":
            return fetch_crypto_all(session, asset)
        if asset.category in {"us_stock", "macro_yahoo"}:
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

    def _notify_execution_event(self, ev: dict[str, Any]) -> None:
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
            "AUTO_SOFT_SL": "🛡️ <b>TỰ ĐỘNG ĐÓNG LỆNH SOFT SL</b>",
            "SOFT_SL_WARNING": "⚠️ <b>CẢNH BÁO SOFT SL CHỦ ĐỘNG</b>",
            "SPOT_DCA_ALERT": "💎 <b>CẢNH BÁO MUA SPOT DCA BTC</b>",
        }
        title = icon_map.get(ev.get("event_type", ""), "🔔 <b>CẬP NHẬT LỆNH TỰ ĐỘNG</b>")
        msg = f"{title}\nMã: <b>{ev.get('symbol')}</b> (#{ev.get('order_id')})\n{ev.get('detail')}"
        try:
            self.telegram.send_message(msg)
            with self._lock:
                self.last_telegram_alerts.insert(
                    0,
                    {"time": self._now_local_str(), "level": ev.get("event_type", "AUTO"), "order_key": str(ev.get("symbol"))},
                )
                self.last_telegram_alerts = self.last_telegram_alerts[:20]
        except Exception as exc:
            logger.warning("Failed sending Telegram execution event: %s", exc)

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
        run_4h = bool(settings.get("auto_signal_bot", False))
        run_short = bool(settings.get("auto_short_bot", False))
        run_five = bool(settings.get("auto_five_strategies", True))
        if not run_4h and not run_short and not run_five:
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
        active_strategies = {o.strategy for o in active if o.strategy}
        open_risk = gov.open_heat_usd
        corr_dirs = set(gov.active_correlated_directions)
        created_events: list[dict[str, Any]] = []

        # 0. High-Probability 5-Strategy Auto-Bot (SFP, PULLBACK, VCP, MEAN_REV, ORDERFLOW)
        # Enforces SL >= 1.8x ATR and TP1 = 1.0R (50% lock + BE), max 1 live trade per strategy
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
                if sym in active_syms or st_code in active_strategies:
                    continue
                is_long = sig["direction"] == "Long"
                dir_key = "LONG" if is_long else "SHORT"
                if sym in CORRELATED_CRYPTO_BASKET and dir_key in corr_dirs:
                    continue
                flt = evaluate_asset_filters(sym, tf_maps.get(sym), deriv_by_sym.get(sym), summ_map.get(sym), short_by_sym.get(sym))
                if st_code not in {"SFP", "MEAN_REV", "ORDERFLOW"} and ((not is_long and flt.block_short) or (is_long and flt.block_long_chase)):
                    continue
                if open_risk + strat_risk > gov.max_heat_usd:
                    continue
                live_p = float(prices_copy.get(sym) or 0.0)
                if live_p > 0 and abs(float(sig["entry"]) - live_p) / live_p > 0.015:
                    logger.info("Skipping %s [%s] entry %.4f due to >1.5%% deviation from live %.4f", sym, st_code, float(sig["entry"]), live_p)
                    continue
                dec = 0 if sym == "FPT" else 2
                order = self.orders_store.create_order(
                    {
                        "symbol": sym,
                        "timeframe": sig["timeframe"],
                        "direction": f"{sig['direction']} / [{st_code}]",
                        "status": "Đang mở",
                        "entry": sig["entry"],
                        "sl": sig["sl"],
                        "tp1": sig["tp1"],
                        "tp2": sig["tp2"],
                        "capital_usd": sig["capital_usd"],
                        "note": f"[{st_code}] {sig['label']} | {sig['reason']} | SL {sig['sl_pct']:.1f}% (>=1.8x ATR), TP1=1.0R (50%+BE)",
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
                        f"[{st_code}] {sig['direction']} @ {sig['entry']:.{dec}f} | "
                        f"SL {sig['sl']:.{dec}f} ({sig['sl_pct']:.1f}%) | TP1(1R) {sig['tp1']:.{dec}f} | {sig['reason']}"
                    ),
                )
                created_events.append(ev)
                self._notify_execution_event(ev)
                active_syms.add(sym)
                active_strategies.add(st_code)
                if sym in CORRELATED_CRYPTO_BASKET:
                    corr_dirs.add(dir_key)
                open_risk += strat_risk

        # 1. Multi-TF 4H Primary Calls (30% Scout / 70% Limit EMA7 4H or 100% Limit + $100/$50 Scaling)
        if run_4h:
            ranked = sorted(summaries_copy, key=lambda s: abs(s.weighted_score), reverse=True)
            for s in ranked:
                if len(active_syms) >= max_pos:
                    break
                if s.symbol in active_syms or s.currency != "USD":
                    continue
                if abs(s.weighted_score) < 5.5:
                    continue
                is_long = s.weighted_score > 0
                dir_key = "LONG" if is_long else "SHORT"
                if s.symbol in CORRELATED_CRYPTO_BASKET and dir_key in corr_dirs:
                    continue

                flt = evaluate_asset_filters(
                    s.symbol, tf_maps.get(s.symbol), deriv_by_sym.get(s.symbol), s, short_by_sym.get(s.symbol)
                )
                if (not is_long and flt.block_short) or (is_long and flt.block_long_chase):
                    continue
                short_s = short_by_sym.get(s.symbol)
                if short_s and (s.weighted_score * short_s.short_weighted_score < 0):
                    continue

                risk_usd = gov.effective_4h_risk_usd
                if open_risk + risk_usd > gov.max_heat_usd:
                    continue
                price = float(prices_copy.get(s.symbol) or s.current_price or 0.0)
                if price <= 0:
                    continue

                mode, entry1, entry2, entry_text = pick_4h_entry_plan(s, tf_maps.get(s.symbol), price, is_long, flt)
                dec = 0 if s.currency == "VND" else 2
                ref_note = f"[Auto-Bot 4H | Risk ${risk_usd:.0f} ({gov.downscale_reason}) | Điểm {s.weighted_score:+.1f}]"

                if mode == "LIMIT_100" or entry2 is None:
                    sl_pct, sl_p, tp1, tp2, cap = compute_4h_bot_levels(entry1, is_long, s.atr_4h_pct, risk_usd, dec)
                    order = self.orders_store.create_order(
                        {
                            "symbol": s.symbol,
                            "timeframe": "4H",
                            "direction": f"{'Long' if is_long else 'Short'} / Limit EMA7 4H",
                            "status": "Chờ khớp",
                            "entry": entry1,
                            "sl": sl_p,
                            "tp1": tp1,
                            "tp2": tp2,
                            "capital_usd": cap,
                            "note": f"{ref_note} {entry_text}",
                            "is_auto": True,
                            "strategy": "MULTI_TF_4H",
                        }
                    )
                    ev = self.orders_store.record_execution_event(
                        order_id=int(order["id"]),
                        symbol=s.symbol,
                        event_type="AUTO_SIGNAL_OPEN",
                        price=entry1,
                        pnl_usd=None,
                        detail=f"Chờ {entry_text} | SL {sl_p:.{dec}f} ({sl_pct:.1f}%) | TP1 {tp1:.{dec}f} | Vốn ${cap:,.0f}",
                    )
                    created_events.append(ev)
                    self._notify_execution_event(ev)
                else:
                    # 30% Scout (Open) + 70% Limit EMA7 4H (Pending)
                    r30 = round(risk_usd * 0.30, 2)
                    r70 = round(risk_usd * 0.70, 2)
                    sl1_pct, sl1_p, tp1_1, tp2_1, cap1 = compute_4h_bot_levels(entry1, is_long, s.atr_4h_pct, r30, dec)
                    o1 = self.orders_store.create_order(
                        {
                            "symbol": s.symbol,
                            "timeframe": "4H",
                            "direction": f"{'Long' if is_long else 'Short'} / 30% Scout",
                            "status": "Đang mở",
                            "entry": entry1,
                            "sl": sl1_p,
                            "tp1": tp1_1,
                            "tp2": tp2_1,
                            "capital_usd": cap1,
                            "note": f"{ref_note} 30% Scout ({s.rating_5_tier})",
                            "is_auto": True,
                            "strategy": "MULTI_TF_4H",
                        }
                    )
                    ev1 = self.orders_store.record_execution_event(
                        order_id=int(o1["id"]),
                        symbol=s.symbol,
                        event_type="AUTO_SIGNAL_OPEN",
                        price=entry1,
                        pnl_usd=None,
                        detail=f"Mở 30% Scout {'Long' if is_long else 'Short'} @ {entry1:.{dec}f} | SL {sl1_p:.{dec}f} | Vốn ${cap1:,.0f}",
                    )
                    created_events.append(ev1)
                    self._notify_execution_event(ev1)

                    sl2_pct, sl2_p, tp1_2, tp2_2, cap2 = compute_4h_bot_levels(entry2, is_long, s.atr_4h_pct, r70, dec)
                    o2 = self.orders_store.create_order(
                        {
                            "symbol": s.symbol,
                            "timeframe": "4H",
                            "direction": f"{'Long' if is_long else 'Short'} / 70% Limit EMA7 4H",
                            "status": "Chờ khớp",
                            "entry": entry2,
                            "sl": sl2_p,
                            "tp1": tp1_2,
                            "tp2": tp2_2,
                            "capital_usd": cap2,
                            "note": f"{ref_note} 70% Limit đón hồi EMA7 4H",
                            "is_auto": True,
                            "strategy": "MULTI_TF_4H",
                        }
                    )
                    ev2 = self.orders_store.record_execution_event(
                        order_id=int(o2["id"]),
                        symbol=s.symbol,
                        event_type="AUTO_SIGNAL_OPEN",
                        price=entry2,
                        pnl_usd=None,
                        detail=f"Đặt chờ 70% Limit EMA7 4H @ {entry2:.{dec}f} | SL {sl2_p:.{dec}f} | Vốn ${cap2:,.0f}",
                    )
                    created_events.append(ev2)
                    self._notify_execution_event(ev2)
                    open_risk += r30

                active_syms.add(s.symbol)
                if s.symbol in CORRELATED_CRYPTO_BASKET:
                    corr_dirs.add(dir_key)

        # 2. Short-Timeframe 15p-30p-1H Auto-Bot ($50/trade, SL >= 1.5x ATR 1H, Absorption/Rejection guards)
        if run_short:
            summ_map = {s.symbol: s for s in summaries_copy}
            short_ranked = sorted(self.short_summaries, key=lambda ss: abs(ss.short_weighted_score), reverse=True)
            for ss in short_ranked:
                if len(active_syms) >= max_pos:
                    break
                if ss.symbol in active_syms or ss.currency != "USD":
                    continue
                if abs(ss.short_weighted_score) < 4.0:
                    continue
                is_long = ss.short_weighted_score > 0
                dir_key = "LONG" if is_long else "SHORT"
                if ss.symbol in CORRELATED_CRYPTO_BASKET and dir_key in corr_dirs:
                    continue
                flt = evaluate_asset_filters(ss.symbol, tf_maps.get(ss.symbol), deriv_by_sym.get(ss.symbol), summ_map.get(ss.symbol), ss)
                if (not is_long and flt.block_short) or (is_long and flt.block_long_chase):
                    continue
                # Must align with 4H context unless Absorption/Rejection explicitly permits counter-trend scalp
                ctx_4h = ss.context_4h_score or 0.0
                if is_long and ctx_4h <= -2.0 and not flt.absorption_long:
                    continue
                if (not is_long) and ctx_4h >= 2.0 and not flt.rejection_short:
                    continue
                short_risk = gov.effective_short_risk_usd
                if open_risk + short_risk > gov.max_heat_usd:
                    continue
                price = float(prices_copy.get(ss.symbol) or ss.current_price or 0.0)
                if price <= 0:
                    continue

                dec = 0 if ss.currency == "VND" else 2
                # Anti-chase on extreme 15M/1H RSI -> Limit at EMA20 15M / S1-R1 1H
                rsi_hot = (ss.rsi_15m or 50) >= 70 or (ss.rsi_1h or 50) >= 70
                rsi_cold = (ss.rsi_15m or 50) <= 30 or (ss.rsi_1h or 50) <= 30
                use_limit = (is_long and rsi_hot) or ((not is_long) and rsi_cold) or flt.absorption_long or flt.rejection_short
                if use_limit:
                    limit_lvl = (ss.ema20_15m or ss.s1_1h or price * 0.994) if is_long else (ss.ema20_15m or ss.r1_1h or price * 1.006)
                    if is_long and limit_lvl >= price * 0.998:
                        limit_lvl = price * 0.995
                    if (not is_long) and limit_lvl <= price * 1.002:
                        limit_lvl = price * 1.005
                    entry_p = round(float(limit_lvl), dec)
                    st_str = "Chờ khớp"
                else:
                    entry_p = round(price, dec)
                    st_str = "Đang mở"

                swing_ref = ss.swing_low_15m if is_long else ss.swing_high_15m
                sl_pct, sl_p, tp1, tp2, cap = compute_short_tf_levels(
                    entry_p, is_long, ss.atr_1h_pct, swing_ref, short_risk, dec
                )
                order = self.orders_store.create_order(
                    {
                        "symbol": ss.symbol,
                        "timeframe": "1H (15p-30p)",
                        "direction": f"{'Long' if is_long else 'Short'} / Bot 15p-1H",
                        "status": st_str,
                        "entry": entry_p,
                        "sl": sl_p,
                        "tp1": tp1,
                        "tp2": tp2,
                        "capital_usd": cap,
                        "note": f"[Bot Khung ngắn $50 | SL {sl_pct:.2f}% >=1.5x ATR 1H | Điểm {ss.short_weighted_score:+.1f}]",
                        "is_auto": True,
                        "strategy": "SHORT_15M_1H",
                    }
                )
                ev = self.orders_store.record_execution_event(
                    order_id=int(order["id"]),
                    symbol=ss.symbol,
                    event_type="AUTO_SIGNAL_SHORT",
                    price=entry_p,
                    pnl_usd=None,
                    detail=f"{st_str} {'Long' if is_long else 'Short'} 15p-1H @ {entry_p:.{dec}f} | SL {sl_p:.{dec}f} ({sl_pct:.1f}%) | Vốn ${cap:,.0f}",
                )
                created_events.append(ev)
                self._notify_execution_event(ev)
                active_syms.add(ss.symbol)
                if s_dir := dir_key if ss.symbol in CORRELATED_CRYPTO_BASKET else None:
                    corr_dirs.add(s_dir)
                if st_str == "Đang mở":
                    open_risk += short_risk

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
                self.telegram.send_message(d.message)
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
                self._notify_execution_event(
                    {
                        "event_type": "SOFT_SL_WARNING",
                        "symbol": w["symbol"],
                        "order_id": w["order_id"],
                        "detail": f"{w['reason']}\n👉 {w['action']}",
                    }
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
            market_states: dict[str, str] = {}
            sparklines: dict[str, list[float]] = {}
            for sym, tf_map in self.serialized_assets.items():
                ref = tf_map.get("15M") or tf_map.get("1H") or tf_map.get("4H") or {}
                market_states[sym] = str(ref.get("market_state") or "")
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
            lines.append(
                f"- {s['symbol']} [{state}]: Giá {s['current_price']:.2f} {s['currency']} | "
                f"1D {s['change_1d_pct']:+.2f}% | Điểm {s['weighted_score']:+.1f} ({s['rating_5_tier']}) | "
                f"Ngắn 15p-1H: {sh.get('short_weighted_score', 0):+.1f} | "
                f"RSI 4H: {s.get('rsi_4h') or 'N/A'} | HT/KC: {s.get('support_near')}/{s.get('resistance_near')} | "
                f"Trigger 1H: {s.get('trigger_1h')}"
                if s.get("change_1d_pct") is not None
                else f"- {s['symbol']} [{state}]: Giá {s['current_price']:.2f} | Điểm {s['weighted_score']:+.1f} ({s['rating_5_tier']})"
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
