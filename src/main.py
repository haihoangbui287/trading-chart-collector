"""Main orchestrator for 24/7 market chart collection and Google Sheets updates."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from src.collectors.crypto import fetch_crypto_all, fetch_crypto_derivatives, fetch_market_sentiment
from src.collectors.equities_macro import fetch_equity_or_macro_all
from src.collectors.vn_stocks import fetch_vn_all
from src.config import AppConfig, AssetConfig, ROOT_DIR, load_config
from src.indicators.scoring import summarize_asset, summarize_short_timeframe
from src.indicators.technical import analyze_series
from src.models import AssetSummary, CryptoDerivativesSnapshot, ShortTimeframeSummary, TimeframeSnapshot
from src.sheets.client import GoogleSheetsClient
from src.sheets.formatter import (
    build_candles_history_rows,
    build_gemini_summary_rows,
    build_indicators_rows,
    build_macro_derivatives_rows,
    build_short_timeframe_rows,
    evaluate_active_orders,
    summarize_trading_performance,
)
from src.sheets.webhook_client import AppsScriptWebhookClient
from src.utils.http import build_session

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("market_charts")


def _collect_asset_series(session: Any, asset: AssetConfig) -> dict[str, Any]:
    if asset.category == "crypto" or asset.binance_symbol or asset.binance_futures_symbol:
        return fetch_crypto_all(session, asset)
    if asset.category in {"us_stock", "macro_yahoo", "commodity"}:
        return fetch_equity_or_macro_all(session, asset)
    if asset.category in {"vn_stock", "vn_index"}:
        return fetch_vn_all(session, asset)
    raise ValueError(f"Unsupported asset category: {asset.category}")


def run_collection_cycle(
    config: AppConfig,
    dry_run: bool = False,
    init_format: bool = False,
    sync_matrix_override: bool | None = None,
    export_batch_path: Path | None = None,
    journal_rows_override: list[list[Any]] | None = None,
) -> dict[str, Any]:
    """Run one complete collection, indicator calculation, and sheet update cycle."""
    tz = ZoneInfo(config.timezone)
    updated_at_local = datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S")
    session = build_session()

    asset_snapshots: dict[str, dict[str, TimeframeSnapshot]] = {}
    macro_snapshots: dict[str, dict[str, TimeframeSnapshot]] = {}
    summaries: list[AssetSummary] = []
    short_summaries: list[ShortTimeframeSummary] = []
    derivatives: list[CryptoDerivativesSnapshot] = []
    errors: list[str] = []

    for asset in config.assets:
        try:
            raw_map = _collect_asset_series(session, asset)
            snaps = {tf: analyze_series(asset, series, tz_name=config.timezone) for tf, series in raw_map.items()}
            asset_snapshots[asset.symbol] = snaps
            summaries.append(
                summarize_asset(
                    asset=asset,
                    snapshots=snaps,
                    weights=config.timeframe_weights,
                    fixed_risk_usd=config.fixed_risk_usd,
                )
            )
            short_summaries.append(
                summarize_short_timeframe(
                    asset=asset,
                    snapshots=snaps,
                    short_weights=config.short_timeframe_weights,
                    short_fixed_risk_usd=config.short_fixed_risk_usd,
                )
            )
            logger.info("Collected %s (%d timeframes)", asset.symbol, len(snaps))
        except Exception as exc:
            msg = f"{asset.symbol}: {exc}"
            logger.error("Failed collecting %s", msg)
            errors.append(msg)

        if asset.category == "crypto":
            derivatives.append(fetch_crypto_derivatives(session, asset))

    for macro in config.macro_assets:
        try:
            raw_map = _collect_asset_series(session, macro)
            macro_snapshots[macro.symbol] = {
                tf: analyze_series(macro, series, tz_name=config.timezone) for tf, series in raw_map.items()
            }
            logger.info("Collected macro %s (%d timeframes)", macro.symbol, len(macro_snapshots[macro.symbol]))
        except Exception as exc:
            msg = f"Macro {macro.symbol}: {exc}"
            logger.error("Failed collecting %s", msg)
            errors.append(msg)

    sentiment = fetch_market_sentiment(session)

    client: GoogleSheetsClient | None = None
    webhook_client: AppsScriptWebhookClient | None = None
    journal_rows: list[list[Any]] = journal_rows_override or []
    if not dry_run:
        if os.getenv("APPS_SCRIPT_WEBHOOK_URL", "").strip():
            webhook_client = AppsScriptWebhookClient()
            if not journal_rows:
                journal_rows = webhook_client.read_journal_rows(config.journal_sheet_name)
        else:
            client = GoogleSheetsClient(config.spreadsheet_id)
            client.ensure_tabs(config, force_format=init_format)
            if not journal_rows:
                journal_rows = client.read_journal_rows(config.journal_sheet_name)

    live_prices = {s.symbol: s.current_price for s in summaries}
    active_orders = evaluate_active_orders(journal_rows, live_prices)
    perf_summary = summarize_trading_performance(journal_rows)

    all_snapshots = {**asset_snapshots, **macro_snapshots}
    all_assets = config.assets + config.macro_assets

    tab_payloads = {
        config.tabs["summary"]: build_gemini_summary_rows(
            config=config,
            summaries=summaries,
            macro_snapshots=macro_snapshots,
            sentiment=sentiment,
            active_orders=active_orders,
            errors=errors,
            updated_at_local=updated_at_local,
            performance=perf_summary,
        ),
        config.tabs["short_tf"]: build_short_timeframe_rows(
            config=config,
            short_summaries=short_summaries,
            macro_snapshots=macro_snapshots,
            updated_at_local=updated_at_local,
        ),
        config.tabs["indicators"]: build_indicators_rows(
            all_assets=all_assets,
            snapshots_by_symbol=all_snapshots,
            updated_at_local=updated_at_local,
        ),
        config.tabs["candles"]: build_candles_history_rows(
            config=config,
            snapshots_by_symbol=all_snapshots,
            updated_at_local=updated_at_local,
        ),
        config.tabs["macro"]: build_macro_derivatives_rows(
            config=config,
            derivatives=derivatives,
            sentiment=sentiment,
            macro_snapshots=macro_snapshots,
            updated_at_local=updated_at_local,
        ),
    }

    sync_matrix = config.sync_matrix_prices if sync_matrix_override is None else sync_matrix_override
    matrix_updates: list[tuple[str, float]] = []
    webhook_matrix_updates: list[dict[str, Any]] = []
    if sync_matrix:
        for asset in config.assets:
            if asset.matrix_row and asset.symbol in live_prices:
                price = round(live_prices[asset.symbol], asset.price_decimals)
                matrix_updates.append((f"'{config.matrix_sheet_name}'!B{asset.matrix_row}", price))
                webhook_matrix_updates.append(
                    {"sheet": config.matrix_sheet_name, "cell": f"B{asset.matrix_row}", "value": price}
                )

    if export_batch_path is not None:
        from src.sheets.client import _col_letter

        batch_ops = []
        for tab_name, rows in tab_payloads.items():
            max_cols = max((len(r) for r in rows), default=26)
            end_col = _col_letter(max(max_cols, 20))
            end_row = max(len(rows) + 50, 200)
            batch_ops.append({"op": "clear", "range": f"'{tab_name}'!A1:{end_col}{end_row}"})
            batch_ops.append({"op": "write", "range": f"'{tab_name}'!A1", "data": rows})
        export_batch_path.parent.mkdir(parents=True, exist_ok=True)
        export_batch_path.write_text(json.dumps(batch_ops, ensure_ascii=False), encoding="utf-8")
        logger.info("Exported gsheets batch file to %s", export_batch_path)

    if dry_run:
        out_dir = ROOT_DIR / "output"
        out_dir.mkdir(parents=True, exist_ok=True)
        preview = {
            "updated_at_local": updated_at_local,
            "summaries": [s.__dict__ for s in summaries],
            "derivatives": [d.__dict__ for d in derivatives],
            "sentiment": sentiment.__dict__,
            "errors": errors,
            "row_counts": {k: len(v) for k, v in tab_payloads.items()},
        }
        (out_dir / "latest_snapshot.json").write_text(
            json.dumps(preview, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        logger.info("Dry-run complete. Snapshot written to %s", out_dir / "latest_snapshot.json")
    else:
        if webhook_client is not None:
            webhook_client.update_tabs(
                config=config,
                tab_payloads=tab_payloads,
                init_format=init_format,
                matrix_price_updates=webhook_matrix_updates or None,
            )
            logger.info("Updated Google Sheet via Apps Script Webhook successfully.")
        else:
            assert client is not None
            client.update_tabs(tab_payloads, matrix_price_updates=matrix_updates or None)
            logger.info("Updated Google Sheet %s successfully.", config.spreadsheet_id)

        # Optional Telegram push notifications (alerts on SL/TP/Entry + optional summary)
        from src.telegram.bot import AlertDeduplicator, TelegramNotifier, format_summary_html

        tg = TelegramNotifier()
        if tg.is_configured:
            try:
                dedup = AlertDeduplicator()
                for decision in dedup.evaluate(active_orders):
                    tg.send_message(decision.message)
                    logger.info("Sent Telegram alert: %s (%s)", decision.order_key, decision.level)
                if os.getenv("TELEGRAM_SEND_SUMMARY_ON_RUN", "").strip().lower() in {"1", "true", "yes"}:
                    tg.send_message(format_summary_html(summaries, sentiment, macro_snapshots, updated_at_local))
            except Exception as exc:
                logger.warning("Telegram notification failed (non-fatal): %s", exc)

    return {
        "updated_at": updated_at_local,
        "assets_ok": len(summaries),
        "macro_ok": len(macro_snapshots),
        "errors": errors,
        "row_counts": {k: len(v) for k, v in tab_payloads.items()},
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="24/7 Market Chart Collector for Google Sheets")
    parser.add_argument("--config", type=Path, default=None, help="Path to custom assets.json")
    parser.add_argument("--dry-run", action="store_true", help="Collect live data without writing to Google Sheets")
    parser.add_argument("--init-format", action="store_true", help="Re-apply tab freeze and header formatting")
    parser.add_argument("--sync-matrix", action="store_true", help="Also sync live prices into 'Ma tran & Phan bien'!B6:B15")
    parser.add_argument("--export-batch", type=Path, default=None, help="Write gsheets CLI batch JSON payload")
    parser.add_argument("--loop", action="store_true", help="Run continuously 24/7 in a loop")
    parser.add_argument("--interval-minutes", type=int, default=60, help="Minutes between cycles in --loop mode")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    config = load_config(args.config)
    sync_override = True if args.sync_matrix else None

    if not args.loop:
        result = run_collection_cycle(
            config=config,
            dry_run=args.dry_run,
            init_format=args.init_format,
            sync_matrix_override=sync_override,
            export_batch_path=args.export_batch,
        )
        if result["assets_ok"] == 0:
            return 1
        return 0

    interval_sec = max(60, args.interval_minutes * 60)
    logger.info("Starting 24/7 loop mode every %d minutes...", args.interval_minutes)
    while True:
        started = time.time()
        try:
            run_collection_cycle(
                config=config,
                dry_run=args.dry_run,
                init_format=False,
                sync_matrix_override=sync_override,
                export_batch_path=args.export_batch,
            )
        except Exception as exc:
            logger.exception("Unhandled error in collection cycle: %s", exc)
        elapsed = time.time() - started
        sleep_for = max(10.0, interval_sec - elapsed)
        logger.info("Sleeping %.0f seconds until next cycle...", sleep_for)
        time.sleep(sleep_for)


if __name__ == "__main__":
    sys.exit(main())
