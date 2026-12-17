"""Crypto OHLCV, Derivatives (Funding/OI/Long-Short/Taker), and Global Sentiment collector."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

import pandas as pd
import requests

from src.collectors.base import infer_close_time, normalize_ohlcv_rows, utc_now
from src.collectors.equities_macro import fetch_yahoo_ohlcv
from src.config import AssetConfig
from src.models import CryptoDerivativesSnapshot, MarketSentimentSnapshot, OHLCVSeries
from src.utils.http import get_json

logger = logging.getLogger(__name__)

BINANCE_ENDPOINTS = (
    ("Binance Vision", "https://data-api.binance.vision"),
    ("Binance Spot", "https://api.binance.com"),
)

# Binance USDⓈ-M Futures (perpetual) endpoints; primary source for assets with binance_futures_symbol.
BINANCE_FUTURES_ENDPOINTS = (
    ("Binance Futures", "https://fapi.binance.com"),
    ("Binance Futures", "https://fapi1.binance.com"),
    ("Binance Futures", "https://fapi2.binance.com"),
)

BINANCE_TF_MAP = {
    "15M": "15m",
    "30M": "30m",
    "1H": "1h",
    "4H": "4h",
    "1D": "1d",
    "1W": "1w",
    "1M": "1M",
}

OKX_TF_MAP = {
    "15M": "15m",
    "30M": "30m",
    "1H": "1H",
    "4H": "4H",
    "1D": "1Dutc",
    "1W": "1Wutc",
    "1M": "1Mutc",
}


def _fetch_binance_klines(
    session: requests.Session,
    base_url: str,
    source_name: str,
    binance_symbol: str,
    display_symbol: str,
    timeframe: str,
    limit: int = 300,
    futures: bool = False,
) -> OHLCVSeries:
    interval = BINANCE_TF_MAP[timeframe]
    url = f"{base_url}/fapi/v1/klines" if futures else f"{base_url}/api/v3/klines"
    raw = get_json(session, url, params={"symbol": binance_symbol, "interval": interval, "limit": limit})
    if not isinstance(raw, list) or not raw:
        raise RuntimeError(f"{source_name} returned empty klines for {binance_symbol} {timeframe}")

    now_ms = int(utc_now().timestamp() * 1000)
    rows: list[dict[str, Any]] = []
    for item in raw:
        open_ms = int(item[0])
        close_ms = int(item[6])
        rows.append(
            {
                "open_time": pd.Timestamp(datetime.fromtimestamp(open_ms / 1000.0, tz=timezone.utc)),
                "close_time": pd.Timestamp(datetime.fromtimestamp(close_ms / 1000.0, tz=timezone.utc)),
                "open": float(item[1]),
                "high": float(item[2]),
                "low": float(item[3]),
                "close": float(item[4]),
                "volume": float(item[5]),
                "is_closed": bool(now_ms > close_ms),
            }
        )
    df = normalize_ohlcv_rows(rows)
    return OHLCVSeries(
        symbol=display_symbol,
        timeframe=timeframe,
        source=source_name,
        df=df,
        market_state="24/7",
        latest_quote_price=float(df["close"].iloc[-1]),
    )


def _fetch_okx_candles(
    session: requests.Session,
    okx_spot: str,
    display_symbol: str,
    timeframe: str,
    limit: int = 300,
    source_label: str = "OKX",
) -> OHLCVSeries:
    bar = OKX_TF_MAP[timeframe]
    url = "https://www.okx.com/api/v5/market/candles"
    payload = get_json(session, url, params={"instId": okx_spot, "bar": bar, "limit": limit})
    data = payload.get("data") or []
    if payload.get("code") != "0" or not data:
        raise RuntimeError(f"OKX returned no candles for {okx_spot} {timeframe}: {payload.get('msg')}")

    rows: list[dict[str, Any]] = []
    for item in data:
        open_ms = int(item[0])
        o_ts = pd.Timestamp(datetime.fromtimestamp(open_ms / 1000.0, tz=timezone.utc))
        c_ts = infer_close_time(o_ts, timeframe)
        confirm = str(item[8]) == "1" if len(item) > 8 else True
        rows.append(
            {
                "open_time": o_ts,
                "close_time": c_ts,
                "open": float(item[1]),
                "high": float(item[2]),
                "low": float(item[3]),
                "close": float(item[4]),
                "volume": float(item[5]),
                "is_closed": confirm,
            }
        )
    df = normalize_ohlcv_rows(rows)
    return OHLCVSeries(
        symbol=display_symbol,
        timeframe=timeframe,
        source=source_label,
        df=df,
        market_state="24/7",
        latest_quote_price=float(df["close"].iloc[-1]),
    )


def fetch_crypto_timeframe(
    session: requests.Session,
    asset: AssetConfig,
    timeframe: str,
    limit: int = 300,
) -> OHLCVSeries:
    """Fetch crypto OHLCV with multi-exchange fallback (Binance Vision -> Binance -> OKX -> Yahoo)."""
    errors: list[str] = []

    if asset.binance_futures_symbol:
        # Futures-priced asset (e.g. XAU = Binance XAUUSDT perpetual). Never mix in spot (XAUT) prices silently.
        for source_name, base_url in BINANCE_FUTURES_ENDPOINTS:
            try:
                return _fetch_binance_klines(
                    session,
                    base_url,
                    source_name,
                    asset.binance_futures_symbol,
                    asset.symbol,
                    timeframe,
                    limit=limit,
                    futures=True,
                )
            except Exception as exc:
                errors.append(f"{source_name} {base_url}: {exc}")
        if asset.okx_swap:
            try:
                label = f"OKX {asset.okx_swap} FALLBACK (not Binance {asset.binance_futures_symbol})"
                logger.warning(
                    "Binance Futures klines failed for %s %s; using %s", asset.symbol, timeframe, label
                )
                return _fetch_okx_candles(
                    session, asset.okx_swap, asset.symbol, timeframe, limit=limit, source_label=label
                )
            except Exception as exc:
                errors.append(f"OKX swap: {exc}")
        raise RuntimeError(f"All futures sources failed for {asset.symbol} {timeframe}: {' | '.join(errors)}")

    if asset.binance_symbol:
        for source_name, base_url in BINANCE_ENDPOINTS:
            try:
                return _fetch_binance_klines(
                    session, base_url, source_name, asset.binance_symbol, asset.symbol, timeframe, limit=limit
                )
            except Exception as exc:
                errors.append(f"{source_name}: {exc}")

    if asset.okx_spot:
        try:
            return _fetch_okx_candles(session, asset.okx_spot, asset.symbol, timeframe, limit=limit)
        except Exception as exc:
            errors.append(f"OKX: {exc}")

    if asset.yahoo_symbol:
        try:
            return fetch_yahoo_ohlcv(session, asset.yahoo_symbol, asset.symbol, timeframe, include_pre_post=True)
        except Exception as exc:
            errors.append(f"Yahoo: {exc}")

    raise RuntimeError(f"All crypto sources failed for {asset.symbol} {timeframe}: {' | '.join(errors)}")


def fetch_crypto_all(session: requests.Session, asset: AssetConfig) -> dict[str, OHLCVSeries]:
    """Fetch all configured timeframes for a crypto asset."""
    return {tf: fetch_crypto_timeframe(session, asset, tf) for tf in asset.timeframes}


def _fetch_binance_derivatives(session: requests.Session, asset: AssetConfig) -> CryptoDerivativesSnapshot:
    sym = asset.binance_symbol
    if not sym:
        raise ValueError("Missing binance_symbol")

    prem = get_json(session, "https://fapi.binance.com/fapi/v1/premiumIndex", params={"symbol": sym})
    oi_data = get_json(session, "https://fapi.binance.com/fapi/v1/openInterest", params={"symbol": sym})

    mark_price = float(prem["markPrice"])
    index_price = float(prem["indexPrice"])
    funding_rate = float(prem["lastFundingRate"]) * 100.0
    annualized_funding = funding_rate * 3.0 * 365.0
    basis_pct = ((mark_price - index_price) / index_price) * 100.0 if index_price else None
    oi_coins = float(oi_data["openInterest"])
    oi_usd = oi_coins * mark_price

    ls_ratio: float | None = None
    try:
        ls_raw = get_json(
            session,
            "https://fapi.binance.com/futures/data/globalLongShortAccountRatio",
            params={"symbol": sym, "period": "1h", "limit": 1},
        )
        if isinstance(ls_raw, list) and ls_raw:
            ls_ratio = float(ls_raw[-1]["longShortRatio"])
    except Exception:
        pass

    taker_ratio: float | None = None
    try:
        tk_raw = get_json(
            session,
            "https://fapi.binance.com/futures/data/takerlongshortRatio",
            params={"symbol": sym, "period": "1h", "limit": 1},
        )
        if isinstance(tk_raw, list) and tk_raw:
            taker_ratio = float(tk_raw[-1]["buySellRatio"])
    except Exception:
        pass

    return CryptoDerivativesSnapshot(
        symbol=asset.symbol,
        source="Binance Futures",
        mark_price=mark_price,
        index_price=index_price,
        basis_pct=basis_pct,
        funding_rate_pct=funding_rate,
        annualized_funding_pct=annualized_funding,
        open_interest_coins=oi_coins,
        open_interest_usd=oi_usd,
        long_short_ratio=ls_ratio,
        taker_buy_sell_ratio=taker_ratio,
        sentiment_note=_classify_derivatives_sentiment(funding_rate, ls_ratio, taker_ratio),
    )


def _fetch_okx_derivatives(session: requests.Session, asset: AssetConfig) -> CryptoDerivativesSnapshot:
    inst_id = asset.okx_swap
    if not inst_id:
        raise ValueError("Missing okx_swap")
    ccy = asset.symbol

    fr_res = get_json(session, "https://www.okx.com/api/v5/public/funding-rate", params={"instId": inst_id})
    fr_data = (fr_res.get("data") or [{}])[0]
    funding_rate = float(fr_data["fundingRate"]) * 100.0
    annualized_funding = funding_rate * 3.0 * 365.0

    mk_res = get_json(
        session, "https://www.okx.com/api/v5/public/mark-price", params={"instType": "SWAP", "instId": inst_id}
    )
    mk_data = (mk_res.get("data") or [{}])[0]
    mark_price = float(mk_data["markPx"])

    index_price: float | None = None
    try:
        idx_res = get_json(
            session, "https://www.okx.com/api/v5/market/index-tickers", params={"instId": f"{ccy}-USDT"}
        )
        idx_data = (idx_res.get("data") or [{}])[0]
        if idx_data.get("idxPx"):
            index_price = float(idx_data["idxPx"])
    except Exception:
        pass

    basis_pct = ((mark_price - index_price) / index_price) * 100.0 if index_price else None

    oi_res = get_json(
        session, "https://www.okx.com/api/v5/public/open-interest", params={"instType": "SWAP", "instId": inst_id}
    )
    oi_data = (oi_res.get("data") or [{}])[0]
    oi_coins = float(oi_data["oiCcy"]) if oi_data.get("oiCcy") else None
    oi_usd = float(oi_data["oiUsd"]) if oi_data.get("oiUsd") else None

    ls_ratio: float | None = None
    try:
        ls_res = get_json(
            session,
            "https://www.okx.com/api/v5/rubik/stat/contracts/long-short-account-ratio",
            params={"ccy": ccy, "period": "1H"},
        )
        ls_list = ls_res.get("data") or []
        if ls_list:
            ls_ratio = float(ls_list[0][1])
    except Exception:
        pass

    taker_ratio: float | None = None
    try:
        tk_res = get_json(
            session,
            "https://www.okx.com/api/v5/rubik/stat/taker-volume",
            params={"ccy": ccy, "instType": "CONTRACTS", "period": "1H"},
        )
        tk_list = tk_res.get("data") or []
        if tk_list:
            sell_vol = float(tk_list[0][1])
            buy_vol = float(tk_list[0][2])
            if sell_vol > 0:
                taker_ratio = buy_vol / sell_vol
    except Exception:
        pass

    return CryptoDerivativesSnapshot(
        symbol=asset.symbol,
        source="OKX Swap",
        mark_price=mark_price,
        index_price=index_price,
        basis_pct=basis_pct,
        funding_rate_pct=funding_rate,
        annualized_funding_pct=annualized_funding,
        open_interest_coins=oi_coins,
        open_interest_usd=oi_usd,
        long_short_ratio=ls_ratio,
        taker_buy_sell_ratio=taker_ratio,
        sentiment_note=_classify_derivatives_sentiment(funding_rate, ls_ratio, taker_ratio),
    )


def _classify_derivatives_sentiment(
    funding_rate_pct: float | None,
    ls_ratio: float | None,
    taker_ratio: float | None,
) -> str:
    notes: list[str] = []
    if funding_rate_pct is not None:
        if funding_rate_pct < -0.01:
            notes.append("Funding âm (Short đông, rủi ro Short Squeeze)")
        elif funding_rate_pct > 0.03:
            notes.append("Funding dương cao (Long đông, quá nóng)")
        else:
            notes.append("Funding trung tính")
    if ls_ratio is not None:
        if ls_ratio >= 2.0:
            notes.append(f"L/S {ls_ratio:.2f} (Đám đông nghiêng Long)")
        elif ls_ratio <= 0.8:
            notes.append(f"L/S {ls_ratio:.2f} (Đám đông nghiêng Short)")
        else:
            notes.append(f"L/S {ls_ratio:.2f}")
    if taker_ratio is not None:
        if taker_ratio >= 1.15:
            notes.append("Taker Buy chủ động")
        elif taker_ratio <= 0.85:
            notes.append("Taker Sell chủ động")
    return " | ".join(notes) if notes else "Bình thường"


def fetch_crypto_derivatives(session: requests.Session, asset: AssetConfig) -> CryptoDerivativesSnapshot:
    """Fetch perpetual futures metrics with automatic fallback to OKX Swap (US-friendly)."""
    try:
        return _fetch_binance_derivatives(session, asset)
    except Exception as bin_exc:
        logger.debug("Binance derivatives failed for %s (%s); trying OKX", asset.symbol, bin_exc)
        try:
            return _fetch_okx_derivatives(session, asset)
        except Exception as okx_exc:
            logger.warning("Both Binance and OKX derivatives failed for %s: %s | %s", asset.symbol, bin_exc, okx_exc)
            return CryptoDerivativesSnapshot(
                symbol=asset.symbol,
                source="Unavailable",
                mark_price=None,
                index_price=None,
                basis_pct=None,
                funding_rate_pct=None,
                annualized_funding_pct=None,
                open_interest_coins=None,
                open_interest_usd=None,
                long_short_ratio=None,
                taker_buy_sell_ratio=None,
                sentiment_note="Không lấy được dữ liệu Derivatives",
            )


def fetch_market_sentiment(session: requests.Session) -> MarketSentimentSnapshot:
    """Fetch Crypto Fear & Greed Index and BTC/ETH Dominance."""
    fg_val: int | None = None
    fg_label = "N/A"
    sources: list[str] = []

    try:
        fng = get_json(session, "https://api.alternative.me/fng/", params={"limit": 1})
        item = (fng.get("data") or [{}])[0]
        if item.get("value") is not None:
            fg_val = int(item["value"])
            fg_label = str(item.get("value_classification", ""))
            sources.append("Alternative.me")
    except Exception as exc:
        logger.warning("Fear & Greed fetch failed: %s", exc)

    btc_dom: float | None = None
    eth_dom: float | None = None
    mcap_b: float | None = None
    try:
        cg = get_json(session, "https://api.coingecko.com/api/v3/global")
        data = cg.get("data") or {}
        pct = data.get("market_cap_percentage") or {}
        if pct.get("btc") is not None:
            btc_dom = float(pct["btc"])
        if pct.get("eth") is not None:
            eth_dom = float(pct["eth"])
        total_mcap = (data.get("total_market_cap") or {}).get("usd")
        if total_mcap is not None:
            mcap_b = float(total_mcap) / 1e9
        sources.append("CoinGecko")
    except Exception as exc:
        logger.warning("CoinGecko global fetch failed: %s", exc)

    return MarketSentimentSnapshot(
        fear_greed_value=fg_val,
        fear_greed_label=fg_label,
        btc_dominance_pct=btc_dom,
        eth_dominance_pct=eth_dom,
        total_mcap_usd_b=mcap_b,
        source=" + ".join(sources) if sources else "Unavailable",
    )
