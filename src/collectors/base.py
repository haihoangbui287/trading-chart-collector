"""Shared OHLCV normalization and timeframe resampling helpers."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable

import pandas as pd


REQUIRED_COLUMNS = [
    "open_time",
    "close_time",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "is_closed",
]

TF_SECONDS = {
    "15M": 15 * 60,
    "30M": 30 * 60,
    "1H": 3600,
    "4H": 4 * 3600,
    "1D": 86400,
    "1W": 7 * 86400,
    "1M": 30 * 86400,
}


def utc_now() -> pd.Timestamp:
    """Return current timezone-aware UTC Timestamp."""
    return pd.Timestamp(datetime.now(timezone.utc))


def normalize_ohlcv_rows(rows: Iterable[dict]) -> pd.DataFrame:
    """Convert raw bar dictionaries into a clean, sorted, deduplicated OHLCV DataFrame."""
    df = pd.DataFrame(list(rows))
    if df.empty:
        return pd.DataFrame(columns=REQUIRED_COLUMNS)

    df["open_time"] = pd.to_datetime(df["open_time"], utc=True)
    df["close_time"] = pd.to_datetime(df["close_time"], utc=True)
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["volume"] = df["volume"].fillna(0.0)
    df["is_closed"] = df["is_closed"].astype(bool)

    df = df.dropna(subset=["open_time", "open", "high", "low", "close"])
    df = df.sort_values("open_time").drop_duplicates(subset=["open_time"], keep="last")
    return df[REQUIRED_COLUMNS].reset_index(drop=True)


def infer_close_time(open_time: pd.Timestamp, timeframe: str) -> pd.Timestamp:
    """Estimate candle close time in UTC given open_time and timeframe."""
    if timeframe == "1M":
        return (open_time + pd.offsets.MonthBegin(1)) - pd.Timedelta(seconds=1)
    if timeframe == "1W":
        return open_time + pd.Timedelta(days=7) - pd.Timedelta(seconds=1)
    seconds = TF_SECONDS.get(timeframe, 3600)
    return open_time + pd.Timedelta(seconds=seconds) - pd.Timedelta(seconds=1)


def resample_ohlcv(
    df: pd.DataFrame,
    target_timeframe: str,
    now_utc: pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Resample 1H->4H or 1D->1W/1M OHLCV data safely for pandas 3.x."""
    if df.empty:
        return pd.DataFrame(columns=REQUIRED_COLUMNS)

    now_ts = now_utc or utc_now()
    work = df.copy().sort_values("open_time").set_index("open_time")

    if target_timeframe == "4H":
        rule = "4h"
        offset = pd.Timedelta(hours=4) - pd.Timedelta(seconds=1)
    elif target_timeframe == "1W":
        rule = "W-FRI"
        offset = pd.Timedelta(seconds=0)
    elif target_timeframe == "1M":
        rule = "ME"
        offset = pd.Timedelta(seconds=0)
    else:
        raise ValueError(f"Unsupported resample target timeframe: {target_timeframe}")

    agg = work.resample(rule, label="left" if target_timeframe == "4H" else "right").agg(
        {
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
            "volume": "sum",
            "close_time": "max",
            "is_closed": "all",
        }
    )
    agg = agg.dropna(subset=["open", "high", "low", "close"]).reset_index()

    rows: list[dict] = []
    for idx, row in agg.iterrows():
        o_ts = pd.Timestamp(row["open_time"])
        if target_timeframe == "4H":
            expected_end = o_ts + offset
            is_closed = bool(now_ts >= expected_end) or (idx < len(agg) - 1)
            c_ts = expected_end
        else:
            # For W-FRI and ME, open_time from resample(label='right') is period end date
            period_end = o_ts.normalize() + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
            is_closed = bool(now_ts >= period_end) or (idx < len(agg) - 1)
            c_ts = pd.Timestamp(row["close_time"]) if pd.notna(row["close_time"]) else period_end
        rows.append(
            {
                "open_time": o_ts,
                "close_time": c_ts,
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row["volume"]),
                "is_closed": is_closed,
            }
        )
    return normalize_ohlcv_rows(rows)
