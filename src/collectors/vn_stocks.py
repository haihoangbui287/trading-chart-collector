"""Vietnam stock and VN-Index collector (DNSE -> VNDirect -> Yahoo Finance fallback)."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any

import pandas as pd
import requests

from src.collectors.base import infer_close_time, normalize_ohlcv_rows, resample_ohlcv, utc_now
from src.collectors.equities_macro import fetch_yahoo_ohlcv
from src.config import AssetConfig
from src.models import OHLCVSeries
from src.utils.http import get_json

logger = logging.getLogger(__name__)

DNSE_RES_MAP = {
    "15M": ("15", 20),
    "30M": ("30", 30),
    "1H": ("1H", 45),
    "1D": ("1D", 1500),
    "1W": ("1W", 2200),
}

VNDIRECT_RES_MAP = {
    "15M": ("15", 20),
    "30M": ("30", 30),
    "1H": ("60", 45),
    "1D": ("D", 1500),
    "1W": ("W", 2200),
}


def _parse_tradingview_ohlc(
    payload: dict[str, Any],
    timeframe: str,
    symbol: str,
    source: str,
    scale_to_vnd: bool,
) -> OHLCVSeries:
    ts_list = payload.get("t") or []
    opens = payload.get("o") or []
    highs = payload.get("h") or []
    lows = payload.get("l") or []
    closes = payload.get("c") or []
    vols = payload.get("v") or []
    if not ts_list or not closes:
        raise RuntimeError(f"{source} returned empty OHLCV for {symbol} {timeframe}")

    mult = 1000.0 if (scale_to_vnd and float(closes[-1]) < 1000.0) else 1.0
    now_ts = utc_now()
    n = len(ts_list)
    rows: list[dict[str, Any]] = []
    for i, ts in enumerate(ts_list):
        if closes[i] is None:
            continue
        o_ts = pd.Timestamp(datetime.fromtimestamp(int(ts), tz=timezone.utc))
        c_ts = infer_close_time(o_ts, timeframe)
        is_closed = (i < n - 1) or bool(now_ts >= c_ts)
        rows.append(
            {
                "open_time": o_ts,
                "close_time": c_ts,
                "open": float(opens[i]) * mult,
                "high": float(highs[i]) * mult,
                "low": float(lows[i]) * mult,
                "close": float(closes[i]) * mult,
                "volume": float(vols[i] if i < len(vols) and vols[i] is not None else 0.0),
                "is_closed": is_closed,
            }
        )
    df = normalize_ohlcv_rows(rows)
    return OHLCVSeries(
        symbol=symbol,
        timeframe=timeframe,
        source=source,
        df=df,
        market_state="HOSE",
        latest_quote_price=float(df["close"].iloc[-1]),
    )


def _fetch_dnse(
    session: requests.Session,
    vn_symbol: str,
    display_symbol: str,
    is_index: bool,
    timeframe: str,
) -> OHLCVSeries:
    res, lookback_days = DNSE_RES_MAP[timeframe]
    now = int(time.time())
    start = now - lookback_days * 86400
    kind = "index" if is_index else "stock"
    url = f"https://api.dnse.com.vn/chart-api/v2/ohlcs/{kind}"
    payload = get_json(session, url, params={"from": start, "to": now, "symbol": vn_symbol, "resolution": res})
    return _parse_tradingview_ohlc(
        payload,
        timeframe=timeframe,
        symbol=display_symbol,
        source="DNSE",
        scale_to_vnd=(not is_index),
    )


def _fetch_vndirect(
    session: requests.Session,
    vn_symbol: str,
    display_symbol: str,
    is_index: bool,
    timeframe: str,
) -> OHLCVSeries:
    res, lookback_days = VNDIRECT_RES_MAP[timeframe]
    now = int(time.time())
    start = now - lookback_days * 86400
    url = "https://dchart-api.vndirect.com.vn/dchart/history"
    payload = get_json(session, url, params={"resolution": res, "symbol": vn_symbol, "from": start, "to": now})
    return _parse_tradingview_ohlc(
        payload,
        timeframe=timeframe,
        symbol=display_symbol,
        source="VNDirect",
        scale_to_vnd=(not is_index),
    )


def _fetch_base_vn_tf(session: requests.Session, asset: AssetConfig, timeframe: str) -> OHLCVSeries:
    vn_sym = asset.vn_symbol or asset.symbol
    is_index = asset.category == "vn_index"
    errors: list[str] = []

    if timeframe in DNSE_RES_MAP:
        try:
            return _fetch_dnse(session, vn_sym, asset.symbol, is_index, timeframe)
        except Exception as exc:
            errors.append(f"DNSE: {exc}")

    if timeframe in VNDIRECT_RES_MAP:
        try:
            return _fetch_vndirect(session, vn_sym, asset.symbol, is_index, timeframe)
        except Exception as exc:
            errors.append(f"VNDirect: {exc}")

    if asset.yahoo_symbol:
        try:
            return fetch_yahoo_ohlcv(session, asset.yahoo_symbol, asset.symbol, timeframe, include_pre_post=False)
        except Exception as exc:
            errors.append(f"Yahoo: {exc}")

    raise RuntimeError(f"All VN market sources failed for {asset.symbol} {timeframe}: {' | '.join(errors)}")


def fetch_vn_all(session: requests.Session, asset: AssetConfig) -> dict[str, OHLCVSeries]:
    """Fetch all configured timeframes for a Vietnam stock or VN-Index."""
    series_map: dict[str, OHLCVSeries] = {}
    cached_1h: OHLCVSeries | None = None
    cached_1d: OHLCVSeries | None = None

    for tf in asset.timeframes:
        if tf == "1H":
            cached_1h = _fetch_base_vn_tf(session, asset, "1H")
            series_map["1H"] = cached_1h
        elif tf == "4H":
            if cached_1h is None:
                cached_1h = _fetch_base_vn_tf(session, asset, "1H")
            series_map["4H"] = OHLCVSeries(
                symbol=asset.symbol,
                timeframe="4H",
                source=f"{cached_1h.source} (4H)",
                df=resample_ohlcv(cached_1h.df, "4H"),
                market_state=cached_1h.market_state,
                latest_quote_price=cached_1h.latest_quote_price,
            )
        elif tf == "1D":
            cached_1d = _fetch_base_vn_tf(session, asset, "1D")
            series_map["1D"] = cached_1d
        elif tf == "1W":
            try:
                series_map["1W"] = _fetch_base_vn_tf(session, asset, "1W")
            except Exception:
                if cached_1d is None:
                    cached_1d = _fetch_base_vn_tf(session, asset, "1D")
                series_map["1W"] = OHLCVSeries(
                    symbol=asset.symbol,
                    timeframe="1W",
                    source=f"{cached_1d.source} (1W)",
                    df=resample_ohlcv(cached_1d.df, "1W"),
                    market_state=cached_1d.market_state,
                    latest_quote_price=cached_1d.latest_quote_price,
                )
        elif tf == "1M":
            if cached_1d is None:
                cached_1d = _fetch_base_vn_tf(session, asset, "1D")
            series_map["1M"] = OHLCVSeries(
                symbol=asset.symbol,
                timeframe="1M",
                source=f"{cached_1d.source} (1M)",
                df=resample_ohlcv(cached_1d.df, "1M"),
                market_state=cached_1d.market_state,
                latest_quote_price=cached_1d.latest_quote_price,
            )
        else:
            series_map[tf] = _fetch_base_vn_tf(session, asset, tf)
    return series_map
