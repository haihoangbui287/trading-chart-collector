"""Domain models for OHLCV series, technical indicators, derivatives, and sheet outputs."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pandas as pd


@dataclass
class OHLCVSeries:
    """Standardized OHLCV candlestick dataset for one (asset, timeframe)."""

    symbol: str
    timeframe: str
    source: str
    df: pd.DataFrame  # Columns: open_time, close_time, open, high, low, close, volume, is_closed
    market_state: str = "24/7"
    latest_quote_price: float | None = None
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class TimeframeSnapshot:
    """Computed technical indicator snapshot and scoring for a single timeframe."""

    symbol: str
    name: str
    category: str
    currency: str
    timeframe: str
    source: str
    market_state: str
    candle_time_local: str
    candle_status: str  # "Đã đóng" | "Đang chạy"
    open: float
    high: float
    low: float
    close: float
    prev_close: float | None
    change_pct: float | None
    volume: float
    vol_ratio: float | None
    ema7: float | None
    ema20: float | None
    ema50: float | None
    ema200: float | None
    sma20: float | None
    pct_vs_ema20: float | None
    pct_vs_ema50: float | None
    pct_vs_ema200: float | None
    ma_alignment: str
    rsi14: float | None
    rsi14_prev: float | None
    rsi_status: str
    stoch_k: float | None
    stoch_d: float | None
    macd: float | None
    macd_signal: float | None
    macd_hist: float | None
    macd_state: str
    bb_upper: float | None
    bb_mid: float | None
    bb_lower: float | None
    bb_width_pct: float | None
    bb_pct_b: float | None
    atr14: float | None
    atr_pct: float | None
    adx14: float | None
    plus_di: float | None
    minus_di: float | None
    pivot: float | None
    r1: float | None
    s1: float | None
    r2: float | None
    s2: float | None
    swing_high_20: float | None
    swing_low_20: float | None
    swing_high_50: float | None
    swing_low_50: float | None
    candle_pattern: str
    structure: str
    tf_score: float
    signal_summary: str
    last_closed_close: float | None = None
    last_closed_rsi14: float | None = None
    last_closed_time_local: str = ""
    trama: float | None = None
    trama_state: str = ""
    sr_resistance: float | None = None
    sr_support: float | None = None
    vol_osc_pct: float | None = None
    sr_break_signal: str = ""
    history_df: pd.DataFrame | None = None


@dataclass
class AssetSummary:
    """Multi-timeframe confluence summary and $100 fixed-risk trade sizing for one asset."""

    symbol: str
    name: str
    category: str
    currency: str
    current_price: float
    change_1h_pct: float | None
    change_1d_pct: float | None
    score_1m: float | None
    score_1w: float | None
    score_1d: float | None
    score_4h: float | None
    score_1h: float | None
    weighted_score: float
    rating_5_tier: str
    trigger_1h: str
    rsi_4h: float | None
    rsi_1d: float | None
    ema20_4h: float | None
    ema50_4h: float | None
    atr_4h_pct: float | None
    support_near: float | None
    resistance_near: float | None
    suggested_sl_pct: float | None
    suggested_position_usd: float | None
    tp1_price: float | None
    tp2_price: float | None
    alerts: str
    source_summary: str
    volume_1d: float | None = None
    vol_ratio_1d: float | None = None
    vol_ratio_4h: float | None = None
    dollar_vol_1d: float | None = None


@dataclass
class CryptoDerivativesSnapshot:
    """Perpetual futures and sentiment metrics for a crypto asset."""

    symbol: str
    source: str
    mark_price: float | None
    index_price: float | None
    basis_pct: float | None
    funding_rate_pct: float | None
    annualized_funding_pct: float | None
    open_interest_coins: float | None
    open_interest_usd: float | None
    long_short_ratio: float | None
    taker_buy_sell_ratio: float | None
    sentiment_note: str


@dataclass
class MarketSentimentSnapshot:
    """Global crypto sentiment metrics (Fear & Greed + BTC Dominance)."""

    fear_greed_value: int | None
    fear_greed_label: str
    btc_dominance_pct: float | None
    eth_dominance_pct: float | None
    total_mcap_usd_b: float | None
    source: str


@dataclass
class ActiveOrderStatus:
    """Live tracking status for an open or pending order read from 'Nhat ky Lenh'."""

    row_num: int
    order_time: str
    symbol: str
    timeframe: str
    direction: str
    status: str
    entry: float
    sl: float
    tp1: float | None
    tp2: float | None
    capital_usd: float | None
    live_price: float | None
    unrealized_pnl_usd: float | None
    unrealized_r: float | None
    dist_to_entry_pct: float | None
    dist_to_sl_pct: float | None
    dist_to_tp1_pct: float | None
    dist_to_tp2_pct: float | None
    alert: str
    strategy: str = ""
    tp1_hit: bool = False
    realized_partial_pnl: float = 0.0
    timeframe_group: str = ""


@dataclass
class ShortTimeframeSummary:
    """Short-timeframe (15M - 30M - 1H) intraday setup summary for one asset."""

    symbol: str
    name: str
    category: str
    currency: str
    current_price: float
    chg_15m_pct: float | None
    chg_30m_pct: float | None
    chg_1h_pct: float | None
    score_15m: float | None
    score_30m: float | None
    score_1h: float | None
    short_weighted_score: float
    short_rating: str
    context_4h_score: float | None
    rsi_15m: float | None
    rsi_30m: float | None
    rsi_1h: float | None
    ema20_15m: float | None
    ema20_30m: float | None
    ema20_1h: float | None
    macd_15m_state: str
    macd_30m_state: str
    macd_1h_state: str
    atr_15m_pct: float | None
    atr_1h_pct: float | None
    s1_1h: float | None
    r1_1h: float | None
    swing_low_15m: float | None
    swing_high_15m: float | None
    short_sl_pct: float | None
    short_pos_usd: float | None
    short_tp1: float | None
    short_tp2: float | None
    short_signal: str
    source_summary: str
    trama_1h: float | None = None
    sr_break_15m_1h: str = ""


@dataclass
class AssetPerformanceRow:
    """Aggregated performance stats for one asset from 'Nhat ky Lenh'."""

    symbol: str
    total_orders: int
    closed_orders: int
    open_orders: int
    pending_orders: int
    wins: int
    losses: int
    win_rate_pct: float
    net_pnl_usd: float


@dataclass
class ClosedTradeSummary:
    """Compact summary of a completed trade from 'Nhat ky Lenh'."""

    order_time: str
    symbol: str
    timeframe: str
    direction: str
    entry: float | None
    exit_price: float | None
    pnl_usd: float
    status: str
    note: str
    strategy: str = ""


@dataclass
class StrategyPerformanceRow:
    """Aggregated performance stats for one trading strategy/method."""

    strategy: str
    label: str
    total_orders: int
    closed_orders: int
    open_orders: int
    pending_orders: int
    wins: int
    losses: int
    win_rate_pct: float
    net_pnl_usd: float
    profit_factor: float
    expectancy_usd: float


@dataclass
class TimeframePerformanceRow:
    """Aggregated performance stats for one timeframe bucket (not a strategy method)."""

    timeframe_group: str
    label: str
    total_orders: int
    closed_orders: int
    open_orders: int
    pending_orders: int
    wins: int
    losses: int
    win_rate_pct: float
    net_pnl_usd: float
    profit_factor: float
    expectancy_usd: float


@dataclass
class TradingPerformanceSummary:
    """Overall trading performance summary calculated from 'Nhat ky Lenh'."""

    total_orders: int
    closed_orders: int
    open_orders: int
    pending_orders: int
    wins: int
    losses: int
    win_rate_pct: float
    net_pnl_usd: float
    gross_profit_usd: float
    gross_loss_usd: float
    profit_factor: float
    avg_pnl_usd: float
    expectancy_usd: float = 0.0
    max_drawdown_usd: float = 0.0
    by_asset: list[AssetPerformanceRow] = field(default_factory=list)
    by_strategy: list[StrategyPerformanceRow] = field(default_factory=list)
    by_timeframe: list[TimeframePerformanceRow] = field(default_factory=list)
    best_strategy: str = ""
    recent_closed: list[ClosedTradeSummary] = field(default_factory=list)
