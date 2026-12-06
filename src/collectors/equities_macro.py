"""Yahoo Finance collector for US equities, global macro benchmarks, and fallback quotes."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

import pandas as pd
import requests

from src.collectors.base import infer_close_time, normalize_ohlcv_rows, resample_ohlcv, utc_now
from src.config import AssetConfig
from src.models import OHLCVSeries
from src.utils.http import get_json

logger = logging.getLogger(__name__)

YAHOO_HOSTS = (
    "https://query1.finance.yahoo.com",
    "https://query2.finance.yahoo.com",
)

YAHOO_TF_PARAMS = {
    "15M": ("15m", "1mo"),
    "30M": ("30m", "1mo"),
    "1H": ("1h", "1mo"),
    "1D": ("1d", "2y"),
    "1W": ("1wk", "5y"),
    "1M": ("1mo", "10y"),
}


def _detect_yahoo_market_state(meta: dict[str, Any], now_sec: float) -> str:
    state = str(meta.get("marketState") or "").upper()
    if state:
        return state
    periods = meta.get("currentTradingPeriod") or {}
    for key, label in (("regular", "REGULAR"), ("pre", "PRE"), ("post", "POST")):
        p = periods.get(key) or {}
        if p.get("start") and p.get("end") and p["start"] <= now_sec <= p["end"]:
            return label
    return "CLOSED"


def fetch_yahoo_ohlcv(
    session: requests.Session,
    yahoo_symbol: str,
    display_symbol: str,
    timeframe: str,
    include_pre_post: bool = True,
) -> OHLCVSeries:
    """Fetch OHLCV candles from Yahoo Finance v8 chart API (with 1H->4H resampling)."""
    if timeframe == "4H":
        base_series = fetch_yahoo_ohlcv(
            session=session,
            yahoo_symbol=yahoo_symbol,
            display_symbol=display_symbol,
            timeframe="1H",
            include_pre_post=include_pre_post,
        )
        df_4h = resample_ohlcv(base_series.df, "4H")
        return OHLCVSeries(
            symbol=display_symbol,
            timeframe="4H",
            source=f"{base_series.source} (4H)",
            df=df_4h,
            market_state=base_series.market_state,
            latest_quote_price=base_series.latest_quote_price,
            meta=base_series.meta,
        )

    if timeframe not in YAHOO_TF_PARAMS:
        raise ValueError(f"Unsupported timeframe for Yahoo Finance: {timeframe}")

    interval, rng = YAHOO_TF_PARAMS[timeframe]
    params = {
        "interval": interval,
        "range": rng,
        "includePrePost": "true" if include_pre_post else "false",
    }

    last_err: Exception | None = None
    payload: dict[str, Any] | None = None
    for host in YAHOO_HOSTS:
        url = f"{host}/v8/finance/chart/{yahoo_symbol}"
        try:
            payload = get_json(session, url, params=params, timeout=12.0)
            chart = payload.get("chart") or {}
            if chart.get("error"):
                raise RuntimeError(f"Yahoo error for {yahoo_symbol}: {chart['error']}")
            if chart.get("result"):
                break
        except Exception as exc:
            last_err = exc
            logger.debug("Yahoo host %s failed for %s (%s): %s", host, yahoo_symbol, timeframe, exc)
            payload = None

    if not payload or not (payload.get("chart") or {}).get("result"):
        raise RuntimeError(f"Yahoo Finance returned no data for {yahoo_symbol} {timeframe}: {last_err}")

    result = payload["chart"]["result"][0]
    meta = result.get("meta") or {}
    timestamps = result.get("timestamp") or []
    quote = ((result.get("indicators") or {}).get("quote") or [{}])[0]
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []
    volumes = quote.get("volume") or []

    now_ts = utc_now()
    now_sec = now_ts.timestamp()
    rows: list[dict[str, Any]] = []
    n = len(timestamps)
    for i, ts in enumerate(timestamps):
        c_val = closes[i] if i < len(closes) else None
        if c_val is None:
            continue
        o_val = opens[i] if i < len(opens) and opens[i] is not None else c_val
        h_val = highs[i] if i < len(highs) and highs[i] is not None else max(o_val, c_val)
        l_val = lows[i] if i < len(lows) and lows[i] is not None else min(o_val, c_val)
        v_val = volumes[i] if i < len(volumes) and volumes[i] is not None else 0.0

        # Yahoo intraday extended-hours feeds append a synthetic :59:59 zero-range duplicate tick.
        if (
            timeframe in {"15M", "30M", "1H"}
            and int(ts) % 900 != 0
            and o_val == h_val == l_val == c_val
            and float(v_val) == 0.0
        ):
            continue

        o_ts = pd.Timestamp(datetime.fromtimestamp(int(ts), tz=timezone.utc))
        c_ts = infer_close_time(o_ts, timeframe)
        is_closed = (i < n - 1) or bool(now_ts >= c_ts)
        rows.append(
            {
                "open_time": o_ts,
                "close_time": c_ts,
                "open": float(o_val),
                "high": float(h_val),
                "low": float(l_val),
                "close": float(c_val),
                "volume": float(v_val),
                "is_closed": is_closed,
            }
        )

    df = normalize_ohlcv_rows(rows)
    if df.empty:
        raise RuntimeError(f"Yahoo Finance yielded 0 valid OHLCV bars for {yahoo_symbol} {timeframe}")

    market_state = _detect_yahoo_market_state(meta, now_sec)
    latest_price = meta.get("regularMarketPrice")
    return OHLCVSeries(
        symbol=display_symbol,
        timeframe=timeframe,
        source="Yahoo Finance",
        df=df,
        market_state=market_state,
        latest_quote_price=float(latest_price) if latest_price is not None else None,
        meta={"exchange": meta.get("exchangeName"), "yahoo_symbol": yahoo_symbol},
    )


def fetch_equity_or_macro_all(
    session: requests.Session,
    asset: AssetConfig,
) -> dict[str, OHLCVSeries]:
    """Fetch all configured timeframes for a US stock or Yahoo macro asset."""
    if not asset.yahoo_symbol:
        raise ValueError(f"Asset {asset.symbol} is missing yahoo_symbol")

    include_pre_post = asset.category in {"us_stock", "macro_yahoo"}
    series_map: dict[str, OHLCVSeries] = {}

    # Cache 1H so 4H reuses it without a duplicate Yahoo HTTP call.
    cached_1h: OHLCVSeries | None = None
    for tf in asset.timeframes:
        if tf == "1H":
            cached_1h = fetch_yahoo_ohlcv(
                session, asset.yahoo_symbol, asset.symbol, "1H", include_pre_post=include_pre_post
            )
            series_map["1H"] = cached_1h
        elif tf == "4H":
            if cached_1h is None:
                cached_1h = fetch_yahoo_ohlcv(
                    session, asset.yahoo_symbol, asset.symbol, "1H", include_pre_post=include_pre_post
                )
            series_map["4H"] = OHLCVSeries(
                symbol=asset.symbol,
                timeframe="4H",
                source=f"{cached_1h.source} (4H)",
                df=resample_ohlcv(cached_1h.df, "4H"),
                market_state=cached_1h.market_state,
                latest_quote_price=cached_1h.latest_quote_price,
                meta=cached_1h.meta,
            )
        else:
            series_map[tf] = fetch_yahoo_ohlcv(
                session, asset.yahoo_symbol, asset.symbol, tf, include_pre_post=include_pre_post
            )
    return series_map
