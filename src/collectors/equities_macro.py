"""Yahoo Finance and Nasdaq 23/5 collector for US equities, macro benchmarks, and fallback quotes."""

from __future__ import annotations

import logging
import re
from datetime import datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from src.collectors.base import infer_close_time, normalize_ohlcv_rows, resample_ohlcv, utc_now
from src.config import AssetConfig
from src.models import OHLCVSeries
from src.utils.http import get_json

logger = logging.getLogger(__name__)

NY_TZ = ZoneInfo("America/New_York")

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

NASDAQ_CHART_URL = "https://api.nasdaq.com/api/quote/{symbol}/chart"
_TIME_12H_RE = re.compile(r"(\d{1,2}):(\d{2})\s*(AM|PM)", re.IGNORECASE)


def is_us_23x5_overnight_window(now_utc: datetime) -> bool:
    """Return True when NY time is inside the 23/5 Overnight session (21:00-04:00 ET, Sun night-Fri AM)."""
    now_ny = now_utc.astimezone(NY_TZ)
    wd = now_ny.isoweekday()  # 1=Mon .. 7=Sun
    hhmm = now_ny.hour * 60 + now_ny.minute
    if wd == 7 and hhmm >= 21 * 60:
        return True
    if 1 <= wd <= 5 and hhmm < 4 * 60:
        return True
    if 1 <= wd <= 4 and hhmm >= 21 * 60:
        return True
    return False


def get_us_23x5_session_state(now_utc: datetime | None = None) -> str:
    """Return real-time US equity 23/5 session state from New York wall-clock time."""
    now_dt = now_utc or datetime.now(timezone.utc)
    now_ny = now_dt.astimezone(NY_TZ)
    wd = now_ny.isoweekday()  # 1=Mon .. 7=Sun
    hhmm = now_ny.hour * 60 + now_ny.minute
    if is_us_23x5_overnight_window(now_dt):
        return "OVERNIGHT (23/5)"
    if 1 <= wd <= 5:
        if 4 * 60 <= hhmm < 9 * 60 + 30:
            return "PRE"
        if 9 * 60 + 30 <= hhmm < 16 * 60:
            return "REGULAR"
        if 16 * 60 <= hhmm < 20 * 60:
            return "POST"
    return "CLOSED"


def _detect_yahoo_market_state(
    meta: dict[str, Any],
    now_sec: float,
    is_us_stock: bool = False,
    has_live_overnight: bool = False,
) -> str:
    state = str(meta.get("marketState") or "").upper()
    if state in {"REGULAR", "PRE", "POST"}:
        return state
    periods = meta.get("currentTradingPeriod") or {}
    for key, label in (("regular", "REGULAR"), ("pre", "PRE"), ("post", "POST")):
        p = periods.get(key) or {}
        if p.get("start") and p.get("end") and p["start"] <= now_sec <= p["end"]:
            return label
    now_dt = datetime.fromtimestamp(now_sec, tz=timezone.utc)
    if is_us_stock and (has_live_overnight or is_us_23x5_overnight_window(now_dt)):
        if is_us_23x5_overnight_window(now_dt):
            return "OVERNIGHT (23/5)"
    if state:
        return state
    return "CLOSED"


def _parse_nasdaq_point_time(
    x_ms: float | int,
    z_meta: dict[str, Any] | None,
    now_utc: datetime,
) -> pd.Timestamp:
    """Convert Nasdaq chart `x` epoch-ms (which encodes NY wall-clock time as UTC) to true UTC."""
    raw_utc = datetime.fromtimestamp(float(x_ms) / 1000.0, tz=timezone.utc)
    ny_wall_utc = raw_utc.replace(tzinfo=None).replace(tzinfo=NY_TZ).astimezone(timezone.utc)

    time_text = ""
    if isinstance(z_meta, dict):
        time_text = str(z_meta.get("time") or z_meta.get("dateTime") or "")
    match = _TIME_12H_RE.search(time_text)
    if match:
        hour_12 = int(match.group(1))
        minute = int(match.group(2))
        ampm = match.group(3).upper()
        hour_24 = (hour_12 % 12) + (12 if ampm == "PM" else 0)

        raw_in_ny = raw_utc.astimezone(NY_TZ)
        if raw_in_ny.hour == hour_24 and raw_in_ny.minute == minute:
            return pd.Timestamp(raw_utc)
        if raw_utc.hour == hour_24 and raw_utc.minute == minute:
            return pd.Timestamp(ny_wall_utc)

    if ny_wall_utc <= now_utc + timedelta(minutes=15):
        return pd.Timestamp(ny_wall_utc)
    return pd.Timestamp(raw_utc)


def parse_nasdaq_chart_points(
    payload: dict[str, Any],
    now_utc: datetime | None = None,
) -> pd.DataFrame:
    """Parse Nasdaq charttype=rs payload into sorted UTC 1-minute (timestamp, price, volume) rows."""
    data = payload.get("data") or {}
    chart = data.get("chart") or []
    if not chart:
        return pd.DataFrame(columns=["timestamp", "price", "volume"])

    now_dt = now_utc or datetime.now(timezone.utc)
    rows: list[dict[str, Any]] = []
    for pt in chart:
        x_val = pt.get("x")
        y_val = pt.get("y")
        if x_val is None or y_val is None:
            continue
        try:
            price = float(y_val)
            vol_raw = pt.get("w")
            vol = float(vol_raw) if vol_raw is not None else 0.0
            ts = _parse_nasdaq_point_time(x_val, pt.get("z"), now_dt)
        except (TypeError, ValueError):
            continue
        rows.append({"timestamp": ts, "price": price, "volume": max(0.0, vol)})

    if not rows:
        return pd.DataFrame(columns=["timestamp", "price", "volume"])

    df = pd.DataFrame(rows)
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    df = df.sort_values("timestamp").drop_duplicates(subset=["timestamp"], keep="last").reset_index(drop=True)
    return df


def fetch_nasdaq_intraday_1m(
    session: requests.Session,
    symbol: str,
    now_utc: datetime | None = None,
) -> pd.DataFrame:
    """Fetch 23/5 live 1-minute chart points for a US stock from Nasdaq API."""
    url = NASDAQ_CHART_URL.format(symbol=symbol.upper())
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Referer": f"https://www.nasdaq.com/market-activity/stocks/{symbol.lower()}",
    }
    resp = session.get(
        url,
        params={"assetclass": "stocks", "charttype": "rs"},
        headers=headers,
        timeout=12.0,
    )
    resp.raise_for_status()
    payload = resp.json()
    return parse_nasdaq_chart_points(payload, now_utc=now_utc)


def resample_nasdaq_points_to_ohlcv(
    points_df: pd.DataFrame,
    timeframe: str,
    now_utc: pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Aggregate 1-minute (timestamp, price, volume) points into 15M/30M/1H OHLCV bars."""
    rule_map = {"15M": "15min", "30M": "30min", "1H": "1h"}
    if timeframe not in rule_map:
        raise ValueError(f"Unsupported Nasdaq resample timeframe: {timeframe}")
    if points_df.empty:
        return pd.DataFrame(columns=["open_time", "close_time", "open", "high", "low", "close", "volume", "is_closed"])

    now_ts = now_utc or utc_now()
    work = points_df.copy().sort_values("timestamp").set_index("timestamp")
    agg = work.resample(rule_map[timeframe], label="left").agg(
        open=("price", "first"),
        high=("price", "max"),
        low=("price", "min"),
        close=("price", "last"),
        volume=("volume", "sum"),
    )
    agg = agg.dropna(subset=["open", "high", "low", "close"]).reset_index()

    rows: list[dict[str, Any]] = []
    for _, row in agg.iterrows():
        o_ts = pd.Timestamp(row["open_time"] if "open_time" in row else row["timestamp"])
        c_ts = infer_close_time(o_ts, timeframe)
        rows.append(
            {
                "open_time": o_ts,
                "close_time": c_ts,
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row["volume"]),
                "is_closed": bool(now_ts >= c_ts),
            }
        )
    return normalize_ohlcv_rows(rows)


def merge_yahoo_and_nasdaq_intraday(
    df_yahoo: pd.DataFrame,
    nasdaq_points: pd.DataFrame,
    timeframe: str,
    now_utc: pd.Timestamp | None = None,
) -> tuple[pd.DataFrame, bool]:
    """Fill overnight/trailing intraday OHLCV gaps in Yahoo data using Nasdaq 23/5 points."""
    if nasdaq_points.empty:
        return df_yahoo, False

    df_nasdaq = resample_nasdaq_points_to_ohlcv(nasdaq_points, timeframe, now_utc=now_utc)
    if df_nasdaq.empty:
        return df_yahoo, False
    if df_yahoo.empty:
        return df_nasdaq, True

    yahoo_times = set(df_yahoo["open_time"])
    missing_bars = df_nasdaq[~df_nasdaq["open_time"].isin(yahoo_times)]
    if missing_bars.empty:
        return df_yahoo, False

    combined = pd.concat([df_yahoo, missing_bars], ignore_index=True)
    return normalize_ohlcv_rows(combined.to_dict("records")), True


def merge_nasdaq_daily_bar(
    df_yahoo_1d: pd.DataFrame,
    nasdaq_points: pd.DataFrame,
) -> tuple[pd.DataFrame, bool]:
    """Append an in-progress 1D bar for today's 23/5 session before regular market open."""
    if nasdaq_points.empty or df_yahoo_1d.empty:
        return df_yahoo_1d, False

    pts = nasdaq_points.copy()
    pts["ny_ts"] = pts["timestamp"].dt.tz_convert(NY_TZ)
    # Shift +3h so 21:00 ET session start maps to the next NY trading calendar date.
    pts["trading_date"] = (pts["ny_ts"] + timedelta(hours=3)).dt.date

    latest_session_date = pts["trading_date"].max()
    last_yahoo_ny_date = pd.Timestamp(df_yahoo_1d["open_time"].iloc[-1]).tz_convert(NY_TZ).date()
    if latest_session_date <= last_yahoo_ny_date:
        return df_yahoo_1d, False

    session_pts = pts[pts["trading_date"] == latest_session_date].sort_values("timestamp")
    if session_pts.empty:
        return df_yahoo_1d, False

    o_ts = pd.Timestamp(session_pts["timestamp"].iloc[0])
    session_end_ny = datetime.combine(latest_session_date, time(20, 0), tzinfo=NY_TZ)
    c_ts = pd.Timestamp(session_end_ny.astimezone(timezone.utc)) - pd.Timedelta(seconds=1)

    new_bar = {
        "open_time": o_ts,
        "close_time": c_ts,
        "open": float(session_pts["price"].iloc[0]),
        "high": float(session_pts["price"].max()),
        "low": float(session_pts["price"].min()),
        "close": float(session_pts["price"].iloc[-1]),
        "volume": float(session_pts["volume"].sum()),
        "is_closed": False,
    }
    combined = pd.concat([df_yahoo_1d, pd.DataFrame([new_bar])], ignore_index=True)
    return normalize_ohlcv_rows(combined.to_dict("records")), True


def fetch_yahoo_ohlcv(
    session: requests.Session,
    yahoo_symbol: str,
    display_symbol: str,
    timeframe: str,
    include_pre_post: bool = True,
    is_us_stock: bool = False,
    nasdaq_points: pd.DataFrame | None = None,
    has_live_overnight: bool = False,
) -> OHLCVSeries:
    """Fetch OHLCV candles from Yahoo Finance v8 chart API (with 1H->4H resampling)."""
    if timeframe == "4H":
        base_series = fetch_yahoo_ohlcv(
            session=session,
            yahoo_symbol=yahoo_symbol,
            display_symbol=display_symbol,
            timeframe="1H",
            include_pre_post=include_pre_post,
            is_us_stock=is_us_stock,
            nasdaq_points=nasdaq_points,
            has_live_overnight=has_live_overnight,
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

    source = "Yahoo Finance"
    fullday_price = meta.get("fulldayPrice") if include_pre_post else None
    latest_price = fullday_price if fullday_price is not None else meta.get("regularMarketPrice")

    if nasdaq_points is not None and not nasdaq_points.empty:
        merged = False
        if timeframe in {"15M", "30M", "1H"}:
            df, merged = merge_yahoo_and_nasdaq_intraday(df, nasdaq_points, timeframe, now_utc=now_ts)
        elif timeframe == "1D":
            df, merged = merge_nasdaq_daily_bar(df, nasdaq_points)
        if merged:
            source = "Yahoo Finance + Nasdaq 23/5"
            latest_price = float(nasdaq_points["price"].iloc[-1])

    market_state = _detect_yahoo_market_state(
        meta,
        now_sec,
        is_us_stock=is_us_stock,
        has_live_overnight=has_live_overnight,
    )
    return OHLCVSeries(
        symbol=display_symbol,
        timeframe=timeframe,
        source=source,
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

    is_us_stock = asset.category == "us_stock"
    include_pre_post = asset.category in {"us_stock", "macro_yahoo", "commodity"}
    nasdaq_points: pd.DataFrame | None = None
    has_live_overnight = False
    if is_us_stock:
        try:
            nasdaq_points = fetch_nasdaq_intraday_1m(session, asset.symbol)
            has_live_overnight = not nasdaq_points.empty and is_us_23x5_overnight_window(datetime.now(timezone.utc))
        except Exception as exc:
            logger.warning("Nasdaq 23/5 supplement failed for %s (falling back to Yahoo): %s", asset.symbol, exc)
            nasdaq_points = None

    series_map: dict[str, OHLCVSeries] = {}

    # Cache 1H so 4H reuses it without a duplicate Yahoo HTTP call.
    cached_1h: OHLCVSeries | None = None
    for tf in asset.timeframes:
        if tf == "1H":
            cached_1h = fetch_yahoo_ohlcv(
                session,
                asset.yahoo_symbol,
                asset.symbol,
                "1H",
                include_pre_post=include_pre_post,
                is_us_stock=is_us_stock,
                nasdaq_points=nasdaq_points,
                has_live_overnight=has_live_overnight,
            )
            series_map["1H"] = cached_1h
        elif tf == "4H":
            if cached_1h is None:
                cached_1h = fetch_yahoo_ohlcv(
                    session,
                    asset.yahoo_symbol,
                    asset.symbol,
                    "1H",
                    include_pre_post=include_pre_post,
                    is_us_stock=is_us_stock,
                    nasdaq_points=nasdaq_points,
                    has_live_overnight=has_live_overnight,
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
                session,
                asset.yahoo_symbol,
                asset.symbol,
                tf,
                include_pre_post=include_pre_post,
                is_us_stock=is_us_stock,
                nasdaq_points=nasdaq_points,
                has_live_overnight=has_live_overnight,
            )
    return series_map
