"""Trading Bot strategy engine implementing Long/Short Multi-TF & 15M-30M-1H skills."""

from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from src.models import (
    ActiveOrderStatus,
    AssetSummary,
    CryptoDerivativesSnapshot,
    ShortTimeframeSummary,
    TradingPerformanceSummary,
)

CORRELATED_CRYPTO_BASKET = {"BTC", "ETH", "BNB"}
MAX_CONCURRENT_AI_SHORTS = 3
MAX_AI_SHORT_RISK_USD = 200.0

BTC_DCA_ZONES: tuple[tuple[float, str, int], ...] = (
    (30500.0, "Đáy chu kỳ sâu (-75% Bear)", 30),
    (35000.0, "Pivot S2 1D ($35,000)", 20),
    (37000.0, "Balanced Price On-chain ($37,000)", 30),
    (39200.0, "Pivot S2 1M ($39,200)", 25),
    (40500.0, "Pivot S1 1D ($40,500)", 25),
)

_REVERSAL_BULL_PATTERNS = {
    "Bullish Engulfing",
    "Bullish Pinbar",
    "Pinbar Bull (Rút chân)",
    "Bullish Pinbar (Rút chân)",
    "Hammer",
}
_REVERSAL_BEAR_PATTERNS = {
    "Bearish Engulfing",
    "Bearish Pinbar",
    "Bearish Pinbar (Rút đầu)",
    "Shooting Star",
    "Shooting Star (Rút đầu)",
}

TIMEFRAME_SCAN_ORDER: tuple[str, ...] = ("4H", "1H", "30M", "15M", "1D", "1W", "1M")

# Optimized per-method risk allocation for a $10,000 portfolio @ 2x-3x controlled leverage
PORTFOLIO_CAPITAL_DEFAULT_USD = 10000.0
STRATEGY_BASE_RISK_10K: dict[str, float] = {
    "TREND_EMA_1D": 150.0,  # Tier 1 (1.5% NAV, 40% margin $4,000 @ ~2.5x -> max $3.5k/slot)
    "PULLBACK": 130.0,      # Tier 2 (1.3% NAV, 20% margin $2,000 @ 2.5x-3.0x -> max $3.0k/slot)
    "DONCHIAN_1D": 120.0,   # Tier 2 (1.2% NAV, 14% margin $1,400 @ 2.5x -> max $3.0k/slot)
    "VCP": 90.0,            # Tier 2 (0.9% NAV, 8% margin $800 @ 2.5x -> max $2.2k/slot)
    "ORDERFLOW": 50.0,      # Tier 3 (0.5% NAV, 3% margin $300 @ 3.0x -> max $900/slot)
    "MEAN_REV": 30.0,       # Tier 3 (0.3% NAV, 0% Auto @ ATR 1D >= 4.5% -> max $400/slot)
    "SFP": 25.0,            # Tier 3 (0.25% NAV, 0% Auto -> max $400/slot)
}

# Per-order notional cap ensuring slot leverage never exceeds 2x-3x even when ATR is tight
STRATEGY_MAX_NOTIONAL_10K: dict[str, float] = {
    "TREND_EMA_1D": 3500.0,
    "PULLBACK": 3000.0,
    "DONCHIAN_1D": 3000.0,
    "VCP": 2200.0,
    "ORDERFLOW": 900.0,
    "MEAN_REV": 400.0,
    "SFP": 400.0,
}

DEFAULT_US_STOCK_PROFILE: dict[str, Any] = {
    "preferred": ("PULLBACK", "DONCHIAN_1D"),
    "blocked": ("TREND_EMA_1D", "SFP", "MEAN_REV"),
    "block_short": True,
    "block_vcp_1d": True,
    "dca_discount_pct": (15.0, 30.0),
    "require_htf_ema50_align": False,
    "rsi_oversold_block_short": 34.0,
    "pct_ema20_overextended_block_long": 6.5,
    "note": "US Stock (2017-26): Cấm TREND_EMA_1D & Cấm Short; chỉ đánh Long Pullback/4H VCP hoặc DCA chiết khấu 15%-30% từ đỉnh",
}


def _us_profile(
    note: str,
    preferred: tuple[str, ...] = ("PULLBACK", "DONCHIAN_1D"),
    blocked: tuple[str, ...] = ("TREND_EMA_1D", "SFP", "MEAN_REV"),
    require_htf_ema50_align: bool = False,
) -> dict[str, Any]:
    return {
        **DEFAULT_US_STOCK_PROFILE,
        "preferred": preferred,
        "blocked": blocked,
        "require_htf_ema50_align": require_htf_ema50_align,
        "note": note,
    }


HIGH_RISK_AI_SHORT_SYMBOLS: frozenset[str] = frozenset({
    "ANT", "SNDK", "MRVL", "VRT", "CAT", "AMAT", "ORCL", "ARM",
    "COIN", "ISRG", "NVDA", "ETN", "VST", "TSM", "APP",
})

# Conditional Dot-com Crash Defensive Short (strictly No-Short in uptrends;
# unlocks ultra-cautious 35% tactical Short ONLY when confirmed Bearish Stack 1D + RSI 1D > 38 + near EMA20)
AI_DOTCOM_CONDITIONAL_SHORT_SYMBOLS: frozenset[str] = frozenset({
    "AMD", "MU", "PLTR", "GEV", "CEG", "ASML", "LRCX", "KLAC", "ANET", "CRWD",
})

AI_SHORT_BASKET_SYMBOLS: frozenset[str] = HIGH_RISK_AI_SHORT_SYMBOLS | AI_DOTCOM_CONDITIONAL_SHORT_SYMBOLS


def _us_high_risk_short_profile(
    note: str,
    preferred: tuple[str, ...] = ("PULLBACK", "DONCHIAN_1D"),
    blocked: tuple[str, ...] = ("TREND_EMA_1D", "SFP", "MEAN_REV"),
    block_short_strategies: tuple[str, ...] = ("TREND_EMA_1D",),
    require_htf_ema50_align: bool = False,
    require_below_ema50_for_short: bool = False,
    rsi_oversold_block_short: float = 35.0,
    asymmetric_short_scale: float = 0.5,
    pct_ema20_overextended_block_short: float = -6.0,
) -> dict[str, Any]:
    return {
        **DEFAULT_US_STOCK_PROFILE,
        "preferred": preferred,
        "blocked": blocked,
        "block_short_strategies": block_short_strategies,
        "block_short": False,
        "high_risk_short_unlocked": True,
        "asymmetric_short_scale": asymmetric_short_scale,
        "require_htf_ema50_align": require_htf_ema50_align,
        "require_below_ema50_for_short": require_below_ema50_for_short,
        "rsi_oversold_block_short": rsi_oversold_block_short,
        "pct_ema20_overextended_block_short": pct_ema20_overextended_block_short,
        "note": note,
    }


SYMBOL_STRATEGY_PROFILES: dict[str, dict[str, Any]] = {
    # Crypto (2017-2026 & 2025-2026 Bear Backtest: Asym 100L/50S Trend/Donchian + VCP crushes B&H)
    "BTC": {
        "preferred": ("DONCHIAN_1D", "TREND_EMA_1D", "VCP"),
        "blocked": ("PULLBACK", "SFP", "MEAN_REV"),
        "block_vcp_1d": False,
        "asymmetric_short_scale": 0.5,
        "require_htf_ema50_align": False,
        "rsi_oversold_block_short": 32.0,
        "pct_ema20_overextended_block_long": 7.0,
        "note": "BTC (Backtest 17-26): Chủ lực DONCHIAN_1D Asym (+7390% · Calmar 1.29 · 25-26 +12.9% vs B&H -52%) + TREND_EMA_1D + VCP",
    },
    "ETH": {
        "preferred": ("TREND_EMA_1D", "DONCHIAN_1D", "VCP"),
        "blocked": ("PULLBACK", "SFP", "MEAN_REV"),
        "block_vcp_1d": False,
        "asymmetric_short_scale": 0.5,
        "require_htf_ema50_align": False,
        "rsi_oversold_block_short": 32.0,
        "pct_ema20_overextended_block_long": 7.0,
        "note": "ETH (Backtest 17-26): Chủ lực TREND_EMA_1D Asym (+2609% · 25-26 +177.4% vs B&H -58%) + DONCHIAN_1D (+3077%); chặn PULLBACK (-34%)",
    },
    "SOL": {
        "preferred": ("DONCHIAN_1D", "VCP", "TREND_EMA_1D"),
        "blocked": ("PULLBACK", "SFP", "MEAN_REV"),
        "block_vcp_1d": False,
        "asymmetric_short_scale": 0.5,
        "require_htf_ema50_align": False,
        "rsi_oversold_block_short": 33.0,
        "pct_ema20_overextended_block_long": 7.0,
        "note": "SOL (Backtest 20-26): Chủ lực DONCHIAN_1D Asym (+10283% · Calmar 1.65) + VCP (+683% · PF 2.97 · WR 76% · 25-26 +73%); chặn PULLBACK (-51%)",
    },
    "BNB": {
        "preferred": ("TREND_EMA_1D", "DONCHIAN_1D"),
        "blocked": ("PULLBACK", "VCP", "SFP", "MEAN_REV"),
        "block_vcp_1d": True,
        "asymmetric_short_scale": 0.5,
        "require_htf_ema50_align": False,
        "rsi_oversold_block_short": 32.0,
        "pct_ema20_overextended_block_long": 7.0,
        "note": "BNB (Backtest 17-26): Chỉ đánh 1D TREND_EMA_1D Asym (+2475% · 25-26 +44.6%) + DONCHIAN_1D (+1897%); chặn VCP/SFP/MEAN_REV",
    },
    # Gold Futures (COMEX GC=F · 2,506 bars 2017-2026)
    "XAU": {
        "preferred": ("TREND_EMA_1D", "PULLBACK", "VCP"),
        "blocked": ("DONCHIAN_1D", "SFP", "MEAN_REV"),
        "block_short": False,
        "block_vcp_1d": False,
        "asymmetric_short_scale": 0.5,
        "require_htf_ema50_align": False,
        "rsi_oversold_block_short": 33.0,
        "pct_ema20_overextended_block_long": 5.0,
        "note": "XAU (Backtest 17-26): Chủ lực TREND_EMA_1D Asym (25-26 +63.1% vs B&H +38.5%, PF 2.46) + PULLBACK (+83%, WR 63%); chặn DONCHIAN/SFP",
    },
    # US Stocks — Strict No-Short (40 tickers where Shorting empirically loses money vs Long-only)
    "GOOGL": _us_profile("GOOGL (Backtest 17-26): Cấm Short -> chủ lực TREND_EMA_1D Long (+344%, PF 2.65, 25-26 +70%) + VCP", preferred=("TREND_EMA_1D", "VCP", "PULLBACK"), blocked=("SFP", "MEAN_REV")),
    "PANW": _us_profile("PANW (Backtest 17-26): Cấm Short -> TREND_EMA_1D Long (+442%, PF 2.37, 25-26 +53%) + DONCHIAN_1D", preferred=("TREND_EMA_1D", "DONCHIAN_1D", "PULLBACK"), blocked=("SFP", "MEAN_REV"), require_htf_ema50_align=True),
    "WMT": _us_profile("WMT (Backtest 17-26): Cấm Short -> TREND_EMA_1D Long (+167%, PF 2.49) + DONCHIAN_1D", preferred=("TREND_EMA_1D", "DONCHIAN_1D"), blocked=("SFP", "MEAN_REV"), require_htf_ema50_align=True),
    "MPC": _us_profile("MPC (Backtest 17-26): Cấm Short -> TREND_EMA_1D Long (+382%, PF 3.13, 25-26 +96%) + VCP", preferred=("TREND_EMA_1D", "VCP", "DONCHIAN_1D"), blocked=("SFP", "MEAN_REV")),
    "LRCX": _us_profile("LRCX (Backtest 17-26): Khóa Short (25-26 +159%) -> TREND_EMA_1D Long (+601%, PF 2.65) + DONCHIAN_1D", preferred=("TREND_EMA_1D", "DONCHIAN_1D"), blocked=("SFP", "MEAN_REV")),
    "ASML": _us_profile("ASML (Backtest 17-26): Khóa Short -> TREND_EMA_1D Long (+493%, Calmar 0.66) + PULLBACK", preferred=("TREND_EMA_1D", "PULLBACK"), blocked=("SFP", "MEAN_REV")),
    "PLTR": _us_profile("PLTR (Backtest 20-26): Khóa Short (Short -5.6%) -> TREND_EMA_1D Long (+139%) + SFP Long", preferred=("TREND_EMA_1D", "SFP", "PULLBACK"), blocked=("MEAN_REV",)),
    "META": _us_profile("META (Backtest 17-26): Cấm Short -> TREND_EMA_1D Long (+419%, PF 2.54) + DONCHIAN_1D", preferred=("TREND_EMA_1D", "DONCHIAN_1D", "PULLBACK"), blocked=("SFP", "MEAN_REV")),
    "RTX": _us_profile("RTX (Backtest 17-26): Cấm Short -> TREND_EMA_1D Long (+78%, 25-26 +31%) + DONCHIAN_1D", preferred=("TREND_EMA_1D", "DONCHIAN_1D"), blocked=("SFP", "MEAN_REV"), require_htf_ema50_align=True),
    "COST": _us_profile("COST (Backtest 17-26): Cấm Short -> DONCHIAN_1D Long (+304%, Calmar 1.22, PF 4.55) + TREND_EMA_1D", preferred=("DONCHIAN_1D", "TREND_EMA_1D"), blocked=("SFP", "MEAN_REV"), require_htf_ema50_align=True),
    "MU": _us_profile("MU (Backtest 17-26): Khóa Short (Short -18%, B&H +822%) -> DONCHIAN_1D Long (+573%, 25-26 +485%) + SFP Long", preferred=("DONCHIAN_1D", "SFP", "PULLBACK"), blocked=("TREND_EMA_1D", "MEAN_REV")),
    "GEV": _us_profile("GEV (Backtest 24-26): Khóa Short (B&H +127%) -> DONCHIAN_1D Long (+143%, Calmar 1.42, PF 2.97) + VCP", preferred=("DONCHIAN_1D", "VCP", "PULLBACK"), blocked=("TREND_EMA_1D", "SFP", "MEAN_REV")),
    "UNH": _us_profile("UNH (Backtest 17-26): Cấm Short -> DONCHIAN_1D Long (25-26 +45.5% vs B&H -29%) + DCA -15%..-30%", preferred=("DONCHIAN_1D", "PULLBACK"), blocked=("TREND_EMA_1D", "SFP", "MEAN_REV")),
    "JPM": _us_profile("JPM (Backtest 17-26): Cấm Short/EMA 1D -> DONCHIAN_1D Long (+98%, 25-26 +34%) + PULLBACK", preferred=("DONCHIAN_1D", "PULLBACK"), blocked=("TREND_EMA_1D", "SFP", "MEAN_REV")),
    "BRK.B": _us_profile("BRK.B (Backtest 17-26): Cấm Short/EMA 1D -> DONCHIAN_1D Long (+51%) + SFP Long + DCA", preferred=("DONCHIAN_1D", "SFP", "PULLBACK"), blocked=("TREND_EMA_1D", "MEAN_REV"), require_htf_ema50_align=True),
    "AVGO": _us_profile("AVGO (Backtest 17-26): Cấm Short/EMA 1D -> ưu tiên DCA -15%..-30% + DONCHIAN_1D / PULLBACK Long", preferred=("DONCHIAN_1D", "PULLBACK"), blocked=("TREND_EMA_1D", "SFP", "MEAN_REV")),
    "MSFT": _us_profile("MSFT (Backtest 17-26): Cấm Short/EMA 1D -> ưu tiên DCA -15%..-30% + DONCHIAN_1D / PULLBACK Long", preferred=("DONCHIAN_1D", "PULLBACK"), blocked=("TREND_EMA_1D", "SFP", "MEAN_REV")),
    "AAPL": _us_profile("AAPL (Backtest 17-26): Cấm Short -> VCP Long (+85%, PF 2.44) + DONCHIAN_1D (+221%)", preferred=("VCP", "DONCHIAN_1D", "PULLBACK"), blocked=("TREND_EMA_1D", "SFP", "MEAN_REV")),
    "NFLX": _us_profile("NFLX (Backtest 17-26): Cấm Short -> VCP Long (+125%, PF 2.28, 25-26 +16% vs B&H -33%) + TREND_EMA_1D", preferred=("VCP", "TREND_EMA_1D", "PULLBACK"), blocked=("SFP", "MEAN_REV")),
    "NOW": _us_profile("NOW (Backtest 17-26): Cấm Short -> VCP Long (+112%, 25-26 +46% vs B&H -64%) + PULLBACK (+124%)", preferred=("VCP", "PULLBACK"), blocked=("TREND_EMA_1D", "SFP", "MEAN_REV")),
    "CRWD": _us_profile("CRWD (Backtest 19-26): Khóa Short (B&H +171%) -> SFP Long (+439%, Calmar 0.86, PF 3.60, WR 74%) + TREND_EMA_1D", preferred=("SFP", "TREND_EMA_1D", "PULLBACK"), blocked=("MEAN_REV",)),
    "HWM": _us_profile("HWM (Backtest 17-26): Cấm Short -> SFP Long (+245%, Calmar 0.89, PF 3.27, WR 70%) + TREND_EMA_1D", preferred=("SFP", "TREND_EMA_1D", "PULLBACK"), blocked=("MEAN_REV",), require_htf_ema50_align=True),
    "KLAC": _us_profile("KLAC (Backtest 17-26): Khóa Short (B&H +124%) -> SFP Long (+249%, PF 2.35, WR 69%) + TREND_EMA_1D", preferred=("SFP", "TREND_EMA_1D", "PULLBACK"), blocked=("MEAN_REV",)),
    "CEG": _us_profile("CEG (Backtest 22-26): Khóa Short (Short -8.4%) -> SFP Long (+137%, Calmar 0.76, WR 79%) + PULLBACK", preferred=("SFP", "PULLBACK"), blocked=("TREND_EMA_1D", "MEAN_REV")),
    "GS": _us_profile("GS (Backtest 17-26): Cấm Short -> SFP Long (+167%, PF 2.37, WR 68%) + TREND_EMA_1D", preferred=("SFP", "TREND_EMA_1D", "PULLBACK"), blocked=("MEAN_REV",)),
    "V": _us_profile("V (Backtest 17-26): Cấm Short -> SFP Long (+99%, PF 2.25, WR 66%) + PULLBACK + DCA", preferred=("SFP", "PULLBACK"), blocked=("TREND_EMA_1D", "MEAN_REV"), require_htf_ema50_align=True),
    "MA": _us_profile("MA (Backtest 17-26): Cấm Short -> SFP Long (+110%, PF 2.02) + PULLBACK (+107%) + MEAN_REV Long", preferred=("SFP", "PULLBACK", "MEAN_REV"), blocked=("TREND_EMA_1D",), require_htf_ema50_align=True),
    "CVX": _us_profile("CVX (Backtest 17-26): Cấm Short -> SFP Long (+112%, PF 2.23) + PULLBACK + DCA", preferred=("SFP", "PULLBACK"), blocked=("TREND_EMA_1D", "MEAN_REV"), require_htf_ema50_align=True),
    "COP": _us_profile("COP (Backtest 17-26): Cấm Short -> SFP Long (+83%, 25-26 +50%) + TREND_EMA_1D Long", preferred=("SFP", "TREND_EMA_1D", "PULLBACK"), blocked=("MEAN_REV",)),
    "ABBV": _us_profile("ABBV (Backtest 17-26): Cấm Short -> SFP Long (+79%, PF 1.99) + TREND_EMA_1D Long", preferred=("SFP", "TREND_EMA_1D", "PULLBACK"), blocked=("MEAN_REV",), require_htf_ema50_align=True),
    "MRK": _us_profile("MRK (Backtest 17-26): Cấm Short -> SFP Long (+63%, WR 68%) + PULLBACK + DCA", preferred=("SFP", "PULLBACK"), blocked=("TREND_EMA_1D", "MEAN_REV"), require_htf_ema50_align=True),
    "AMZN": _us_profile("AMZN (Backtest 17-26): Cấm Short -> SFP Long (+82%) + PULLBACK (+101%) + DCA", preferred=("SFP", "PULLBACK"), blocked=("TREND_EMA_1D", "MEAN_REV")),
    "ANET": _us_profile("ANET (Backtest 17-26): Khóa Short (Short -8.4%) -> PULLBACK Long (+103%, WR 61%) + SFP Long", preferred=("PULLBACK", "SFP"), blocked=("TREND_EMA_1D", "MEAN_REV"), require_htf_ema50_align=True),
    "NEM": _us_profile("NEM (Backtest 17-26): Cấm Short (B&H +175%) -> PULLBACK Long (+150%, PF 2.11, 25-26 +53%) + DONCHIAN_1D", preferred=("PULLBACK", "DONCHIAN_1D"), blocked=("TREND_EMA_1D", "SFP", "MEAN_REV"), require_htf_ema50_align=True),
    "JNJ": _us_profile("JNJ (Backtest 17-26): Cấm Short -> PULLBACK Long (+55%, Calmar 0.44, WR 64%) + DCA", preferred=("PULLBACK", "SFP"), blocked=("TREND_EMA_1D", "MEAN_REV"), require_htf_ema50_align=True),
    "AMD": _us_profile("AMD (Backtest 17-26): Khóa Short (B&H +277%) -> MEAN_REV Long (WR 100%, PF 9.99) + DONCHIAN_1D (+440%)", preferred=("MEAN_REV", "DONCHIAN_1D", "PULLBACK"), blocked=("TREND_EMA_1D", "SFP")),
    "TSLA": _us_profile("TSLA (Backtest 17-26): Khóa Short -> DONCHIAN_1D Long (+1335%, Calmar 0.77) + MEAN_REV Long (WR 80%)", preferred=("DONCHIAN_1D", "MEAN_REV", "PULLBACK"), blocked=("TREND_EMA_1D", "SFP")),
    "LLY": _us_profile("LLY (Backtest 17-26): Cấm Short -> MEAN_REV Long (WR 86%, PF 8.78) + SFP Long + DCA", preferred=("MEAN_REV", "SFP", "PULLBACK"), blocked=("TREND_EMA_1D",), require_htf_ema50_align=True),
    "LMT": _us_profile("LMT (Backtest 17-26): Cấm Short -> MEAN_REV Long (WR 89%, PF 8.39) + TREND_EMA_1D Long", preferred=("MEAN_REV", "TREND_EMA_1D", "PULLBACK"), blocked=("SFP",), require_htf_ema50_align=True),
    "XOM": _us_profile("XOM (Backtest 17-26): Cấm Short -> MEAN_REV Long (PF 4.58) + TREND_EMA_1D Long (+97%)", preferred=("MEAN_REV", "TREND_EMA_1D", "PULLBACK"), blocked=("SFP",)),
    # US Stocks — Data-Proven High-Beta / Drawdown Short-Unlocked (15 tickers, 50% Short size, RSI 1D > 35, no TREND_EMA_1D Short)
    "ANT": _us_high_risk_short_profile(
        "ANT (Anthropic IPO · Dot-com Guard): Short thận trọng 40% (chặn Short giữa Bullish Stack 1D trừ SFP đỉnh giả, RSI 1D>38, cấm đuổi <-6% EMA20)",
        preferred=("PULLBACK", "VCP", "SFP", "MEAN_REV"),
        blocked=("TREND_EMA_1D",),
        rsi_oversold_block_short=38.0,
        asymmetric_short_scale=0.4,
        pct_ema20_overextended_block_short=-6.0,
    ),
    "SNDK": _us_high_risk_short_profile(
        "SNDK (Backtest 25-26 · Sh +212%, DD -69%): Mở khóa Short 50% + chủ lực DONCHIAN_1D (+1666%) & TREND_EMA_1D Long",
        preferred=("DONCHIAN_1D", "TREND_EMA_1D", "PULLBACK"),
        blocked=("SFP", "MEAN_REV"),
        block_short_strategies=("TREND_EMA_1D",),
    ),
    "MRVL": _us_high_risk_short_profile(
        "MRVL (Backtest 17-26 · Sh +43%, DD -52%): Mở khóa Short 50% + chủ lực DONCHIAN_1D (+391%, PF 3.12) & SFP Long",
        preferred=("DONCHIAN_1D", "SFP", "PULLBACK"),
        blocked=("TREND_EMA_1D", "MEAN_REV"),
    ),
    "VRT": _us_high_risk_short_profile(
        "VRT (Backtest 18-26 · Sh +35%, DD -52%): Mở khóa Short 50% + chủ lực DONCHIAN_1D (+688%, PF 2.79) & VCP 4H",
        preferred=("DONCHIAN_1D", "VCP", "PULLBACK"),
        blocked=("TREND_EMA_1D", "SFP", "MEAN_REV"),
    ),
    "CAT": _us_high_risk_short_profile(
        "CAT (Backtest 17-26 · Sh +33%, DD -49%): Mở khóa Short 50% + chủ lực TREND_EMA_1D Long (+329%, 25-26 +140%) & DONCHIAN_1D",
        preferred=("TREND_EMA_1D", "DONCHIAN_1D", "PULLBACK"),
        blocked=("SFP", "MEAN_REV"),
        block_short_strategies=("TREND_EMA_1D",),
    ),
    "AMAT": _us_high_risk_short_profile(
        "AMAT (Backtest 17-26 · Sh +29%, DD -59%): Mở khóa Short 50% + chủ lực SFP (+204%, 25-26 +34%) & TREND_EMA_1D Long",
        preferred=("SFP", "TREND_EMA_1D", "PULLBACK"),
        blocked=("MEAN_REV",),
        block_short_strategies=("TREND_EMA_1D",),
    ),
    "ORCL": _us_high_risk_short_profile(
        "ORCL (Backtest 17-26 · Sh +19%, DD -55%): Mở khóa Short 50% + chủ lực TREND_EMA_1D Long (+246%, 25-26 +54%) & VCP 4H",
        preferred=("TREND_EMA_1D", "VCP", "PULLBACK"),
        blocked=("SFP", "MEAN_REV"),
        block_short_strategies=("TREND_EMA_1D",),
    ),
    "ARM": _us_high_risk_short_profile(
        "ARM (Backtest 23-26 · Sh +16%, DD -62%): Mở khóa Short 50% + chủ lực TREND_EMA_1D Long (+286%, Calmar 1.35) & DONCHIAN_1D",
        preferred=("TREND_EMA_1D", "DONCHIAN_1D", "PULLBACK"),
        blocked=("SFP", "MEAN_REV"),
        block_short_strategies=("TREND_EMA_1D",),
    ),
    "COIN": _us_high_risk_short_profile(
        "COIN (Backtest 21-26 · Sh +15%, DD -67%): Mở khóa Short 50% đồng pha Crypto Bear + DONCHIAN_1D & PULLBACK",
        preferred=("DONCHIAN_1D", "PULLBACK"),
        blocked=("TREND_EMA_1D", "SFP", "MEAN_REV"),
    ),
    "ISRG": _us_high_risk_short_profile(
        "ISRG (Backtest 17-26 · Sh +14%, DD -33%): Mở khóa Short 50% + chủ lực TREND_EMA_1D Long (+285%, Calmar 0.60) & PULLBACK",
        preferred=("TREND_EMA_1D", "PULLBACK"),
        blocked=("SFP", "MEAN_REV"),
        block_short_strategies=("TREND_EMA_1D",),
    ),
    "NVDA": _us_high_risk_short_profile(
        "NVDA (Backtest 17-26 · Sh +13%, DD -49%): Mở khóa Short 50% (Pullback/VCP 4H) + VCP (+101%, PF 2.40) & TREND_EMA_1D Long",
        preferred=("VCP", "TREND_EMA_1D", "PULLBACK"),
        blocked=("SFP", "MEAN_REV"),
        block_short_strategies=("TREND_EMA_1D",),
    ),
    "ETN": _us_high_risk_short_profile(
        "ETN (Backtest 17-26 · Sh +13%, DD -34%): Mở khóa Short 50% + chủ lực SFP (+139%, WR 65%) & VCP 4H",
        preferred=("SFP", "VCP", "PULLBACK"),
        blocked=("TREND_EMA_1D", "MEAN_REV"),
    ),
    "VST": _us_high_risk_short_profile(
        "VST (Backtest 17-26 · Sh +13%, DD -28%): Mở khóa Short 50% + chủ lực SFP (+150%, PF 1.97) & DONCHIAN_1D",
        preferred=("SFP", "DONCHIAN_1D", "PULLBACK"),
        blocked=("TREND_EMA_1D", "MEAN_REV"),
    ),
    "TSM": _us_high_risk_short_profile(
        "TSM (Backtest 17-26 · Sh +11%, DD -31%): Mở khóa Short 50% + chủ lực SFP (+215%, Calmar 0.66) & TREND_EMA_1D Long",
        preferred=("SFP", "TREND_EMA_1D", "PULLBACK"),
        blocked=("MEAN_REV",),
        block_short_strategies=("TREND_EMA_1D",),
    ),
    "APP": _us_high_risk_short_profile(
        "APP (Backtest 21-26 · Sh +10%, DD -39%): Chỉ mở Short 50% khi gãy dưới EMA50 1D & RSI>35; chủ lực TREND_EMA_1D Long (+1623%) & DONCHIAN_1D",
        preferred=("TREND_EMA_1D", "DONCHIAN_1D", "PULLBACK"),
        blocked=("SFP", "MEAN_REV"),
        block_short_strategies=("TREND_EMA_1D",),
        require_below_ema50_for_short=True,
    ),
    # VN Stock (HOSE · 2,586 bars 2017-2026)
    "FPT": {
        "preferred": ("TREND_EMA_1D", "DONCHIAN_1D"),
        "blocked": ("VCP", "SFP", "MEAN_REV"),
        "block_vcp_1d": True,
        "require_htf_ema50_align": False,
        "rsi_oversold_block_short": 33.0,
        "pct_ema20_overextended_block_long": 6.5,
        "note": "FPT (Backtest 17-26): Chủ lực TREND_EMA_1D (+312%, PF 2.13) + DONCHIAN_1D (25-26 +0.6% vs B&H -58%); chặn VCP/SFP",
    },
}


def get_symbol_strategy_profile(symbol: str, category: str = "us_stock") -> dict[str, Any]:
    """Return per-symbol backtest-calibrated strategy profile."""
    sym = str(symbol or "").strip().upper()
    if sym in SYMBOL_STRATEGY_PROFILES:
        prof = dict(SYMBOL_STRATEGY_PROFILES[sym])
        if sym in AI_DOTCOM_CONDITIONAL_SHORT_SYMBOLS:
            prof["conditional_dotcom_short"] = True
            prof["conditional_dotcom_short_scale"] = 0.35
        return prof
    cat = str(category or "").strip().lower()
    if cat == "vn_stock":
        return dict(SYMBOL_STRATEGY_PROFILES["FPT"])
    if cat == "commodity":
        return dict(SYMBOL_STRATEGY_PROFILES["XAU"])
    if cat == "crypto":
        return {
            "preferred": ("TREND_EMA_1D", "DONCHIAN_1D", "PULLBACK"),
            "blocked": ("SFP", "MEAN_REV"),
            "block_vcp_1d": False,
            "asymmetric_short_scale": 0.5,
            "require_htf_ema50_align": False,
            "rsi_oversold_block_short": 32.0,
            "pct_ema20_overextended_block_long": 7.0,
            "note": "Crypto: Ưu tiên TREND_EMA_1D (Asym 100L/50S) / DONCHIAN_1D; chặn SFP/MEAN_REV",
        }
    return dict(DEFAULT_US_STOCK_PROFILE)


def evaluate_symbol_tactic_gate(
    sig: dict[str, Any],
    tf_map: dict[str, Any],
    category: str = "us_stock",
    enforce_soft_blocks: bool = True,
) -> tuple[bool, str]:
    """Enforce per-symbol strategy blocks, VCP 1D gap filter, and 1D RSI/EMA20/EMA50 guards."""
    symbol = str(sig.get("symbol") or "").strip().upper()
    profile = get_symbol_strategy_profile(symbol, category)
    s1d = (tf_map or {}).get("1D")
    live_p = float(sig.get("entry") or 0.0)
    st = str(sig.get("strategy") or "").upper()
    tf = str(sig.get("timeframe") or "4H").upper()
    is_short = str(sig.get("direction") or "").upper().startswith("SHORT")

    if is_short and profile.get("block_short"):
        # Conditional Dot-com Defensive Short: unlocks ONLY under strict confirmed Bearish Stack 1D + non-oversold + near EMA20
        dotcom_allowed = False
        if profile.get("conditional_dotcom_short") and s1d and st in {"PULLBACK", "VCP", "SFP"}:
            e20_1d = _get_tf_field(s1d, "ema20")
            e50_1d = _get_tf_field(s1d, "ema50")
            rsi_1d = _get_tf_field(s1d, "rsi14")
            pe20_1d = _get_tf_field(s1d, "pct_vs_ema20")
            if (
                e20_1d is not None and e50_1d is not None and live_p > 0
                and live_p < float(e50_1d) and float(e20_1d) < float(e50_1d)
                and rsi_1d is not None and float(rsi_1d) > 38.0
                and (pe20_1d is None or float(pe20_1d) >= -6.0)
            ):
                dotcom_allowed = True
        if not dotcom_allowed:
            return False, f"{symbol}: Cấm Short cổ phiếu Mỹ (chỉ mở Short phòng thủ 35% nếu gãy Bearish Stack 1D + RSI>38 + gần EMA20)"

    if is_short and st in set(profile.get("block_short_strategies") or ()):
        return False, f"{symbol}: Chặn Short bằng {st} theo backtest 2017-26 ({profile.get('note', '')})"

    if st == "VCP" and tf == "1D" and profile.get("block_vcp_1d"):
        return False, f"{symbol}: Chặn VCP 1D (gap nhiễu)"

    blocked = set(profile.get("blocked") or ())
    if st in blocked:
        if st in {"SFP", "MEAN_REV"}:
            if enforce_soft_blocks:
                return False, f"{symbol}: Tạm chặn {st} theo profile ({profile.get('note', '')})"
        else:
            return False, f"{symbol}: Chặn {st} theo profile mã ({profile.get('note', '')})"

    if s1d:
        rsi_1d = _get_tf_field(s1d, "rsi14")
        rsi_thresh = float(profile.get("rsi_oversold_block_short", 33.0))
        rsi_gate_strats = (
            {"TREND_EMA_1D", "DONCHIAN_1D", "VCP", "PULLBACK"}
            if profile.get("high_risk_short_unlocked")
            else {"TREND_EMA_1D", "DONCHIAN_1D", "VCP"}
        )
        if is_short and st in rsi_gate_strats and rsi_1d is not None and float(rsi_1d) <= rsi_thresh:
            return False, f"{symbol}: Cấm Short đuổi khi RSI 1D={float(rsi_1d):.1f} đã quá bán -> chờ hồi Pullback EMA20"

        pct_e20 = _get_tf_field(s1d, "pct_vs_ema20")
        ext_thresh = float(profile.get("pct_ema20_overextended_block_long", 7.0))
        if (not is_short) and st in {"TREND_EMA_1D", "DONCHIAN_1D", "VCP"} and pct_e20 is not None and float(pct_e20) >= ext_thresh:
            return False, f"{symbol}: Giá đã giãn xa EMA20 1D ({float(pct_e20):+.1f}%) -> cấm Long đuổi"

        short_ext_thresh = profile.get("pct_ema20_overextended_block_short")
        if (
            is_short
            and short_ext_thresh is not None
            and st in {"PULLBACK", "VCP", "DONCHIAN_1D", "TREND_EMA_1D"}
            and pct_e20 is not None
            and float(pct_e20) <= float(short_ext_thresh)
        ):
            return False, f"{symbol}: Giá đã rơi giãn xa EMA20 1D ({float(pct_e20):+.1f}%) -> cấm Short đuổi đáy tránh Bear Rally"

        ema50_1d = _get_tf_field(s1d, "ema50")
        if is_short and profile.get("require_below_ema50_for_short") and ema50_1d is not None and float(ema50_1d) > 0 and live_p > float(ema50_1d):
            return False, f"{symbol}: Đang trên EMA50 1D ({float(ema50_1d):.2f}) -> cấm Short sớm trước khi gãy cấu trúc"

        ma_align_1d = str(_get_tf_field(s1d, "ma_alignment") or "")
        if is_short and symbol == "ANT" and ma_align_1d == "Bullish Stack" and st not in {"SFP", "MEAN_REV"}:
            return False, f"{symbol}: Cổ phiếu IPO đang Bullish Stack 1D -> chỉ cho Short SFP đỉnh giả hoặc chờ gãy cấu trúc"

        if profile.get("require_htf_ema50_align") and ema50_1d is not None and float(ema50_1d) > 0 and live_p > 0:
            e50 = float(ema50_1d)
            if is_short and live_p > e50:
                return False, f"{symbol}: Cấu trúc 1D trên EMA50 ({e50:.2f}) -> cấm Short ngược xu hướng"
            if (not is_short) and live_p < e50:
                return False, f"{symbol}: Dưới EMA50 1D ({e50:.2f}) -> cấm Long ngược xu hướng"

    return True, ""

PORTFOLIO_ALLOCATION_10K: dict[str, Any] = {
    "total_capital_usd": 10000.0,
    "leverage_range": "2x - 3x",
    "avg_leverage": "2.3x",
    "max_notional_portfolio_usd": 23400.0,
    "max_open_heat_usd": 1200.0,
    "reserve_usd": 1500.0,
    "reserve_pct": 15.0,
    "tiers": [
        {
            "tier": "Tier 1 · Chủ lực Swing (40%)",
            "strategy": "TREND_EMA_1D",
            "label": "6. Trend EMA20/50 1D (Chủ lực)",
            "pct": 40.0,
            "budget_usd": 4000.0,
            "leverage": "2.5x",
            "max_buying_power_usd": 10000.0,
            "risk_per_trade_usd": 150.0,
            "max_positions": 4,
            "timeframe": "1D",
            "backtest_note": "Sức mua $10k (<= $3.5k/Long, Short 50%) · Riêng Crypto Asym 100L/50S + Nến 60/40 (bắt buộc 4H) · Cấm US Stock (2017-26)",
        },
        {
            "tier": "Tier 2 · Động cơ 4H-1D (20%)",
            "strategy": "PULLBACK",
            "label": "2. Trend Pullback hợp lưu",
            "pct": 20.0,
            "budget_usd": 2000.0,
            "leverage": "2.5x-3.0x",
            "max_buying_power_usd": 5500.0,
            "risk_per_trade_usd": 130.0,
            "max_positions": 3,
            "timeframe": "4H / 1D",
            "backtest_note": "Sức mua $5.5k (<= $3k/lệnh) · Q4/26 WR 75% (PF 2.87) · Bear High-Vol +$2,284 (PF 1.35)",
        },
        {
            "tier": "Tier 2 · Động cơ 4H-1D (14%)",
            "strategy": "DONCHIAN_1D",
            "label": "7. Turtle Donchian 20D/10D (1D)",
            "pct": 14.0,
            "budget_usd": 1400.0,
            "leverage": "2.5x",
            "max_buying_power_usd": 3500.0,
            "risk_per_trade_usd": 120.0,
            "max_positions": 2,
            "timeframe": "1D",
            "backtest_note": "Sức mua $3.5k (<= $3k/lệnh) · TP2 5.0R + Trailing 10D · BTC Bear 2018-26 duy nhất dương (PF 1.66)",
        },
        {
            "tier": "Tier 2 · Động cơ 4H-1D (8%)",
            "strategy": "VCP",
            "label": "3. Nén biến động (VCP/Squeeze)",
            "pct": 8.0,
            "budget_usd": 800.0,
            "leverage": "2.5x",
            "max_buying_power_usd": 2000.0,
            "risk_per_trade_usd": 90.0,
            "max_positions": 2,
            "timeframe": "1D / 4H",
            "backtest_note": "Sức mua $2k (<= $2.2k/lệnh) · Hạ tỷ trọng khi ATR cao · Ưu tiên 1D (PF 2.45)",
        },
        {
            "tier": "Tier 3 · Bổ trợ (3%)",
            "strategy": "ORDERFLOW",
            "label": "5. Phái sinh quá tải (Orderflow)",
            "pct": 3.0,
            "budget_usd": 300.0,
            "leverage": "3.0x",
            "max_buying_power_usd": 900.0,
            "risk_per_trade_usd": 50.0,
            "max_positions": 1,
            "timeframe": "1H / 4H",
            "backtest_note": "Sức mua $900 · Bear High-Vol WR 68.4% (PF 2.72) · Chỉ BTC/ETH + Taker xác nhận",
        },
        {
            "tier": "Tier 3 · Tạm tắt (0%)",
            "strategy": "MEAN_REV",
            "label": "4. Mean Reversion + Phân kỳ",
            "pct": 0.0,
            "budget_usd": 0.0,
            "leverage": "0x (Tạm tắt)",
            "max_buying_power_usd": 0.0,
            "risk_per_trade_usd": 0.0,
            "max_positions": 0,
            "timeframe": "4H / 1H",
            "backtest_note": "Tạm ngưng Auto khi ATR 1D >= 4.5% (PF 0.48)",
        },
        {
            "tier": "Tier 3 · Tạm tắt (0%)",
            "strategy": "SFP",
            "label": "1. Quét thanh khoản (SFP)",
            "pct": 0.0,
            "budget_usd": 0.0,
            "leverage": "0x (Tạm tắt)",
            "max_buying_power_usd": 0.0,
            "risk_per_trade_usd": 0.0,
            "max_positions": 0,
            "timeframe": "4H / 1D",
            "backtest_note": "Tạm ngưng Auto (PF 0.63; lỗ cả 2025-26 & Q4)",
        },
        {
            "tier": "Dự phòng & Spot DCA (15%)",
            "strategy": "RESERVE",
            "label": "Tiền mặt dự phòng & BTC Spot DCA",
            "pct": 15.0,
            "budget_usd": 1500.0,
            "leverage": "1.0x (Dự phòng)",
            "max_buying_power_usd": 1500.0,
            "risk_per_trade_usd": 0.0,
            "max_positions": 0,
            "timeframe": "Spot <= $40,500",
            "backtest_note": "Đệm gồng Margin + DCA BTC (<= $40.5k) & Tích sản Cổ phiếu Mỹ vùng chiết khấu 15%-30% từ đỉnh (2017-26)",
        },
    ],
}


def get_strategy_risk_usd(
    strategy: str,
    base_risk_usd: float = 100.0,
    downscaled: bool = False,
) -> float:
    """Return calibrated per-trade risk ($) for a $10,000 portfolio based on backtest PF/DD."""
    st = str(strategy or "").upper()
    ref_risk = STRATEGY_BASE_RISK_10K.get(st, 50.0)
    scale = max(0.25, min(1.5, float(base_risk_usd) / 100.0)) if base_risk_usd > 0 else 0.5
    if downscaled:
        scale = min(scale, 0.5)
    return round(ref_risk * scale, 2)

TIMEFRAME_DESCRIPTIONS: dict[str, str] = {
    "15M": "Khung ngắn (15p)",
    "30M": "Khung ngắn (30p)",
    "1H": "Khung ngắn (1H)",
    "4H": "Khung 4H",
    "1D": "Khung Ngày (1D)",
    "1W": "Khung Tuần (1W)",
    "1M": "Khung Tháng (1M)",
}


def describe_timeframe_note(tf: str) -> str:
    """Return human-readable note describing which chart timeframe a method uses."""
    raw = str(tf or "").strip()
    upper = raw.upper()
    if upper in TIMEFRAME_DESCRIPTIONS:
        return TIMEFRAME_DESCRIPTIONS[upper]
    if "15P" in upper or "30P" in upper or "15M" in upper or "30M" in upper:
        return f"Khung ngắn ({raw})"
    return f"Khung {raw}" if raw else "Khung 4H"


@dataclass
class PortfolioGovernance:
    open_heat_usd: float
    max_heat_usd: float
    base_4h_risk_usd: float
    effective_4h_risk_usd: float
    effective_short_risk_usd: float
    downscaled_to_50: bool
    downscale_reason: str
    consecutive_losses_today: int
    circuit_breaker_active: bool
    circuit_breaker_limit: int = 5
    active_correlated_directions: set[str] = field(default_factory=set)
    latest_reflection: str = ""


DEFAULT_CIRCUIT_BREAKER_SL_LIMIT = 5


def get_circuit_breaker_sl_limit() -> int:
    """Configurable consecutive daily SL limit before pausing auto-entries (default 5)."""
    try:
        return max(1, int(os.getenv("CIRCUIT_BREAKER_SL_LIMIT", str(DEFAULT_CIRCUIT_BREAKER_SL_LIMIT))))
    except ValueError:
        return DEFAULT_CIRCUIT_BREAKER_SL_LIMIT


@dataclass
class AssetFilterReport:
    symbol: str
    absorption_long: bool = False
    rejection_short: bool = False
    short_squeeze_guard: bool = False
    rsi_1d_oversold: bool = False
    at_hard_res_rejection: bool = False
    block_short: bool = False
    block_long_chase: bool = False
    soft_sl_short: bool = False
    soft_sl_long: bool = False
    reasons: list[str] = field(default_factory=list)
    soft_sl_short_reasons: list[str] = field(default_factory=list)
    soft_sl_long_reasons: list[str] = field(default_factory=list)


def get_max_portfolio_heat_usd() -> float:
    """Configurable max total open portfolio risk (default $1,200 / 12% on $10k @ 2x-3x leverage)."""
    try:
        val = float(os.getenv("MAX_PORTFOLIO_RISK_USD", "1200"))
        return max(100.0, val)
    except ValueError:
        return 1200.0


def _get_tf_field(snap_or_dict: Any, key: str, default: Any = None) -> Any:
    if snap_or_dict is None:
        return default
    if isinstance(snap_or_dict, dict):
        return snap_or_dict.get(key, default)
    return getattr(snap_or_dict, key, default)


def _get_tf_candles(snap_or_dict: Any, limit: int = 30) -> list[dict[str, float | bool]]:
    if snap_or_dict is None:
        return []
    if isinstance(snap_or_dict, dict):
        raw = snap_or_dict.get("candles") or []
        return [c for c in raw[-limit:] if c.get("low") is not None and c.get("high") is not None]
    hist = getattr(snap_or_dict, "history_df", None)
    if hist is None or hist.empty:
        return []
    rows = []
    for _, row in hist.tail(limit).iterrows():
        rsi_val = row.get("rsi14") if hasattr(row, "get") else None
        rows.append(
            {
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row["volume"]),
                "rsi14": None if (rsi_val is None or rsi_val != rsi_val) else float(rsi_val),
                "is_closed": bool(row.get("is_closed", True)),
            }
        )
    return rows


def _extract_event_timestamp(order: dict[str, Any], default_date: str) -> str:
    note = str(order.get("note") or "")
    m = re.search(r"lúc\s+(\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2}(?::\d{2})?)?)", note)
    if m:
        ts = m.group(1)
        return ts if len(ts) >= 16 else f"{ts} 00:00"
    ot = str(order.get("order_time") or "")
    return ot if len(ot) >= 16 else (f"{ot[:10]} 00:00" if len(ot) >= 10 else f"{default_date} 00:00")


def _recent_window_stats(all_orders: list[dict[str, Any]], window: int = 10) -> tuple[int, float, float]:
    closed = [
        o for o in all_orders
        if o.get("status") in {"Chốt lời", "Cắt lỗ", "Đóng tay"} and o.get("pnl_usd") is not None
    ]
    sample = closed[:window]  # list_orders is newest-first
    if not sample:
        return 0, 0.0, 0.0
    wins = sum(1 for o in sample if float(o["pnl_usd"]) > 0)
    gp = sum(float(o["pnl_usd"]) for o in sample if float(o["pnl_usd"]) > 0)
    gl = sum(float(o["pnl_usd"]) for o in sample if float(o["pnl_usd"]) < 0)
    wr = (wins / len(sample)) * 100.0
    pf = (gp / abs(gl)) if gl < 0 else (99.99 if gp > 0 else 0.0)
    return len(sample), wr, pf


def assess_portfolio_context(
    perf: TradingPerformanceSummary,
    all_orders: list[dict[str, Any]],
    active_orders: list[ActiveOrderStatus],
    base_4h_risk: float = 100.0,
    base_short_risk: float = 50.0,
    tz_name: str = "Asia/Bangkok",
    cb_reset_at: str = "",
) -> PortfolioGovernance:
    """Evaluate Portfolio Heat, dynamic $100->$50 risk scaling, Circuit Breaker, and correlation locks."""
    today_str = datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d")
    open_heat = sum(
        (o.capital_usd * abs(o.entry - o.sl) / o.entry)
        for o in active_orders
        if o.status == "Đang mở" and o.capital_usd and o.entry > 0
    )

    corr_dirs: set[str] = set()
    for o in active_orders:
        if o.symbol in CORRELATED_CRYPTO_BASKET and o.status in {"Đang mở", "Chờ khớp"}:
            corr_dirs.add("SHORT" if "short" in o.direction.lower() else "LONG")

    # Consecutive losses on today's local date (respecting optional cb_reset_at cut-off)
    consec_losses_today = 0
    for o in all_orders:
        st = o.get("status")
        if st not in {"Cắt lỗ", "Chốt lời", "Đóng tay"} or o.get("pnl_usd") is None:
            continue
        ev_ts = _extract_event_timestamp(o, today_str)
        if ev_ts[:10] != today_str:
            break
        if cb_reset_at and ev_ts < cb_reset_at[:16]:
            break
        if float(o["pnl_usd"]) < 0:
            consec_losses_today += 1
        elif float(o["pnl_usd"]) > 0:
            break

    # Dynamic Drawdown Scaling ($100 -> $50)
    sample_n, rec_wr, rec_pf = _recent_window_stats(all_orders, window=10)
    downscaled = False
    reasons: list[str] = []
    if perf.closed_orders >= 3:
        if perf.net_pnl_usd <= -250.0:
            downscaled = True
            reasons.append(f"PnL ròng {perf.net_pnl_usd:+.0f}$ (Drawdown)")
        if sample_n >= 3 and (rec_wr < 35.0 or rec_pf < 1.0):
            # Recovery check: if latest 5+ trades already recovered above 40% WR & PF > 1.2
            if not (rec_wr >= 40.0 and rec_pf > 1.2):
                downscaled = True
                reasons.append(f"WinRate {rec_wr:.0f}% / PF {rec_pf:.2f}")

    effective_4h = min(base_4h_risk, 50.0) if downscaled else base_4h_risk
    latest_reflection = ""
    for o in all_orders:
        note = str(o.get("note") or "")
        if "Phản tư:" in note or o.get("status") in {"Cắt lỗ", "Chốt lời"}:
            latest_reflection = f"#{o['id']} {o['symbol']}: {note}"[:140]
            break

    cb_limit = get_circuit_breaker_sl_limit()
    return PortfolioGovernance(
        open_heat_usd=round(open_heat, 2),
        max_heat_usd=get_max_portfolio_heat_usd(),
        base_4h_risk_usd=base_4h_risk,
        effective_4h_risk_usd=round(effective_4h, 2),
        effective_short_risk_usd=round(base_short_risk, 2),
        downscaled_to_50=downscaled,
        downscale_reason=" | ".join(reasons) if reasons else "Chuẩn $100/lệnh",
        consecutive_losses_today=consec_losses_today,
        circuit_breaker_active=(consec_losses_today >= cb_limit),
        circuit_breaker_limit=cb_limit,
        active_correlated_directions=corr_dirs,
        latest_reflection=latest_reflection,
    )


def _detect_higher_low_absorption(candles: list[dict[str, float | bool]]) -> bool:
    """Detect >=3 support tests within ~1.8% band and ascending segment lows (Higher Lows)."""
    closed = [c for c in candles if c.get("is_closed", True)]
    if len(closed) < 12:
        closed = candles
    if len(closed) < 9:
        return False
    window = closed[-24:]
    min_low = min(float(c["low"]) for c in window)
    if min_low <= 0:
        return False
    touches = sum(1 for c in window if float(c["low"]) <= min_low * 1.012)
    step = len(window) // 3
    l1 = min(float(c["low"]) for c in window[:step])
    l2 = min(float(c["low"]) for c in window[step : 2 * step])
    l3 = min(float(c["low"]) for c in window[2 * step :])
    return touches >= 3 and (l3 > l1 * 1.001) and (l3 >= l2 * 0.999)


def _detect_lower_high_rejection(candles: list[dict[str, float | bool]]) -> bool:
    """Detect >=3 resistance tests without breakout and descending segment highs (Lower Highs)."""
    closed = [c for c in candles if c.get("is_closed", True)]
    if len(closed) < 12:
        closed = candles
    if len(closed) < 9:
        return False
    window = closed[-24:]
    max_high = max(float(c["high"]) for c in window)
    if max_high <= 0:
        return False
    touches = sum(1 for c in window if float(c["high"]) >= max_high * 0.988)
    step = len(window) // 3
    h1 = max(float(c["high"]) for c in window[:step])
    h2 = max(float(c["high"]) for c in window[step : 2 * step])
    h3 = max(float(c["high"]) for c in window[2 * step :])
    return touches >= 3 and (h3 < h1 * 0.999) and (h3 <= h2 * 1.001)


def evaluate_asset_filters(
    symbol: str,
    tf_map: dict[str, Any] | None,
    deriv: CryptoDerivativesSnapshot | None,
    summary: AssetSummary | None,
    short_summary: ShortTimeframeSummary | None,
) -> AssetFilterReport:
    """Evaluate Higher-Low Absorption, Lower-High Rejection, and Anti-Short-Squeeze guards."""
    report = AssetFilterReport(symbol=symbol)
    tf_map = tf_map or {}
    s15 = tf_map.get("15M")
    s1h = tf_map.get("1H")
    s4h = tf_map.get("4H")
    s1d = tf_map.get("1D")

    price = (summary.current_price if summary else None) or _get_tf_field(s1h, "close") or _get_tf_field(s4h, "close") or 0.0
    candles_1h = _get_tf_candles(s1h, limit=28)
    candles_4h = _get_tf_candles(s4h, limit=18)

    vol_4h = _get_tf_field(s4h, "vol_ratio")
    short_score = short_summary.short_weighted_score if short_summary else 0.0

    # 1. Higher-Low Absorption Filter
    hl_pattern = _detect_higher_low_absorption(candles_1h) or _detect_higher_low_absorption(candles_4h)
    if hl_pattern and (vol_4h is None or vol_4h < 0.7) and short_score >= 4.0:
        report.absorption_long = True
        report.reasons.append("Hấp thụ đáy (Higher Low >=3 lần, VolR 4H <0.7x, Khung ngắn >=+4)")

    # 2. Lower-High Resistance Rejection Filter
    lh_pattern = _detect_lower_high_rejection(candles_1h) or _detect_lower_high_rejection(candles_4h)
    rsi_4h = _get_tf_field(s4h, "rsi14")
    rsi_4h_prev = _get_tf_field(s4h, "rsi14_prev")
    bear_div = (rsi_4h is not None and rsi_4h_prev is not None and rsi_4h < rsi_4h_prev)
    p15 = str(_get_tf_field(s15, "candle_pattern", ""))
    p1h = str(_get_tf_field(s1h, "candle_pattern", ""))
    has_bear_rej_candle = p15 in _REVERSAL_BEAR_PATTERNS or p1h in _REVERSAL_BEAR_PATTERNS
    if lh_pattern and ((vol_4h is not None and vol_4h < 0.7) or bear_div or has_bear_rej_candle):
        report.rejection_short = True
        report.reasons.append("Từ chối kháng cự (Lower High >=3 lần, lực mua suy yếu)")

    # 3. RSI 1D < 25 & Rejection check at hard resistance
    rsi_1d = _get_tf_field(s1d, "last_closed_rsi14") or _get_tf_field(s1d, "rsi14") or (summary.rsi_1d if summary else None)
    if rsi_1d is not None and rsi_1d < 25.0:
        report.rsi_1d_oversold = True
        report.reasons.append(f"RSI 1D quá bán cực độ ({rsi_1d:.1f} < 25)")

    hard_res_levels = [
        _get_tf_field(s4h, "ema50"),
        _get_tf_field(s1h, "ema200"),
        _get_tf_field(s1d, "r1"),
    ]
    near_hard_res = any(
        lvl is not None and price > 0 and abs(price - float(lvl)) / price <= 0.012
        for lvl in hard_res_levels
    )
    if near_hard_res and has_bear_rej_candle:
        report.at_hard_res_rejection = True

    # 4. Anti-Short-Squeeze Guard (HH/HL + 15M VolR >= 1.4x, Funding < 0 / Taker Buy > 1.1)
    st15 = str(_get_tf_field(s15, "structure", ""))
    vr15 = _get_tf_field(s15, "vol_ratio")
    m15_impulse = ("HH/HL" in st15 or "Breakout" in st15) and (vr15 is not None and vr15 >= 1.4)
    perp_squeeze = bool(
        deriv is not None
        and (
            (deriv.funding_rate_pct is not None and deriv.funding_rate_pct < 0)
            or (deriv.basis_pct is not None and deriv.basis_pct < 0)
            or (deriv.taker_buy_sell_ratio is not None and deriv.taker_buy_sell_ratio > 1.1)
        )
    )
    if m15_impulse or (perp_squeeze and short_score >= 1.5):
        report.short_squeeze_guard = True
        report.reasons.append("Cảnh báo Short Squeeze (15M xung lực tăng / Funding-Basis âm / Taker Buy >1.1)")

    # 5. Soft SL triggers & Direction Locks (+ LuxAlgo TRAMA / S/R Breaks filters)
    m4h_macd = str(_get_tf_field(s4h, "macd_state", ""))
    p4h = str(_get_tf_field(s4h, "candle_pattern", ""))
    bull_4h_reversal = (p4h in _REVERSAL_BULL_PATTERNS) or ("Bullish Cross" in m4h_macd)
    bear_4h_reversal = (p4h in _REVERSAL_BEAR_PATTERNS) or ("Bearish Cross" in m4h_macd)

    trama_4h_st = str(_get_tf_field(s4h, "trama_state", ""))
    sr_1h_sig = str(_get_tf_field(s1h, "sr_break_signal", ""))
    sr_4h_sig = str(_get_tf_field(s4h, "sr_break_signal", ""))
    atr_1d_val = _get_tf_field(s1d, "atr_pct")

    lux_bull_break = "Break Resistance (Vol Xác nhận)" in {sr_1h_sig, sr_4h_sig}
    lux_bear_break = "Break Support (Vol Xác nhận)" in {sr_1h_sig, sr_4h_sig}
    lux_bull_trap = "Fakeout Kháng cự (Rút râu)" in {sr_1h_sig, sr_4h_sig}
    lux_bear_trap = "Fakeout Hỗ trợ (Rút chân)" in {sr_1h_sig, sr_4h_sig}
    high_vol_weak_break = (
        atr_1d_val is not None
        and float(atr_1d_val) > 5.0
        and ("Break Resistance (Vol yếu)" in {sr_1h_sig, sr_4h_sig})
    )

    if lux_bull_break:
        report.reasons.append("LuxAlgo: Break Resistance (Vol Xác nhận)")
    if lux_bear_break:
        report.reasons.append("LuxAlgo: Break Support (Vol Xác nhận)")
    if high_vol_weak_break:
        report.reasons.append("Biến động lớn ATR 1D >5% + Break Vol yếu (tránh bẫy hồi ngược)")

    report.block_short = bool(
        report.absorption_long
        or short_score >= 4.0
        or m15_impulse
        or lux_bull_break
        or (report.rsi_1d_oversold and not report.at_hard_res_rejection)
        or (perp_squeeze and short_score >= 1.5)
    )
    report.block_long_chase = bool(report.rejection_short or lux_bull_trap or high_vol_weak_break)

    # Strictly directional Soft SL reasons (never mix bearish/Long-warning reasons into Short Soft SL or vice versa)
    if report.absorption_long:
        report.soft_sl_short_reasons.append("Hấp thụ đáy (Higher Low >=3 lần, VolR 4H <0.7x, Khung ngắn >=+4)")
    if m15_impulse and short_score >= 3.5:
        report.soft_sl_short_reasons.append(f"Xung lực tăng mạnh 15M (HH/HL + VolR >=1.4x, điểm ngắn {short_score:+.1f})")
    if bull_4h_reversal and short_score >= 4.0 and not report.rejection_short:
        report.soft_sl_short_reasons.append(f"Đảo chiều tăng 4H + Khung ngắn tăng mạnh ({short_score:+.1f})")
    if perp_squeeze and short_score >= 4.5:
        report.soft_sl_short_reasons.append(f"Short Squeeze phái sinh mạnh (Funding/Basis âm, điểm ngắn {short_score:+.1f})")
    if lux_bull_break and ("Trên TRAMA" in trama_4h_st or short_score >= 2.5):
        report.soft_sl_short_reasons.append("LuxAlgo: Phá Kháng cự (Vol Xác nhận) + Vượt TRAMA")
    elif lux_bear_trap and short_score >= 3.5:
        report.soft_sl_short_reasons.append("LuxAlgo: Rút chân bẫy giảm tại Hỗ trợ (Bull Wick)")
    report.soft_sl_short = bool(report.soft_sl_short_reasons)

    if report.rejection_short and short_score <= -3.5 and not report.absorption_long:
        report.soft_sl_long_reasons.append(f"Từ chối kháng cự (Lower High >=3 lần + Khung ngắn {short_score:+.1f})")
    if bear_4h_reversal and short_score <= -4.0 and not report.absorption_long:
        report.soft_sl_long_reasons.append(f"Đảo chiều giảm 4H + Khung ngắn giảm mạnh ({short_score:+.1f})")
    if lux_bear_break and ("Dưới TRAMA" in trama_4h_st or short_score <= -2.5):
        report.soft_sl_long_reasons.append("LuxAlgo: Thủng Hỗ trợ (Vol Xác nhận) + Dưới TRAMA")
    elif lux_bull_trap and short_score <= -3.5:
        report.soft_sl_long_reasons.append("LuxAlgo: Rút râu bẫy tăng tại Kháng cự (Bear Wick)")
    report.soft_sl_long = bool(report.soft_sl_long_reasons)
    return report


def compute_4h_bot_levels(
    entry_price: float,
    is_long: bool,
    atr_4h_pct: float | None,
    risk_usd: float,
    dec: int = 2,
) -> tuple[float, float, float, float, float]:
    """Compute 4H SL (>= 1.5x ATR 4H + 0.85% Liquidity Buffer), capital, TP1, TP2."""
    raw_atr = atr_4h_pct if (atr_4h_pct and atr_4h_pct > 0) else 2.0
    sl_pct = round(max(1.8, min(14.0, 1.5 * raw_atr + 0.85)), 2)
    sl_ratio = sl_pct / 100.0
    sl = round(entry_price * (1.0 - sl_ratio) if is_long else entry_price * (1.0 + sl_ratio), dec)
    tp1 = round(entry_price * (1.0 + 1.5 * sl_ratio) if is_long else entry_price * (1.0 - 1.5 * sl_ratio), dec)
    tp2 = round(entry_price * (1.0 + 2.5 * sl_ratio) if is_long else entry_price * (1.0 - 2.5 * sl_ratio), dec)
    capital = round(risk_usd / sl_ratio, 2)
    return sl_pct, sl, tp1, tp2, capital


def compute_short_tf_levels(
    entry_price: float,
    is_long: bool,
    atr_1h_pct: float | None,
    swing_15m: float | None,
    short_risk_usd: float,
    dec: int = 2,
) -> tuple[float, float, float, float, float]:
    """Mandatory 15M-30M-1H SL >= Max(1.5x ATR 1H, Swing 15M + 0.35% spread buffer)."""
    raw_atr_1h = atr_1h_pct if (atr_1h_pct and atr_1h_pct > 0) else 1.2
    sl_pct = max(1.5, 1.5 * raw_atr_1h)
    if swing_15m and entry_price > 0:
        if is_long and swing_15m < entry_price:
            swing_dist = ((entry_price - swing_15m) / entry_price) * 100.0 + 0.35
            sl_pct = max(sl_pct, swing_dist)
        elif (not is_long) and swing_15m > entry_price:
            swing_dist = ((swing_15m - entry_price) / entry_price) * 100.0 + 0.35
            sl_pct = max(sl_pct, swing_dist)
    sl_pct = round(min(8.0, sl_pct), 2)
    sl_ratio = sl_pct / 100.0
    sl = round(entry_price * (1.0 - sl_ratio) if is_long else entry_price * (1.0 + sl_ratio), dec)
    tp1 = round(entry_price * (1.0 + 1.5 * sl_ratio) if is_long else entry_price * (1.0 - 1.5 * sl_ratio), dec)
    tp2 = round(entry_price * (1.0 + 2.5 * sl_ratio) if is_long else entry_price * (1.0 - 2.5 * sl_ratio), dec)
    capital = round(short_risk_usd / sl_ratio, 2)
    return sl_pct, sl, tp1, tp2, capital


def pick_4h_entry_plan(
    summary: AssetSummary,
    tf_map: dict[str, Any] | None,
    live_price: float,
    is_long: bool,
    flt: AssetFilterReport,
) -> tuple[str, float, float | None, str]:
    """Decide between 30% Scout / 70% Limit EMA7 4H vs 100% Limit EMA7 4H (anti-chase)."""
    tf_map = tf_map or {}
    s4h = tf_map.get("4H")
    s1d = tf_map.get("1D")
    ema7_4h = _get_tf_field(s4h, "ema7") or summary.ema20_4h or live_price
    rsi_4h = summary.rsi_4h or _get_tf_field(s4h, "rsi14") or 50.0
    dec = 0 if summary.currency == "VND" else 2

    limit_target = float(ema7_4h)
    # If RSI 1D < 25 Short -> anchor Limit at stronger resistance (EMA50 4H / R1 1D)
    if (not is_long) and flt.rsi_1d_oversold:
        cand = [v for v in (_get_tf_field(s4h, "ema50"), _get_tf_field(s1d, "r1")) if v and float(v) >= live_price]
        if cand:
            limit_target = min(float(v) for v in cand)

    # Ensure Limit target sits on the favorable pullback side of live_price
    if is_long and limit_target >= live_price * 0.997:
        limit_target = round(live_price * 0.992, dec)
    elif (not is_long) and limit_target <= live_price * 1.003:
        limit_target = round(live_price * 1.008, dec)
    else:
        limit_target = round(limit_target, dec)

    stretch_pct = abs(live_price - float(ema7_4h)) / live_price * 100.0 if live_price > 0 else 0.0
    force_full_limit = (
        (is_long and (rsi_4h > 75.0 or stretch_pct >= 1.8))
        or ((not is_long) and (rsi_4h < 25.0 or flt.rsi_1d_oversold or stretch_pct >= 1.8))
    )
    if force_full_limit:
        return "LIMIT_100", limit_target, None, f"100% Limit hồi tại EMA7 4H/Cản ({limit_target:.{dec}f})"
    return (
        "SPLIT_30_70",
        round(live_price, dec),
        limit_target,
        f"30% Scout ({live_price:.{dec}f}) + 70% Limit EMA7 4H ({limit_target:.{dec}f})",
    )


def evaluate_btc_spot_dca(
    btc_price: float | None,
    btc_tf_map: dict[str, Any] | None,
) -> dict[str, Any]:
    """Check Spot DCA accumulation zones ($35k-$40.5k / $30.5k) and weekly reversal trigger."""
    if not btc_price or btc_price <= 0:
        return {"active": False, "zone_label": "Chưa có giá BTC", "btc_price": None, "weekly_reversal": False}
    tf_map = btc_tf_map or {}
    s1h = tf_map.get("1H")
    s4h = tf_map.get("4H")
    s1d = tf_map.get("1D")
    s1w = tf_map.get("1W")

    p1h = str(_get_tf_field(s1h, "candle_pattern", ""))
    p4h = str(_get_tf_field(s4h, "candle_pattern", ""))
    rsi_1d = _get_tf_field(s1d, "rsi14")
    weekly_close = _get_tf_field(s1w, "last_closed_close")
    weekly_rev = bool(weekly_close is not None and float(weekly_close) >= 49500.0)

    hit_zones = [(lvl, lbl, pct) for lvl, lbl, pct in BTC_DCA_ZONES if btc_price <= lvl]
    reversal_ok = (p1h in _REVERSAL_BULL_PATTERNS) or (p4h in _REVERSAL_BULL_PATTERNS) or (rsi_1d is not None and rsi_1d <= 15.0)
    if hit_zones:
        deepest = hit_zones[0]
        return {
            "active": True,
            "confirmed_reversal": reversal_ok,
            "btc_price": round(btc_price, 2),
            "zone_price": deepest[0],
            "zone_label": deepest[1],
            "alloc_pct": deepest[2],
            "weekly_reversal": weekly_rev,
            "message": (
                f"MUA SPOT DCA BTC ({deepest[2]}% vốn) tại vùng {deepest[1]}"
                + (" — Có nến rút chân/quá bán xác nhận!" if reversal_ok else " — Chờ nến đảo chiều 1H/4H để giải ngân.")
            ),
        }
    return {
        "active": False,
        "confirmed_reversal": False,
        "btc_price": round(btc_price, 2),
        "zone_price": None,
        "zone_label": "Ngoài vùng DCA ($35k-$40.5k)",
        "alloc_pct": 0,
        "weekly_reversal": weekly_rev,
        "message": (
            "Đóng nến Tuần trên $49,500: Xác nhận giữ 100% Spot!"
            if weekly_rev
            else f"BTC ${btc_price:,.0f} — Chờ vùng Spot DCA từ $40,500 trở xuống"
        ),
    }


def evaluate_us_stock_dca_zones(
    summaries: list[AssetSummary],
    tf_maps: dict[str, dict[str, Any]],
    live_prices: dict[str, float],
) -> dict[str, Any]:
    """Scan US equities for 15%-30%+ deep-discount DCA accumulation zones off 52W/cycle highs."""
    active_zones: list[dict[str, Any]] = []
    watchlist: list[dict[str, Any]] = []
    scanned = 0
    for s in summaries:
        if s.category != "us_stock" or s.currency != "USD":
            continue
        price = float(live_prices.get(s.symbol) or s.current_price or 0.0)
        if price <= 0:
            continue
        scanned += 1
        tf_map = tf_maps.get(s.symbol) or {}
        highs: list[float] = [price]
        for tf, lim in (("1W", 52), ("1D", 48)):
            snap = tf_map.get(tf)
            for c in _get_tf_candles(snap, limit=lim):
                if c.get("high") is not None:
                    highs.append(float(c["high"]))
            sh20 = _get_tf_field(snap, "swing_high_20")
            if sh20:
                highs.append(float(sh20))
        cycle_peak = max(highs)
        if cycle_peak <= 0 or cycle_peak <= price:
            continue
        discount_pct = round((cycle_peak - price) / cycle_peak * 100.0, 2)
        if discount_pct < 10.0:
            continue

        s1d = tf_map.get("1D")
        s4h = tf_map.get("4H")
        p1d = str(_get_tf_field(s1d, "candle_pattern", "") or "")
        p4h = str(_get_tf_field(s4h, "candle_pattern", "") or "")
        rsi_1d = _get_tf_field(s1d, "rsi14")
        confirmed_rev = (p1d in _REVERSAL_BULL_PATTERNS) or (p4h in _REVERSAL_BULL_PATTERNS) or (rsi_1d is not None and float(rsi_1d) <= 38.0)

        entry_row = {
            "symbol": s.symbol,
            "price": round(price, 2),
            "peak_52w": round(cycle_peak, 2),
            "discount_pct": discount_pct,
            "rsi_1d": round(float(rsi_1d), 1) if rsi_1d is not None else None,
            "confirmed_reversal": confirmed_rev,
        }
        if discount_pct >= 25.0:
            active_zones.append({**entry_row, "tier": "Bậc 3 (>=25%)", "alloc_pct": 35})
        elif discount_pct >= 20.0:
            active_zones.append({**entry_row, "tier": "Bậc 2 (20-25%)", "alloc_pct": 35})
        elif discount_pct >= 15.0:
            active_zones.append({**entry_row, "tier": "Bậc 1 (15-20%)", "alloc_pct": 30})
        else:
            watchlist.append({**entry_row, "tier": "Sắp chạm -15%", "alloc_pct": 0})

    active_zones.sort(key=lambda r: r["discount_pct"], reverse=True)
    watchlist.sort(key=lambda r: r["discount_pct"], reverse=True)
    summary_note = (
        f"{len(active_zones)} mã Mỹ trong vùng DCA (-15% đến -30%+ từ đỉnh)"
        if active_zones
        else (
            f"Chưa có mã Mỹ chiết khấu >=15% ({len(watchlist)} mã đang giảm 10%-15%)"
            if watchlist
            else "Các mã Mỹ chưa vào vùng chiết khấu DCA 15%-30%"
        )
    )
    return {
        "active_zones": active_zones[:10],
        "watchlist": watchlist[:6],
        "scanned_count": scanned,
        "summary_note": summary_note,
    }


def evaluate_pending_trailing(
    all_orders: list[dict[str, Any]],
    live_prices: dict[str, float],
    tf_maps: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Compute Dynamic Pending Trailing updates when EMA7 4H or S1/R1 1H shifts >= 1.5%."""
    proposals: list[dict[str, Any]] = []
    for o in all_orders:
        if o.get("status") != "Chờ khớp":
            continue
        sym = str(o["symbol"]).upper()
        live = float(live_prices.get(sym) or 0.0)
        if live <= 0:
            continue
        tf = str(o.get("timeframe") or "4H").upper()
        is_short = "short" in str(o.get("direction") or "").lower()
        old_entry = float(o["entry"])
        old_sl = float(o["sl"])
        old_cap = float(o["capital_usd"]) if o.get("capital_usd") else None
        if old_entry <= 0 or old_sl <= 0:
            continue

        tf_map = tf_maps.get(sym) or {}
        anchor: float | None = None
        anchor_name = ""
        if tf in {"15M", "30M", "1H"}:
            s1h = tf_map.get("1H")
            s15 = tf_map.get("15M")
            anchor = _get_tf_field(s1h, "r1" if is_short else "s1") or _get_tf_field(s15, "ema20")
            anchor_name = "R1 1H/EMA20 15M" if is_short else "S1 1H/EMA20 15M"
        else:
            s4h = tf_map.get("4H")
            anchor = _get_tf_field(s4h, "ema7")
            anchor_name = "EMA7 4H"

        if anchor is None or float(anchor) <= 0:
            continue
        new_entry = float(anchor)
        shift_pct = abs(new_entry - old_entry) / old_entry * 100.0
        if shift_pct < 1.5:
            continue

        # Must remain on valid Limit side of live price so it doesn't force an accidental market fill
        if is_short and new_entry <= live * 1.003:
            continue
        if (not is_short) and new_entry >= live * 0.997:
            continue

        # Only trail closer toward live price (don't drift further away)
        if abs(new_entry - live) >= abs(old_entry - live):
            continue

        sl_pct = abs(old_entry - old_sl) / old_entry
        dec = 0 if sym == "FPT" else 2
        new_entry = round(new_entry, dec)
        new_sl = round(new_entry * (1.0 + sl_pct) if is_short else new_entry * (1.0 - sl_pct), dec)
        new_tp1 = round(new_entry * (1.0 - 1.5 * sl_pct) if is_short else new_entry * (1.0 + 1.5 * sl_pct), dec)
        new_tp2 = round(new_entry * (1.0 - 2.5 * sl_pct) if is_short else new_entry * (1.0 + 2.5 * sl_pct), dec)
        proposals.append(
            {
                "order_id": int(o["id"]),
                "symbol": sym,
                "new_entry": new_entry,
                "new_sl": new_sl,
                "new_tp1": new_tp1,
                "new_tp2": new_tp2,
                "new_capital_usd": old_cap,
                "detail": (
                    f"Dời Limit theo {anchor_name} ({shift_pct:.1f}%): "
                    f"Entry {old_entry:.{dec}f} -> {new_entry:.{dec}f} | SL {new_sl:.{dec}f}"
                ),
            }
        )
    return proposals


def evaluate_open_trend_trailing(
    all_orders: list[dict[str, Any]],
    live_prices: dict[str, float],
    tf_maps: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Propose forward SL trailing for open TREND_EMA_1D / DONCHIAN_1D trades after TP1."""
    proposals: list[dict[str, Any]] = []
    for o in all_orders:
        if o.get("status") != "Đang mở" or not bool(o.get("tp1_hit")):
            continue
        strat = str(o.get("strategy") or "").strip().upper()
        if strat not in {"TREND_EMA_1D", "DONCHIAN_1D"}:
            dir_blob = str(o.get("direction") or "").upper()
            matched = ""
            for k in ("TREND_EMA_1D", "DONCHIAN_1D"):
                if f"[{k}]" in dir_blob or k in dir_blob:
                    matched = k
                    break
            strat = matched
        if strat not in {"TREND_EMA_1D", "DONCHIAN_1D"}:
            continue

        sym = str(o.get("symbol") or "").upper()
        live = float(live_prices.get(sym) or 0.0)
        entry = float(o.get("entry") or 0.0)
        old_sl = float(o.get("sl") or 0.0)
        if live <= 0 or entry <= 0 or old_sl <= 0:
            continue

        is_short = "short" in str(o.get("direction") or "").lower()
        dec = 0 if sym == "FPT" else 2
        s1d = (tf_maps.get(sym) or {}).get("1D")
        if not s1d:
            continue

        candidate: float
        anchor_name: str
        if strat == "TREND_EMA_1D":
            ema20 = _get_tf_field(s1d, "ema20")
            if ema20 is None or float(ema20) <= 0:
                continue
            candidate = round(float(ema20) * (1.004 if is_short else 0.996), dec)
            anchor_name = "EMA20 1D"
        else:
            candles = [c for c in _get_tf_candles(s1d, limit=15) if c.get("is_closed", True)]
            if len(candles) < 5:
                continue
            exit_chan = candles[-11:-1] if len(candles) >= 11 else candles[:-1]
            if is_short:
                candidate = round(max(float(c["high"]) for c in exit_chan) * 1.002, dec)
            else:
                candidate = round(min(float(c["low"]) for c in exit_chan) * 0.998, dec)
            anchor_name = "Donchian 10D"

        if is_short:
            if not (candidate < entry and candidate < old_sl * 0.998 and candidate > live * 1.007):
                continue
        else:
            if not (candidate > entry and candidate > old_sl * 1.002 and candidate < live * 0.993):
                continue

        proposals.append(
            {
                "order_id": int(o["id"]),
                "symbol": sym,
                "strategy": strat,
                "old_sl": old_sl,
                "new_sl": candidate,
                "live": live,
                "detail": f"Trailing SL {strat} theo {anchor_name}: SL {old_sl:.{dec}f} -> {candidate:.{dec}f}",
            }
        )
    return proposals


def detect_1d_marubozu_booster(s1d: Any, is_long: bool) -> dict[str, Any] | None:
    """Detect condition (a): closed 1D directional Marubozu candle with Vol > 1.3x."""
    if not s1d:
        return None
    candles = [c for c in _get_tf_candles(s1d, limit=24) if c.get("is_closed", True)]
    vol_r = _get_tf_field(s1d, "vol_ratio")
    pattern = str(_get_tf_field(s1d, "candle_pattern", "") or "")

    if candles:
        last = candles[-1]
        o_p, h_p, l_p, c_p = float(last["open"]), float(last["high"]), float(last["low"]), float(last["close"])
        rng = h_p - l_p
        if rng <= 0:
            return None
        body = abs(c_p - o_p)
        body_ratio = body / rng
        upper_wick = h_p - max(o_p, c_p)
        lower_wick = min(o_p, c_p) - l_p
        dir_ok = (c_p > o_p) if is_long else (c_p < o_p)
        opp_wick = lower_wick if is_long else upper_wick
        is_marubozu = dir_ok and body_ratio >= 0.78 and (opp_wick <= rng * 0.14) and (upper_wick <= rng * 0.18 and lower_wick <= rng * 0.18)

        last_vol = float(last.get("volume") or 0.0)
        prior_vols = [float(c.get("volume") or 0.0) for c in candles[-21:-1] if float(c.get("volume") or 0.0) > 0]
        candle_vol_ratio: float | None = None
        if last_vol > 0 and prior_vols:
            avg_v = sum(prior_vols) / len(prior_vols)
            if avg_v > 0:
                candle_vol_ratio = last_vol / avg_v
        eff_vol = candle_vol_ratio if candle_vol_ratio is not None else (float(vol_r) if vol_r is not None else None)
        if is_marubozu and eff_vol is not None and eff_vol > 1.30:
            return {
                "code": "MARUBOZU_1D_VOL13",
                "label": f"1D Marubozu Vol {eff_vol:.2f}x (>1.3x)",
                "vol_ratio": round(eff_vol, 2),
                "body_ratio": round(body_ratio, 2),
                "close": c_p,
            }
        return None

    # Fallback when candle array wasn't attached (snapshot summary fields only)
    expected = ("Marubozu Bull", "Strong Bull") if is_long else ("Marubozu Bear", "Strong Bear")
    if any(p in pattern for p in expected) and vol_r is not None and float(vol_r) > 1.30:
        return {
            "code": "MARUBOZU_1D_VOL13",
            "label": f"1D Marubozu Vol {float(vol_r):.2f}x (>1.3x)",
            "vol_ratio": round(float(vol_r), 2),
            "body_ratio": 0.80,
            "close": float(_get_tf_field(s1d, "last_closed_close") or _get_tf_field(s1d, "close") or 0.0),
        }
    return None


def detect_4h_booster_cluster(s4h: Any, is_long: bool) -> dict[str, Any] | None:
    """Detect condition (b): 4H Bullish SFP (for Long) or 4H Shooting Star (for Short)."""
    if not s4h:
        return None
    candles = [c for c in _get_tf_candles(s4h, limit=22) if c.get("is_closed", True)]
    pattern = str(_get_tf_field(s4h, "candle_pattern", "") or "")

    if is_long:
        if len(candles) >= 8:
            last = candles[-1]
            prior = candles[-16:-1]
            prior_low = min(float(c["low"]) for c in prior)
            o_p, h_p, l_p, c_p = float(last["open"]), float(last["high"]), float(last["low"]), float(last["close"])
            body = max(abs(c_p - o_p), c_p * 0.0005)
            lower_wick = min(o_p, c_p) - l_p
            if prior_low > 0 and (prior_low * 0.975 <= l_p < prior_low * 0.999) and c_p > prior_low:
                if lower_wick >= body or c_p > o_p:
                    return {
                        "code": "BULLISH_SFP_4H",
                        "label": f"4H Bullish SFP (quét đáy {prior_low:.2f} -> đóng {c_p:.2f})",
                        "close": c_p,
                    }
        return None

    # Short -> 4H Shooting Star (upper rejection wick >= max(1.8x body, 50% range))
    if candles:
        last = candles[-1]
        o_p, h_p, l_p, c_p = float(last["open"]), float(last["high"]), float(last["low"]), float(last["close"])
        rng = h_p - l_p
        if rng > 0:
            body = abs(c_p - o_p)
            upper_wick = h_p - max(o_p, c_p)
            lower_wick = min(o_p, c_p) - l_p
            if upper_wick >= max(body * 1.8, rng * 0.50) and lower_wick <= rng * 0.28:
                return {
                    "code": "SHOOTING_STAR_4H",
                    "label": f"4H Shooting Star (rút đầu {h_p:.2f} -> đóng {c_p:.2f})",
                    "close": c_p,
                }
        return None

    if "Shooting Star" in pattern or "Bearish Pinbar" in pattern:
        return {
            "code": "SHOOTING_STAR_4H",
            "label": f"4H {pattern}",
            "close": float(_get_tf_field(s4h, "last_closed_close") or _get_tf_field(s4h, "close") or 0.0),
        }
    return None


def evaluate_trend_ema_scale_in(
    all_orders: list[dict[str, Any]],
    tf_maps: dict[str, dict[str, Any]],
    live_prices: dict[str, float],
    open_heat_usd: float = 0.0,
    max_heat_usd: float = 1000.0,
) -> list[dict[str, Any]]:
    """Propose the 40% Booster add-on when an open 60% Core TREND_EMA_1D order gets (a) 1D Marubozu Vol>1.3x or (b) 4H Shooting Star / Bullish SFP."""
    proposals: list[dict[str, Any]] = []
    # Find symbols/directions that already hold [BOOSTER_40]
    already_boosted: set[tuple[str, bool]] = set()
    for o in all_orders:
        if o.get("status") not in {"Đang mở", "Chờ khớp"}:
            continue
        blob = f"{o.get('direction') or ''} {o.get('note') or ''}".upper()
        if "BOOSTER_40" in blob or "40% BOOSTER" in blob or "[BOOSTER]" in blob:
            sym = str(o.get("symbol") or "").upper()
            is_short = "short" in str(o.get("direction") or "").lower()
            already_boosted.add((sym, not is_short))

    projected_heat = float(open_heat_usd)
    seen_core: set[tuple[str, bool]] = set()
    for o in all_orders:
        if o.get("status") != "Đang mở":
            continue
        strat = str(o.get("strategy") or "").strip().upper()
        if strat != "TREND_EMA_1D":
            continue
        blob = f"{o.get('direction') or ''} {o.get('note') or ''}".upper()
        if "CORE_60" not in blob and "60% CORE" not in blob:
            continue
        sym = str(o.get("symbol") or "").upper()
        is_long = "short" not in str(o.get("direction") or "").lower()
        key = (sym, is_long)
        if key in already_boosted or key in seen_core:
            continue
        seen_core.add(key)

        tf_map = tf_maps.get(sym) or {}
        booster = detect_1d_marubozu_booster(tf_map.get("1D"), is_long) or detect_4h_booster_cluster(tf_map.get("4H"), is_long)
        if not booster:
            continue

        live = float(live_prices.get(sym) or 0.0)
        entry_core = float(o.get("entry") or 0.0)
        sl = float(o.get("sl") or 0.0)
        core_cap = float(o.get("capital_usd") or 0.0)
        if live <= 0 or entry_core <= 0 or sl <= 0 or core_cap <= 0:
            continue
        if abs(live - entry_core) / entry_core > 0.04:
            continue

        # Core is 60% of total position, Booster adds the remaining 40% (2/3 of Core notional)
        dec = 0 if sym == "FPT" else 2
        sl_ratio = abs(live - sl) / live
        if sl_ratio <= 0.003:
            continue
        booster_cap = round(core_cap * (40.0 / 60.0), 2)
        max_total_cap = STRATEGY_MAX_NOTIONAL_10K.get("TREND_EMA_1D", 3500.0)
        if core_cap + booster_cap > max_total_cap:
            booster_cap = round(max(0.0, max_total_cap - core_cap), 2)
        if booster_cap < 100.0:
            continue
        booster_risk = round(booster_cap * sl_ratio, 2)
        if projected_heat + booster_risk > float(max_heat_usd):
            continue

        sl_pct_new = round(sl_ratio * 100.0, 2)
        tp1 = round(live * (1.0 + 1.5 * sl_ratio) if is_long else live * (1.0 - 1.5 * sl_ratio), dec)
        tp2 = round(live * (1.0 + 5.5 * sl_ratio) if is_long else live * (1.0 - 5.5 * sl_ratio), dec)
        proposals.append(
            {
                "core_order_id": int(o["id"]),
                "symbol": sym,
                "is_long": is_long,
                "direction": "Long" if is_long else "Short",
                "timeframe": "1D",
                "entry": round(live, dec),
                "sl": round(sl, dec),
                "sl_pct": sl_pct_new,
                "tp1": tp1,
                "tp2": tp2,
                "capital_usd": booster_cap,
                "risk_usd": booster_risk,
                "booster_code": booster["code"],
                "booster_label": booster["label"],
            }
        )
        projected_heat += booster_risk
        already_boosted.add(key)

    return proposals


def evaluate_open_soft_sl(
    active_orders: list[ActiveOrderStatus],
    filter_map: dict[str, AssetFilterReport],
    skip_order_ids: set[int] | None = None,
    min_adverse_r: float | None = None,
) -> list[dict[str, Any]]:
    """Return Soft SL early-protection advisories for open trades facing counter-impulse.

    When `min_adverse_r` is set (e.g. -0.35 for Auto Soft SL execution), only trigger
    once the trade has moved meaningfully against entry, avoiding premature entry-noise exits.
    """
    warnings: list[dict[str, Any]] = []
    skipped = skip_order_ids or set()
    for o in active_orders:
        if o.status != "Đang mở" or int(o.row_num) in skipped:
            continue
        if min_adverse_r is not None:
            if o.unrealized_r is None or float(o.unrealized_r) > float(min_adverse_r):
                continue
        flt = filter_map.get(o.symbol)
        if not flt:
            continue
        is_short = "short" in o.direction.lower()
        if is_short and flt.soft_sl_short:
            warnings.append(
                {
                    "order_id": o.row_num,
                    "symbol": o.symbol,
                    "direction": "SHORT",
                    "level": "SOFT_SL_SHORT",
                    "reason": " | ".join(flt.soft_sl_short_reasons) or "Xung lực hồi ngược/Hấp thụ đáy đe dọa lệnh Short",
                    "action": "Đề xuất kích hoạt Soft SL sớm hoặc dời SL hòa vốn/hủy Short đuổi.",
                }
            )
        elif (not is_short) and flt.soft_sl_long:
            warnings.append(
                {
                    "order_id": o.row_num,
                    "symbol": o.symbol,
                    "direction": "LONG",
                    "level": "SOFT_SL_LONG",
                    "reason": " | ".join(flt.soft_sl_long_reasons) or "Từ chối kháng cự Lower High đe dọa lệnh Long",
                    "action": "Đề xuất kích hoạt Soft SL sớm hoặc chốt từng phần để bảo vệ vốn.",
                }
            )
    return warnings


def compute_five_strategy_levels(
    entry_price: float,
    is_long: bool,
    atr_pct: float | None,
    risk_usd: float,
    dec: int = 2,
    extra_sl_price: float | None = None,
    min_sl_pct: float = 2.0,
    tp1_r_mult: float = 1.0,
    tp2_r_mult: float = 2.5,
) -> tuple[float, float, float, float, float]:
    """Enforce SL >= max(min_sl_pct, 1.8x ATR) (anti-noise) and configurable TP1/TP2 multiples."""
    raw_atr = atr_pct if (atr_pct and atr_pct > 0) else 1.5
    sl_pct = max(float(min_sl_pct), 1.8 * raw_atr)
    if extra_sl_price and entry_price > 0:
        if is_long and extra_sl_price < entry_price:
            sl_pct = max(sl_pct, ((entry_price - extra_sl_price) / entry_price) * 100.0 + 0.25)
        elif (not is_long) and extra_sl_price > entry_price:
            sl_pct = max(sl_pct, ((extra_sl_price - entry_price) / entry_price) * 100.0 + 0.25)
    sl_pct = round(min(14.0, sl_pct), 2)
    sl_ratio = sl_pct / 100.0
    sl = round(entry_price * (1.0 - sl_ratio) if is_long else entry_price * (1.0 + sl_ratio), dec)
    tp1 = round(entry_price * (1.0 + float(tp1_r_mult) * sl_ratio) if is_long else entry_price * (1.0 - float(tp1_r_mult) * sl_ratio), dec)
    tp2 = round(entry_price * (1.0 + float(tp2_r_mult) * sl_ratio) if is_long else entry_price * (1.0 - float(tp2_r_mult) * sl_ratio), dec)
    capital = round(risk_usd / sl_ratio, 2)
    return sl_pct, sl, tp1, tp2, capital


def _detect_sfp_signal(
    symbol: str,
    tf_map: dict[str, Any],
    live_price: float,
    risk_usd: float,
    dec: int,
) -> dict[str, Any] | None:
    """1. Optimized SFP (4H/1D/1W only, strict rejection wick >= 1.4x body + 1D TRAMA trend lock)."""
    s1d = tf_map.get("1D")
    atr_1d = _get_tf_field(s1d, "atr_pct")
    if atr_1d is not None and float(atr_1d) >= 4.5:
        return None
    trama_1d_st = str(_get_tf_field(s1d, "trama_state", "") or "")
    for tf in ("4H", "1D", "1W"):
        snap = tf_map.get(tf)
        if not snap:
            continue
        candles = [c for c in _get_tf_candles(snap, limit=22) if c.get("is_closed", True)]
        if len(candles) < 8:
            continue
        last = candles[-1]
        prior = candles[-16:-1]
        prior_low = min(float(c["low"]) for c in prior)
        prior_high = max(float(c["high"]) for c in prior)
        o_p, h_p, l_p, c_p = float(last["open"]), float(last["high"]), float(last["low"]), float(last["close"])
        if c_p <= 0 or abs(live_price - c_p) / c_p > 0.025:
            continue
        body = max(abs(c_p - o_p), c_p * 0.0005)
        atr_pct = _get_tf_field(snap, "atr_pct")
        sr_sig = str(_get_tf_field(snap, "sr_break_signal", "") or "")
        trama_st = str(_get_tf_field(snap, "trama_state", "") or "")
        vol_r = _get_tf_field(snap, "vol_ratio")
        vol_ok = (vol_r is None) or (float(vol_r) >= 1.15)

        if prior_low > 0 and (prior_low * 0.978 <= l_p < prior_low * 0.998) and c_p > prior_low:
            if sr_sig == "Break Support (Vol Xác nhận)" or trama_1d_st == "Dưới TRAMA (Giảm)":
                continue
            lower_wick = min(o_p, c_p) - l_p
            if lower_wick >= 1.1 * body and (vol_ok or "Fakeout Hỗ trợ" in sr_sig):
                conf = 82
                lux_tags: list[str] = []
                if "Fakeout Hỗ trợ" in sr_sig:
                    conf += 6
                    lux_tags.append("Bull Wick S/R")
                if "Trên TRAMA" in trama_st:
                    conf += 2
                    lux_tags.append("Trên TRAMA")
                lux_note = f" + LuxAlgo ({', '.join(lux_tags)})" if lux_tags else ""
                sl_pct, sl, tp1, tp2, cap = compute_five_strategy_levels(
                    live_price, True, atr_pct, risk_usd, dec, extra_sl_price=l_p, min_sl_pct=2.2
                )
                return {
                    "strategy": "SFP",
                    "label": "1. Quét thanh khoản (SFP)",
                    "symbol": symbol,
                    "timeframe": tf,
                    "timeframe_note": describe_timeframe_note(tf),
                    "direction": "Long",
                    "entry": round(live_price, dec),
                    "sl": sl,
                    "sl_pct": sl_pct,
                    "tp1": tp1,
                    "tp2": tp2,
                    "capital_usd": cap,
                    "risk_usd": risk_usd,
                    "confidence": min(95, conf),
                    "regime": f"Sweep / Reclaim ({tf})",
                    "reason": f"Nến {tf} quét đáy {prior_low:.{dec}f} (râu {l_p:.{dec}f}) rồi đóng rút chân lên {c_p:.{dec}f}{lux_note}",
                }

        if prior_high > 0 and (prior_high * 1.002 < h_p <= prior_high * 1.022) and c_p < prior_high:
            if sr_sig == "Break Resistance (Vol Xác nhận)" or trama_1d_st == "Trên TRAMA (Tăng)":
                continue
            upper_wick = h_p - max(o_p, c_p)
            if upper_wick >= 1.1 * body and (vol_ok or "Fakeout Kháng cự" in sr_sig):
                conf = 82
                lux_tags = []
                if "Fakeout Kháng cự" in sr_sig:
                    conf += 6
                    lux_tags.append("Bear Wick S/R")
                if "Dưới TRAMA" in trama_st:
                    conf += 2
                    lux_tags.append("Dưới TRAMA")
                lux_note = f" + LuxAlgo ({', '.join(lux_tags)})" if lux_tags else ""
                sl_pct, sl, tp1, tp2, cap = compute_five_strategy_levels(
                    live_price, False, atr_pct, risk_usd, dec, extra_sl_price=h_p, min_sl_pct=2.2
                )
                return {
                    "strategy": "SFP",
                    "label": "1. Quét thanh khoản (SFP)",
                    "symbol": symbol,
                    "timeframe": tf,
                    "timeframe_note": describe_timeframe_note(tf),
                    "direction": "Short",
                    "entry": round(live_price, dec),
                    "sl": sl,
                    "sl_pct": sl_pct,
                    "tp1": tp1,
                    "tp2": tp2,
                    "capital_usd": cap,
                    "risk_usd": risk_usd,
                    "confidence": min(95, conf),
                    "regime": f"Sweep / Reclaim ({tf})",
                    "reason": f"Nến {tf} quét đỉnh {prior_high:.{dec}f} (râu {h_p:.{dec}f}) rồi đóng rút râu xuống {c_p:.{dec}f}{lux_note}",
                }
    return None


def _detect_pullback_signal(
    symbol: str,
    tf_map: dict[str, Any],
    summary: AssetSummary,
    live_price: float,
    risk_usd: float,
    dec: int,
) -> dict[str, Any] | None:
    """2. Trend Pullback to Confluence prioritizing 4H/1D/1W (ADX > 25 + TRAMA + EMA/Pivot/S-R/Fib)."""
    if live_price <= 0:
        return None
    for tf in ("4H", "1D", "1W", "1H"):
        snap = tf_map.get(tf)
        if not snap:
            continue
        if tf in {"15M", "30M", "1H", "4H"}:
            htf_snap = tf_map.get("1D") or tf_map.get("1W") or snap
        elif tf == "1D":
            htf_snap = tf_map.get("1W") or tf_map.get("1M") or snap
        else:
            htf_snap = tf_map.get("1M") or snap

        adx_htf = _get_tf_field(htf_snap, "adx14") or 0.0
        adx_tf = _get_tf_field(snap, "adx14") or 0.0
        if max(float(adx_htf), float(adx_tf)) < 25.0:
            continue

        trama_st = str(_get_tf_field(snap, "trama_state", "") or "")
        if trama_st == "TRAMA Đi ngang (Sideway)":
            continue  # Sideways filter: TRAMA flat means chop, skip pullback trend entries

        align_htf = str(_get_tf_field(htf_snap, "ma_alignment", ""))
        score_htf = (
            summary.score_1d
            if (summary.score_1d is not None and tf in {"15M", "30M", "1H", "4H"})
            else summary.weighted_score
        )
        if score_htf >= 2.5 and ("Bullish" in align_htf or summary.weighted_score >= 3.0):
            is_long = True
        elif score_htf <= -2.5 and ("Bearish" in align_htf or summary.weighted_score <= -3.0):
            is_long = False
        else:
            continue

        # Do not pull back Long into descending TRAMA or Short into rising TRAMA
        if is_long and trama_st == "Dưới TRAMA (Giảm)":
            continue
        if (not is_long) and trama_st == "Trên TRAMA (Tăng)":
            continue

        ema20 = _get_tf_field(snap, "ema20")
        ema50 = _get_tf_field(snap, "ema50")
        trama_lvl = _get_tf_field(snap, "trama")
        s1 = _get_tf_field(snap, "s1")
        r1 = _get_tf_field(snap, "r1")
        pivot = _get_tf_field(snap, "pivot")
        sr_sup = _get_tf_field(snap, "sr_support")
        sr_res = _get_tf_field(snap, "sr_resistance")
        sh20 = _get_tf_field(snap, "swing_high_20")
        sl20 = _get_tf_field(snap, "swing_low_20")

        factors: list[str] = []
        if any(lvl and abs(live_price - float(lvl)) / live_price <= 0.015 for lvl in (ema20, ema50)):
            factors.append(f"EMA20/50 {tf}")
        if trama_lvl and abs(live_price - float(trama_lvl)) / live_price <= 0.015:
            factors.append(f"TRAMA(99) {tf}")
        key_sr = (s1, pivot, sr_sup) if is_long else (r1, pivot, sr_res)
        if any(lvl and abs(live_price - float(lvl)) / live_price <= 0.015 for lvl in key_sr):
            factors.append(f"S/R-Pivot {tf}")
        if sh20 and sl20 and float(sh20) > float(sl20):
            span = float(sh20) - float(sl20)
            fib_lo = float(sh20) - 0.65 * span if is_long else float(sl20) + 0.46 * span
            fib_hi = float(sh20) - 0.46 * span if is_long else float(sl20) + 0.65 * span
            if min(fib_lo, fib_hi) <= live_price <= max(fib_lo, fib_hi):
                factors.append("Fib 0.5-0.618")

        if len(factors) < 2:
            continue
        vol_tf = _get_tf_field(snap, "vol_ratio")
        if vol_tf is not None and float(vol_tf) > 1.25:
            continue  # High-volume dump/spike is not a calm pullback

        conf = 84 if len(factors) >= 3 else 77
        if (is_long and "Trên TRAMA" in trama_st) or ((not is_long) and "Dưới TRAMA" in trama_st):
            conf += 3
        atr_pct = _get_tf_field(snap, "atr_pct") or summary.atr_4h_pct
        sl_pct, sl, tp1, tp2, cap = compute_five_strategy_levels(live_price, is_long, atr_pct, risk_usd, dec)
        return {
            "strategy": "PULLBACK",
            "label": "2. Trend Pullback hợp lưu",
            "symbol": symbol,
            "timeframe": tf,
            "timeframe_note": describe_timeframe_note(tf),
            "direction": "Long" if is_long else "Short",
            "entry": round(live_price, dec),
            "sl": sl,
            "sl_pct": sl_pct,
            "tp1": tp1,
            "tp2": tp2,
            "capital_usd": cap,
            "confidence": min(92, conf),
            "regime": f"Trend ADX {max(float(adx_htf), float(adx_tf)):.0f} ({tf})",
            "reason": f"Hồi thuận xu hướng khung {tf} về hợp lưu ({' + '.join(factors)})",
        }
    return None


def _detect_vcp_signal(
    symbol: str,
    tf_map: dict[str, Any],
    live_price: float,
    risk_usd: float,
    dec: int,
) -> dict[str, Any] | None:
    """3. Volatility Contraction Pattern optimized on 1D & 4H (skips 1H/15M fee bleed)."""
    s1d = tf_map.get("1D")
    atr_1d = _get_tf_field(s1d, "atr_pct")
    high_vol_1d = atr_1d is not None and float(atr_1d) > 5.0

    for tf in ("1D", "4H", "1W"):
        snap = tf_map.get(tf)
        if not snap:
            continue
        vol_r = _get_tf_field(snap, "vol_ratio")
        if vol_r is None or float(vol_r) < 1.5:
            continue
        bb_w = _get_tf_field(snap, "bb_width_pct")
        candles = [c for c in _get_tf_candles(snap, limit=18) if c.get("is_closed", True)]
        if len(candles) < 8:
            continue
        prev10 = candles[-11:-1]
        first_rng = max(float(c["high"]) for c in prev10[:5]) - min(float(c["low"]) for c in prev10[:5])
        second_rng = max(float(c["high"]) for c in prev10[5:]) - min(float(c["low"]) for c in prev10[5:])
        contracted = (bb_w is not None and float(bb_w) <= 5.5) or (first_rng > 0 and second_rng < first_rng * 0.75)
        if not contracted:
            continue

        last = candles[-1]
        prev_hi = max(float(c["high"]) for c in prev10)
        prev_lo = min(float(c["low"]) for c in prev10)
        c_p = float(last["close"])
        atr_pct = _get_tf_field(snap, "atr_pct")
        sr_sig = str(_get_tf_field(snap, "sr_break_signal", "") or "")
        vol_osc = _get_tf_field(snap, "vol_osc_pct")
        trama_st = str(_get_tf_field(snap, "trama_state", "") or "")

        if c_p > prev_hi:
            # Guard against weak-volume breakouts, wick traps, or late breakouts when ATR 1D > 5%
            if sr_sig in {"Break Resistance (Vol yếu)", "Fakeout Kháng cự (Rút râu)"} or trama_st == "Dưới TRAMA (Giảm)":
                continue
            if high_vol_1d and sr_sig != "Break Resistance (Vol Xác nhận)" and float(vol_r) < 2.0:
                continue
            conf = 79
            lux_note = ""
            if sr_sig == "Break Resistance (Vol Xác nhận)" or (vol_osc is not None and float(vol_osc) > 20.0):
                conf += 7
                lux_note = f" + LuxAlgo Vol Osc {float(vol_osc or 0):+.0f}% Break"
            if "Trên TRAMA" in trama_st:
                conf += 2
            sl_pct, sl, tp1, tp2, cap = compute_five_strategy_levels(live_price, True, atr_pct, risk_usd, dec)
            return {
                "strategy": "VCP",
                "label": "3. Nén biến động (VCP/Squeeze)",
                "symbol": symbol,
                "timeframe": tf,
                "timeframe_note": describe_timeframe_note(tf),
                "direction": "Long",
                "entry": round(live_price, dec),
                "sl": sl,
                "sl_pct": sl_pct,
                "tp1": tp1,
                "tp2": tp2,
                "capital_usd": cap,
                "confidence": min(93, conf),
                "regime": f"Breakout Vol {float(vol_r):.1f}x ({tf})",
                "reason": f"Thoát nền nén {tf} vượt đỉnh {prev_hi:.{dec}f} kèm Volume {float(vol_r):.1f}x{lux_note}",
            }
        if c_p < prev_lo:
            if sr_sig in {"Break Support (Vol yếu)", "Fakeout Hỗ trợ (Rút chân)"} or trama_st == "Trên TRAMA (Tăng)":
                continue
            if high_vol_1d and sr_sig != "Break Support (Vol Xác nhận)" and float(vol_r) < 2.0:
                continue
            conf = 79
            lux_note = ""
            if sr_sig == "Break Support (Vol Xác nhận)" or (vol_osc is not None and float(vol_osc) > 20.0):
                conf += 7
                lux_note = f" + LuxAlgo Vol Osc {float(vol_osc or 0):+.0f}% Break"
            if "Dưới TRAMA" in trama_st:
                conf += 2
            sl_pct, sl, tp1, tp2, cap = compute_five_strategy_levels(live_price, False, atr_pct, risk_usd, dec)
            return {
                "strategy": "VCP",
                "label": "3. Nén biến động (VCP/Squeeze)",
                "symbol": symbol,
                "timeframe": tf,
                "timeframe_note": describe_timeframe_note(tf),
                "direction": "Short",
                "entry": round(live_price, dec),
                "sl": sl,
                "sl_pct": sl_pct,
                "tp1": tp1,
                "tp2": tp2,
                "capital_usd": cap,
                "confidence": min(93, conf),
                "regime": f"Breakdown Vol {float(vol_r):.1f}x ({tf})",
                "reason": f"Phá nền nén {tf} thủng đáy {prev_lo:.{dec}f} kèm Volume {float(vol_r):.1f}x{lux_note}",
            }
    return None


def _detect_mean_rev_signal(
    symbol: str,
    tf_map: dict[str, Any],
    live_price: float,
    risk_usd: float,
    dec: int,
) -> dict[str, Any] | None:
    """4. Mean Reversion + RSI Divergence across timeframes (avoids runaway trend / Vol Breaks)."""
    s1d = tf_map.get("1D")
    atr_1d = _get_tf_field(s1d, "atr_pct")
    if atr_1d is not None and float(atr_1d) >= 4.5:
        return None
    s4h = tf_map.get("4H")
    adx_4h = float(_get_tf_field(s4h, "adx14") or 20.0)

    for tf in ("4H", "1H", "1D"):
        snap = tf_map.get(tf)
        if not snap:
            continue
        adx_tf = float(_get_tf_field(snap, "adx14") or 20.0)
        if adx_tf >= 34.0 or (tf in {"15M", "30M", "1H", "4H"} and adx_4h >= 34.0):
            continue  # Avoid fading strong runaway trends
        rsi = _get_tf_field(snap, "rsi14")
        pct_ema20 = _get_tf_field(snap, "pct_vs_ema20")
        bb_b = _get_tf_field(snap, "bb_pct_b")
        if rsi is None:
            continue
        candles = [c for c in _get_tf_candles(snap, limit=18) if c.get("is_closed", True) and c.get("rsi14") is not None]
        if len(candles) < 8:
            continue
        half = len(candles) // 2
        c1, c2 = candles[:half], candles[half:]
        atr_pct = _get_tf_field(snap, "atr_pct")
        sr_sig = str(_get_tf_field(snap, "sr_break_signal", "") or "")
        trama_st = str(_get_tf_field(snap, "trama_state", "") or "")

        # Bullish Mean Reversion + RSI Bullish Divergence
        stretched_low = (pct_ema20 is not None and float(pct_ema20) <= -2.2) or (bb_b is not None and float(bb_b) <= 0.08)
        if float(rsi) <= 30.0 and stretched_low:
            if sr_sig == "Break Support (Vol Xác nhận)":
                continue  # Don't fade a volume-confirmed S/R breakdown
            lo1, lo2 = min(float(c["low"]) for c in c1), min(float(c["low"]) for c in c2)
            r1, r2 = min(float(c["rsi14"]) for c in c1), min(float(c["rsi14"]) for c in c2)
            if lo2 <= lo1 * 1.002 and r2 > r1 + 1.5:
                conf = 84
                lux_note = ""
                if "Fakeout Hỗ trợ" in sr_sig:
                    conf += 5
                    lux_note = " + Bull Wick S/R"
                elif trama_st == "TRAMA Đi ngang (Sideway)":
                    conf += 3
                    lux_note = " + Biên TRAMA Sideway"
                sl_pct, sl, tp1, tp2, cap = compute_five_strategy_levels(live_price, True, atr_pct, risk_usd, dec)
                return {
                    "strategy": "MEAN_REV",
                    "label": "4. Mean Reversion + Phân kỳ",
                    "symbol": symbol,
                    "timeframe": tf,
                    "timeframe_note": describe_timeframe_note(tf),
                    "direction": "Long",
                    "entry": round(live_price, dec),
                    "sl": sl,
                    "sl_pct": sl_pct,
                    "tp1": tp1,
                    "tp2": tp2,
                    "capital_usd": cap,
                    "confidence": min(93, conf),
                    "regime": f"Oversold RSI {float(rsi):.1f} ({tf})",
                    "reason": f"Quá bán cực độ {tf} (RSI {float(rsi):.1f}) + phân kỳ dương RSI ({r1:.1f}->{r2:.1f}){lux_note}",
                }

        # Bearish Mean Reversion + RSI Bearish Divergence
        stretched_high = (pct_ema20 is not None and float(pct_ema20) >= 2.2) or (bb_b is not None and float(bb_b) >= 0.92)
        if float(rsi) >= 70.0 and stretched_high:
            if sr_sig == "Break Resistance (Vol Xác nhận)":
                continue  # Don't fade a volume-confirmed S/R breakout
            hi1, hi2 = max(float(c["high"]) for c in c1), max(float(c["high"]) for c in c2)
            r1, r2 = max(float(c["rsi14"]) for c in c1), max(float(c["rsi14"]) for c in c2)
            if hi2 >= hi1 * 0.998 and r2 < r1 - 1.5:
                conf = 84
                lux_note = ""
                if "Fakeout Kháng cự" in sr_sig:
                    conf += 5
                    lux_note = " + Bear Wick S/R"
                elif trama_st == "TRAMA Đi ngang (Sideway)":
                    conf += 3
                    lux_note = " + Biên TRAMA Sideway"
                sl_pct, sl, tp1, tp2, cap = compute_five_strategy_levels(live_price, False, atr_pct, risk_usd, dec)
                return {
                    "strategy": "MEAN_REV",
                    "label": "4. Mean Reversion + Phân kỳ",
                    "symbol": symbol,
                    "timeframe": tf,
                    "timeframe_note": describe_timeframe_note(tf),
                    "direction": "Short",
                    "entry": round(live_price, dec),
                    "sl": sl,
                    "sl_pct": sl_pct,
                    "tp1": tp1,
                    "tp2": tp2,
                    "capital_usd": cap,
                    "confidence": min(93, conf),
                    "regime": f"Overbought RSI {float(rsi):.1f} ({tf})",
                    "reason": f"Quá mua cực độ {tf} (RSI {float(rsi):.1f}) + phân kỳ âm RSI ({r1:.1f}->{r2:.1f}){lux_note}",
                }
    return None


def _detect_orderflow_signal(
    symbol: str,
    tf_map: dict[str, Any],
    deriv: CryptoDerivativesSnapshot | None,
    live_price: float,
    risk_usd: float,
    dec: int,
    summary: AssetSummary | None = None,
) -> dict[str, Any] | None:
    """5. Orderflow & Squeeze Fade (prioritizes BTC/ETH; Altcoins require full Taker confirmation)."""
    if deriv is None or live_price <= 0:
        return None
    s4h = tf_map.get("4H")
    w_score = float(summary.weighted_score) if summary is not None else 0.0
    funding = deriv.funding_rate_pct
    basis = deriv.basis_pct
    lsr = deriv.long_short_ratio
    taker = deriv.taker_buy_sell_ratio
    if symbol not in {"BTC", "ETH"} and (taker is None or abs(w_score) >= 4.5):
        return None

    for tf in ("1H", "4H"):
        snap = tf_map.get(tf)
        if not snap:
            continue
        macd_tf = str(_get_tf_field(snap, "macd_state", ""))
        p_tf = str(_get_tf_field(snap, "candle_pattern", ""))
        sr_sig_tf = str(_get_tf_field(snap, "sr_break_signal", "") or "")
        trama_tf_st = str(_get_tf_field(snap, "trama_state", "") or "")
        atr_pct = _get_tf_field(snap, "atr_pct") or _get_tf_field(s4h, "atr_pct")

        # Long Squeeze Fade (Short): crowded Longs + near resistance/LuxAlgo Res + trigger TF momentum weakening
        crowded_long = (funding is not None and funding >= 0.015) or (lsr is not None and lsr >= 1.6)
        res_lvls = [
            _get_tf_field(s4h, "r1"),
            _get_tf_field(snap, "r1"),
            _get_tf_field(s4h, "swing_high_20"),
            _get_tf_field(s4h, "sr_resistance"),
            _get_tf_field(snap, "sr_resistance"),
        ]
        near_res = any(lvl and abs(live_price - float(lvl)) / live_price <= 0.018 for lvl in res_lvls)
        bear_turn = ("Bearish Cross" in macd_tf) or (taker is not None and taker < 0.94) or (p_tf in _REVERSAL_BEAR_PATTERNS)
        if (
            crowded_long
            and near_res
            and bear_turn
            and w_score < 5.5
            and not (sr_sig_tf == "Break Resistance (Vol Xác nhận)" and trama_tf_st == "Trên TRAMA (Tăng)")
        ):
            conf = 81 + (5 if "Fakeout Kháng cự" in sr_sig_tf else 0)
            lux_note = " + Bear Wick S/R" if "Fakeout Kháng cự" in sr_sig_tf else ""
            sl_pct, sl, tp1, tp2, cap = compute_five_strategy_levels(
                live_price, False, atr_pct, risk_usd, dec, min_sl_pct=2.5
            )
            return {
                "strategy": "ORDERFLOW",
                "label": "5. Phái sinh quá tải (Orderflow)",
                "symbol": symbol,
                "timeframe": tf,
                "timeframe_note": describe_timeframe_note(tf),
                "direction": "Short",
                "entry": round(live_price, dec),
                "sl": sl,
                "sl_pct": sl_pct,
                "tp1": tp1,
                "tp2": tp2,
                "capital_usd": cap,
                "confidence": min(92, conf),
                "regime": f"Long Squeeze Fade ({tf})",
                "reason": f"Long quá tải (Funding {funding or 0:+.4f}% / LSR {lsr or 0:.2f}) tại kháng cự + gãy động lượng {tf}{lux_note}",
            }

        # Short Squeeze Fade (Long): crowded Shorts + near support/LuxAlgo Sup + trigger TF momentum turning up
        crowded_short = (
            (funding is not None and funding <= -0.005)
            or (basis is not None and basis <= -0.05)
            or (lsr is not None and lsr <= 0.8)
        )
        sup_lvls = [
            _get_tf_field(s4h, "s1"),
            _get_tf_field(snap, "s1"),
            _get_tf_field(s4h, "swing_low_20"),
            _get_tf_field(s4h, "sr_support"),
            _get_tf_field(snap, "sr_support"),
        ]
        near_sup = any(lvl and abs(live_price - float(lvl)) / live_price <= 0.018 for lvl in sup_lvls)
        bull_turn = ("Bullish Cross" in macd_tf) or (taker is not None and taker > 1.08) or (p_tf in _REVERSAL_BULL_PATTERNS)
        if (
            crowded_short
            and near_sup
            and bull_turn
            and w_score > -5.5
            and not (sr_sig_tf == "Break Support (Vol Xác nhận)" and trama_tf_st == "Dưới TRAMA (Giảm)")
        ):
            conf = 81 + (5 if "Fakeout Hỗ trợ" in sr_sig_tf else 0)
            lux_note = " + Bull Wick S/R" if "Fakeout Hỗ trợ" in sr_sig_tf else ""
            sl_pct, sl, tp1, tp2, cap = compute_five_strategy_levels(
                live_price, True, atr_pct, risk_usd, dec, min_sl_pct=2.5
            )
            return {
                "strategy": "ORDERFLOW",
                "label": "5. Phái sinh quá tải (Orderflow)",
                "symbol": symbol,
                "timeframe": tf,
                "timeframe_note": describe_timeframe_note(tf),
                "direction": "Long",
                "entry": round(live_price, dec),
                "sl": sl,
                "sl_pct": sl_pct,
                "tp1": tp1,
                "tp2": tp2,
                "capital_usd": cap,
                "confidence": min(92, conf),
                "regime": f"Short Squeeze Fade ({tf})",
                "reason": f"Short quá tải (Funding {funding or 0:+.4f}% / Basis {basis or 0:+.2f}%) + Taker Buy {taker or 1:.2f} đảo chiều {tf}{lux_note}",
            }
    return None


def _detect_trend_ema_1d_signal(
    symbol: str,
    tf_map: dict[str, Any],
    summary: AssetSummary,
    live_price: float,
    risk_usd: float,
    dec: int,
    short_scale: float = 1.0,
) -> dict[str, Any] | None:
    """6. Daily Trend Following EMA20/EMA50 + TRAMA(99) (Binance 2025-2026 #1 Performer: +$6,407 / PF 2.05)."""
    s1d = tf_map.get("1D")
    if not s1d or live_price <= 0:
        return None
    ema20 = _get_tf_field(s1d, "ema20")
    ema50 = _get_tf_field(s1d, "ema50")
    if ema20 is None or ema50 is None:
        return None
    e20, e50 = float(ema20), float(ema50)
    adx_1d = float(_get_tf_field(s1d, "adx14") or 0.0)
    if adx_1d < 18.0:
        return None

    trama_1d_st = str(_get_tf_field(s1d, "trama_state", "") or "")
    if trama_1d_st == "TRAMA Đi ngang (Sideway)":
        return None
    pct_e20 = _get_tf_field(s1d, "pct_vs_ema20")
    atr_1d = _get_tf_field(s1d, "atr_pct") or summary.atr_4h_pct
    s1w = tf_map.get("1W")
    w_trama = str(_get_tf_field(s1w, "trama_state", "") or "")
    s4h = tf_map.get("4H")

    if live_price > e20 > e50 and trama_1d_st != "Dưới TRAMA (Giảm)":
        if pct_e20 is not None and float(pct_e20) > 6.5:
            return None
        booster = detect_1d_marubozu_booster(s1d, True) or detect_4h_booster_cluster(s4h, True)
        conf = 85 + (4 if "Trên TRAMA" in trama_1d_st else 0) + (3 if "Trên TRAMA" in w_trama else 0) + (3 if booster else 0)
        sl_pct, sl, tp1, tp2, cap = compute_five_strategy_levels(
            live_price, True, atr_1d, risk_usd, dec, min_sl_pct=4.0, tp1_r_mult=1.5, tp2_r_mult=5.5
        )
        booster_note = f" · Cụm nến 40% sẵn sàng: {booster['label']}" if booster else " · Chia lớp: 60% Core -> nạp 40% khi có 1D Marubozu Vol>1.3x / 4H Bullish SFP"
        return {
            "strategy": "TREND_EMA_1D",
            "label": "6. Trend EMA20/50 1D (Chủ lực)",
            "symbol": symbol,
            "timeframe": "1D",
            "timeframe_note": describe_timeframe_note("1D"),
            "direction": "Long",
            "entry": round(live_price, dec),
            "sl": sl,
            "sl_pct": sl_pct,
            "tp1": tp1,
            "tp2": tp2,
            "capital_usd": cap,
            "risk_usd": risk_usd,
            "entry_core_pct": 60,
            "entry_booster_pct": 40,
            "candle_booster": booster,
            "confidence": min(96, conf),
            "regime": f"EMA20>50 1D (ADX {adx_1d:.0f})",
            "reason": f"Xu hướng tăng 1D chuẩn EMA20 ({e20:.{dec}f}) > EMA50 ({e50:.{dec}f}) + TRAMA ({trama_1d_st or 'OK'}){booster_note}",
        }

    if live_price < e20 < e50 and trama_1d_st != "Trên TRAMA (Tăng)":
        if pct_e20 is not None and float(pct_e20) < -6.5:
            return None
        booster = detect_1d_marubozu_booster(s1d, False) or detect_4h_booster_cluster(s4h, False)
        conf = 85 + (4 if "Dưới TRAMA" in trama_1d_st else 0) + (3 if "Dưới TRAMA" in w_trama else 0) + (3 if booster else 0)
        eff_short_scale = max(0.25, min(1.0, float(short_scale)))
        short_risk = round(float(risk_usd) * eff_short_scale, 2)
        sl_pct, sl, tp1, tp2, cap = compute_five_strategy_levels(
            live_price, False, atr_1d, short_risk, dec, min_sl_pct=4.0, tp1_r_mult=1.5, tp2_r_mult=5.5
        )
        asym_note = "Asym 100L/50S (Short 50% size)" if eff_short_scale < 0.99 else "Full 100%"
        booster_note = f" · Cụm nến 40% sẵn sàng: {booster['label']}" if booster else " · Chia lớp: 60% Core -> nạp 40% khi có 1D Marubozu Vol>1.3x / 4H Shooting Star"
        return {
            "strategy": "TREND_EMA_1D",
            "label": "6. Trend EMA20/50 1D (Chủ lực)",
            "symbol": symbol,
            "timeframe": "1D",
            "timeframe_note": describe_timeframe_note("1D"),
            "direction": "Short",
            "entry": round(live_price, dec),
            "sl": sl,
            "sl_pct": sl_pct,
            "tp1": tp1,
            "tp2": tp2,
            "capital_usd": cap,
            "risk_usd": short_risk,
            "asym_scale": eff_short_scale,
            "entry_core_pct": 60,
            "entry_booster_pct": 40,
            "candle_booster": booster,
            "confidence": min(96, conf),
            "regime": f"EMA20<50 1D (ADX {adx_1d:.0f} · {asym_note})",
            "reason": f"Xu hướng giảm 1D chuẩn EMA20 ({e20:.{dec}f}) < EMA50 ({e50:.{dec}f}) [{asym_note}] + TRAMA ({trama_1d_st or 'OK'}){booster_note}",
        }
    return None


def _detect_donchian_1d_signal(
    symbol: str,
    tf_map: dict[str, Any],
    live_price: float,
    risk_usd: float,
    dec: int,
) -> dict[str, Any] | None:
    """7. Turtle Donchian 20D/10D Channel Breakout on 1D (Binance 2026 PF 3.24 / 2Y PF 1.55)."""
    s1d = tf_map.get("1D")
    if not s1d or live_price <= 0:
        return None
    candles = [c for c in _get_tf_candles(s1d, limit=24) if c.get("is_closed", True)]
    if len(candles) < 15:
        return None
    last = candles[-1]
    lookback = candles[-21:-1] if len(candles) >= 21 else candles[:-1]
    exit_chan = candles[-11:-1] if len(candles) >= 11 else candles[:-1]
    hi20 = max(float(c["high"]) for c in lookback)
    lo20 = min(float(c["low"]) for c in lookback)
    hi10 = max(float(c["high"]) for c in exit_chan)
    lo10 = min(float(c["low"]) for c in exit_chan)
    c_p = float(last["close"])
    if c_p <= 0 or abs(live_price - c_p) / c_p > 0.03:
        return None

    atr_1d = _get_tf_field(s1d, "atr_pct")
    sr_sig = str(_get_tf_field(s1d, "sr_break_signal", "") or "")
    trama_st = str(_get_tf_field(s1d, "trama_state", "") or "")

    if c_p > hi20 and trama_st != "Dưới TRAMA (Giảm)" and sr_sig != "Fakeout Kháng cự (Rút râu)":
        conf = 81 + (5 if "Vol Xác nhận" in sr_sig else 0) + (3 if "Trên TRAMA" in trama_st else 0)
        sl_pct, sl, tp1, tp2, cap = compute_five_strategy_levels(
            live_price, True, atr_1d, risk_usd, dec, min_sl_pct=3.0, tp1_r_mult=1.5, tp2_r_mult=5.0
        )
        return {
            "strategy": "DONCHIAN_1D",
            "label": "7. Turtle Donchian 20D/10D (1D)",
            "symbol": symbol,
            "timeframe": "1D",
            "timeframe_note": describe_timeframe_note("1D"),
            "direction": "Long",
            "entry": round(live_price, dec),
            "sl": sl,
            "sl_pct": sl_pct,
            "tp1": tp1,
            "tp2": tp2,
            "capital_usd": cap,
            "risk_usd": risk_usd,
            "confidence": min(93, conf),
            "regime": "Donchian 20D Breakout",
            "reason": f"Đóng nến 1D ({c_p:.{dec}f}) phá đỉnh 20 ngày ({hi20:.{dec}f}) · Trailing exit 10D @ {lo10:.{dec}f}",
        }

    if c_p < lo20 and trama_st != "Trên TRAMA (Tăng)" and sr_sig != "Fakeout Hỗ trợ (Rút chân)":
        conf = 81 + (5 if "Vol Xác nhận" in sr_sig else 0) + (3 if "Dưới TRAMA" in trama_st else 0)
        sl_pct, sl, tp1, tp2, cap = compute_five_strategy_levels(
            live_price, False, atr_1d, risk_usd, dec, min_sl_pct=3.0, tp1_r_mult=1.5, tp2_r_mult=5.0
        )
        return {
            "strategy": "DONCHIAN_1D",
            "label": "7. Turtle Donchian 20D/10D (1D)",
            "symbol": symbol,
            "timeframe": "1D",
            "timeframe_note": describe_timeframe_note("1D"),
            "direction": "Short",
            "entry": round(live_price, dec),
            "sl": sl,
            "sl_pct": sl_pct,
            "tp1": tp1,
            "tp2": tp2,
            "capital_usd": cap,
            "risk_usd": risk_usd,
            "confidence": min(93, conf),
            "regime": "Donchian 20D Breakdown",
            "reason": f"Đóng nến 1D ({c_p:.{dec}f}) thủng đáy 20 ngày ({lo20:.{dec}f}) · Trailing exit 10D @ {hi10:.{dec}f}",
        }
    return None


def scan_five_strategies(
    summaries: list[AssetSummary],
    derivatives: list[CryptoDerivativesSnapshot],
    tf_maps: dict[str, dict[str, Any]],
    live_prices: dict[str, float],
    risk_usd: float = 100.0,
    use_allocation: bool = True,
) -> list[dict[str, Any]]:
    """Scan all USD assets across the 7 optimized strategies calibrated for $10,000 capital."""
    deriv_map = {d.symbol: d for d in derivatives}
    found: list[dict[str, Any]] = []
    downscaled = float(risk_usd) <= 55.0

    def _risk_for(code: str) -> float:
        if not use_allocation:
            return float(risk_usd)
        return get_strategy_risk_usd(code, base_risk_usd=max(50.0, float(risk_usd)), downscaled=downscaled)

    for s in summaries:
        if s.currency != "USD":
            continue
        price = float(live_prices.get(s.symbol) or s.current_price or 0.0)
        if price <= 0:
            continue
        tf_map = tf_maps.get(s.symbol) or {}
        dec = 0 if s.currency == "VND" else 2
        profile = get_symbol_strategy_profile(s.symbol, s.category)
        preferred = list(profile.get("preferred") or ())
        asym_short_scale = float(profile.get("asymmetric_short_scale") or 1.0)
        enforce_soft = bool(tf_map.get("1D"))

        for sig in (
            _detect_trend_ema_1d_signal(s.symbol, tf_map, s, price, _risk_for("TREND_EMA_1D"), dec, short_scale=asym_short_scale),
            _detect_donchian_1d_signal(s.symbol, tf_map, price, _risk_for("DONCHIAN_1D"), dec),
            _detect_pullback_signal(s.symbol, tf_map, s, price, _risk_for("PULLBACK"), dec),
            _detect_vcp_signal(s.symbol, tf_map, price, _risk_for("VCP"), dec),
            _detect_mean_rev_signal(s.symbol, tf_map, price, _risk_for("MEAN_REV"), dec),
            _detect_orderflow_signal(s.symbol, tf_map, deriv_map.get(s.symbol), price, _risk_for("ORDERFLOW"), dec, summary=s),
            _detect_sfp_signal(s.symbol, tf_map, price, _risk_for("SFP"), dec),
        ):
            if sig is not None:
                allowed, _gate_reason = evaluate_symbol_tactic_gate(
                    sig,
                    tf_map,
                    category=s.category,
                    enforce_soft_blocks=enforce_soft,
                )
                if not allowed:
                    continue
                sig.setdefault("timeframe_note", describe_timeframe_note(sig.get("timeframe", "4H")))
                st_code = sig["strategy"]
                if preferred and st_code == preferred[0]:
                    sig["confidence"] = min(96, int(sig.get("confidence") or 80) + 4)
                vr_1d = s.vol_ratio_1d if s.vol_ratio_1d is not None else _get_tf_field(tf_map.get("1D"), "vol_ratio")
                if vr_1d is not None:
                    vr_f = float(vr_1d)
                    sig["vol_ratio_1d"] = round(vr_f, 2)
                    if st_code in {"DONCHIAN_1D", "TREND_EMA_1D", "VCP"}:
                        if vr_f >= 1.4:
                            sig["confidence"] = min(96, int(sig.get("confidence") or 80) + 3)
                            sig["reason"] = f"{sig.get('reason', '')} · Vol 1D {vr_f:.1f}x xác nhận"
                        elif vr_f <= 0.55 and st_code in {"DONCHIAN_1D", "VCP"}:
                            sig["confidence"] = max(60, int(sig.get("confidence") or 80) - 5)
                            sig["reason"] = f"{sig.get('reason', '')} · Vol 1D yếu ({vr_f:.2f}x)"
                sig["tactic_note"] = str(profile.get("note") or "")
                sig["tactic_preferred"] = preferred
                sig.setdefault("risk_usd", _risk_for(st_code))
                if sig.get("direction") == "Short" and "asym_scale" not in sig:
                    eff_short_scale = 1.0
                    if profile.get("block_short") and profile.get("conditional_dotcom_short"):
                        eff_short_scale = float(profile.get("conditional_dotcom_short_scale") or 0.35)
                    elif profile.get("high_risk_short_unlocked") and asym_short_scale < 0.99:
                        eff_short_scale = asym_short_scale
                    if eff_short_scale < 0.99:
                        sig["asym_scale"] = eff_short_scale
                        sig["risk_usd"] = round(float(sig.get("risk_usd") or _risk_for(st_code)) * eff_short_scale, 2)
                        sig["capital_usd"] = round(float(sig.get("capital_usd") or 0.0) * eff_short_scale, 2)
                        pct_lbl = int(round(eff_short_scale * 100))
                        sig["reason"] = f"{sig.get('reason', '')} · [Dot-com Guard · Short thận trọng {pct_lbl}%]"
                if use_allocation:
                    scale_cap = max(0.5, min(1.0, float(risk_usd) / 100.0)) if risk_usd > 0 else 0.5
                    cap_limit = STRATEGY_MAX_NOTIONAL_10K.get(st_code)
                    if cap_limit:
                        sig_asym = float(sig.get("asym_scale") or 1.0)
                        eff_cap_limit = cap_limit * scale_cap * sig_asym
                        if float(sig.get("capital_usd") or 0.0) > eff_cap_limit:
                            sig["capital_usd"] = round(eff_cap_limit, 2)
                            sig["risk_usd"] = round(eff_cap_limit * (float(sig.get("sl_pct") or 3.0) / 100.0), 2)
                found.append(sig)

    found.sort(key=lambda x: x["confidence"], reverse=True)
    return found


def build_bot_insight(
    summaries: list[AssetSummary],
    short_summaries: list[ShortTimeframeSummary],
    derivatives: list[CryptoDerivativesSnapshot],
    tf_maps: dict[str, dict[str, Any]],
    live_prices: dict[str, float],
    perf: TradingPerformanceSummary,
    all_orders: list[dict[str, Any]],
    active_orders: list[ActiveOrderStatus],
    base_4h_risk: float = 100.0,
    base_short_risk: float = 50.0,
    tz_name: str = "Asia/Bangkok",
    cb_reset_at: str = "",
) -> dict[str, Any]:
    """Compute full live strategy snapshot (Primary Call, Governance, Guards, DCA)."""
    gov = assess_portfolio_context(
        perf=perf,
        all_orders=all_orders,
        active_orders=active_orders,
        base_4h_risk=base_4h_risk,
        base_short_risk=base_short_risk,
        tz_name=tz_name,
        cb_reset_at=cb_reset_at,
    )
    deriv_map = {d.symbol: d for d in derivatives}
    short_map = {s.symbol: s for s in short_summaries}
    filter_map: dict[str, AssetFilterReport] = {
        s.symbol: evaluate_asset_filters(
            symbol=s.symbol,
            tf_map=tf_maps.get(s.symbol),
            deriv=deriv_map.get(s.symbol),
            summary=s,
            short_summary=short_map.get(s.symbol),
        )
        for s in summaries
    }

    # Pick Single Primary Conviction Call among USD assets
    primary_call: dict[str, Any] | None = None
    best_score = -1.0
    for s in summaries:
        if s.currency != "USD":
            continue
        flt = filter_map[s.symbol]
        prof = get_symbol_strategy_profile(s.symbol, s.category)
        is_long = s.weighted_score >= 0
        if (not is_long) and (flt.block_short or prof.get("block_short")):
            continue
        if is_long and flt.block_long_chase:
            continue
        # Rank strength: Leader for Long, Laggard (most negative) for Short
        strength = abs(s.weighted_score)
        if strength > best_score:
            best_score = strength
            price = float(live_prices.get(s.symbol) or s.current_price or 0.0)
            if price <= 0:
                continue
            dec = 0 if s.currency == "VND" else 2
            mode, entry1, entry2, entry_text = pick_4h_entry_plan(s, tf_maps.get(s.symbol), price, is_long, flt)
            sl_pct, sl_price, tp1, tp2, cap = compute_4h_bot_levels(
                entry_price=entry1,
                is_long=is_long,
                atr_4h_pct=s.atr_4h_pct,
                risk_usd=gov.effective_4h_risk_usd,
                dec=dec,
            )
            flip_dir = "SHORT" if is_long else "LONG"
            primary_call = {
                "symbol": s.symbol,
                "direction": "LONG" if is_long else "SHORT",
                "rating": s.rating_5_tier,
                "weighted_score": s.weighted_score,
                "entry_mode": mode,
                "entry_text": entry_text,
                "entry_primary": entry1,
                "entry_limit": entry2,
                "sl_pct": sl_pct,
                "sl": sl_price,
                "tp1": tp1,
                "tp2": tp2,
                "risk_usd": gov.effective_4h_risk_usd,
                "capital_usd": cap,
                "flip_trigger": f"Đóng nến 4H vượt/phá SL ({sl_price:.{dec}f}) -> hủy kèo & xét đảo {flip_dir}",
            }

    btc_price = live_prices.get("BTC") or next((s.current_price for s in summaries if s.symbol == "BTC"), None)
    btc_dca = evaluate_btc_spot_dca(btc_price, tf_maps.get("BTC"))
    us_equity_dca = evaluate_us_stock_dca_zones(summaries, tf_maps, live_prices)
    soft_sl_warnings = evaluate_open_soft_sl(active_orders, filter_map)

    active_guards = [
        {"symbol": sym, "reasons": flt.reasons, "absorption": flt.absorption_long, "rejection": flt.rejection_short, "squeeze": flt.short_squeeze_guard}
        for sym, flt in filter_map.items()
        if flt.reasons
    ]
    five_signals = scan_five_strategies(
        summaries=summaries,
        derivatives=derivatives,
        tf_maps=tf_maps,
        live_prices=live_prices,
        risk_usd=min(gov.effective_4h_risk_usd, 50.0) if gov.downscaled_to_50 else gov.effective_4h_risk_usd,
    )

    scale_in_watch = evaluate_trend_ema_scale_in(
        all_orders=all_orders,
        tf_maps=tf_maps,
        live_prices=live_prices,
        open_heat_usd=gov.open_heat_usd,
        max_heat_usd=gov.max_heat_usd,
    )

    return {
        "governance": {
            **asdict(gov),
            "active_correlated_directions": sorted(gov.active_correlated_directions),
        },
        "portfolio_allocation": PORTFOLIO_ALLOCATION_10K,
        "primary_call": primary_call,
        "btc_dca": btc_dca,
        "us_equity_dca": us_equity_dca,
        "soft_sl_warnings": soft_sl_warnings,
        "active_guards": active_guards[:8],
        "five_strategy_signals": five_signals[:16],
        "candle_scale_in_watch": scale_in_watch,
    }


def _to_plain_dict(obj: Any) -> dict[str, Any]:
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return dict(obj)
    return asdict(obj)


def build_year_end_2026_review(
    perf: TradingPerformanceSummary | dict[str, Any],
    all_orders: list[dict[str, Any]],
    summaries: list[AssetSummary],
    macro_snapshots: dict[str, dict[str, Any]] | None = None,
    tz_name: str = "Asia/Bangkok",
) -> dict[str, Any]:
    """Build 2026 Year-End trading performance review and 2027 regime-driven outlook."""
    perf_d = _to_plain_dict(perf)
    now_str = datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d %H:%M:%S")

    kpi = {
        "total_orders": int(perf_d.get("total_orders") or len(all_orders or [])),
        "closed_orders": int(perf_d.get("closed_orders") or 0),
        "wins": int(perf_d.get("wins") or 0),
        "losses": int(perf_d.get("losses") or 0),
        "win_rate_pct": round(float(perf_d.get("win_rate_pct") or 0.0), 1),
        "net_pnl_usd": round(float(perf_d.get("net_pnl_usd") or 0.0), 2),
        "profit_factor": round(float(perf_d.get("profit_factor") or 0.0), 2),
        "expectancy_usd": round(float(perf_d.get("expectancy_usd") or 0.0), 2),
        "max_drawdown_usd": round(float(perf_d.get("max_drawdown_usd") or 0.0), 2),
        "best_strategy": str(perf_d.get("best_strategy") or ""),
    }

    raw_strats = [_to_plain_dict(r) for r in (perf_d.get("by_strategy") or [])]
    by_strategy = sorted(
        raw_strats,
        key=lambda r: (float(r.get("net_pnl_usd") or 0.0), float(r.get("profit_factor") or 0.0)),
        reverse=True,
    )
    by_timeframe = [_to_plain_dict(r) for r in (perf_d.get("by_timeframe") or [])]

    by_asset = [_to_plain_dict(r) for r in (perf_d.get("by_asset") or [])]
    if not by_asset and all_orders:
        agg: dict[str, dict[str, Any]] = {}
        for o in all_orders:
            if o.get("status") not in {"Chốt lời", "Cắt lỗ", "Đóng tay"}:
                continue
            sym = str(o.get("symbol") or "").upper()
            pnl = float(o.get("pnl_usd") or 0.0)
            bucket = agg.setdefault(sym, {"symbol": sym, "closed_orders": 0, "wins": 0, "losses": 0, "net_pnl_usd": 0.0})
            bucket["closed_orders"] += 1
            if pnl > 0:
                bucket["wins"] += 1
            elif pnl < 0:
                bucket["losses"] += 1
            bucket["net_pnl_usd"] = round(bucket["net_pnl_usd"] + pnl, 2)
        for b in agg.values():
            b["win_rate_pct"] = round((b["wins"] / b["closed_orders"]) * 100.0, 1) if b["closed_orders"] else 0.0
        by_asset = list(agg.values())

    top_winners = sorted(
        [a for a in by_asset if float(a.get("net_pnl_usd") or 0.0) > 0],
        key=lambda a: float(a.get("net_pnl_usd") or 0.0),
        reverse=True,
    )[:3]
    top_losers = sorted(
        [a for a in by_asset if float(a.get("net_pnl_usd") or 0.0) < 0],
        key=lambda a: float(a.get("net_pnl_usd") or 0.0),
    )[:3]

    # Regime 2027 analysis from BTC, ETH (AssetSummary) and SP500, NASDAQ (macro_snapshots)
    sum_map: dict[str, Any] = {}
    for s in summaries or []:
        sd = _to_plain_dict(s)
        if sd.get("symbol"):
            sum_map[str(sd["symbol"]).upper()] = sd
    macro_map = macro_snapshots or {}

    crypto_scores: list[float] = []
    crypto_atrs: list[float] = []
    signals_detail: dict[str, dict[str, Any]] = {}
    for csym in ("BTC", "ETH"):
        sd = sum_map.get(csym)
        if sd:
            sc1d = sd.get("score_1d")
            w_sc = sd.get("weighted_score")
            atr_v = sd.get("atr_4h_pct")
            use_sc = float(sc1d) if sc1d is not None else (float(w_sc) if w_sc is not None else 0.0)
            crypto_scores.append(use_sc)
            if atr_v is not None:
                crypto_atrs.append(float(atr_v))
            signals_detail[csym] = {
                "score_1d": sc1d,
                "weighted_score": w_sc,
                "atr_pct": atr_v,
                "rating": sd.get("rating_5_tier", ""),
            }

    eq_scores: list[float] = []
    eq_atrs: list[float] = []
    eq_bull_ma = 0
    eq_bear_ma = 0
    for msym in ("SP500", "NASDAQ"):
        tfs = macro_map.get(msym) or {}
        snap = tfs.get("1D") or tfs.get("4H") or tfs.get("1H")
        if snap is not None:
            sc1d = _get_tf_field(snap, "tf_score")
            atr_v = _get_tf_field(snap, "atr_pct")
            ma_al = str(_get_tf_field(snap, "ma_alignment", "") or "")
            if sc1d is not None:
                eq_scores.append(float(sc1d))
            if atr_v is not None:
                eq_atrs.append(float(atr_v))
            if "Bullish" in ma_al:
                eq_bull_ma += 1
            elif "Bearish" in ma_al:
                eq_bear_ma += 1
            signals_detail[msym] = {
                "score_1d": sc1d,
                "atr_pct": atr_v,
                "ma_alignment": ma_al,
            }

    crypto_avg = sum(crypto_scores) / len(crypto_scores) if crypto_scores else 0.0
    eq_avg = sum(eq_scores) / len(eq_scores) if eq_scores else 0.0
    crypto_atr_avg = sum(crypto_atrs) / len(crypto_atrs) if crypto_atrs else 2.5

    if crypto_avg <= -2.0 and (eq_avg < 0 or eq_bear_ma > eq_bull_ma):
        outlook_title = "2027 Phòng thủ Biến động cao (Bear / High-Vol Regime)"
        recommended_strategies = ["DONCHIAN_1D", "TREND_EMA_1D", "PULLBACK"]
        recommended_2027_allocation = {
            "TREND_EMA_1D": "35% (Chủ lực 1D Trailing)",
            "DONCHIAN_1D": "22% (Phòng thủ Bear Breakout)",
            "PULLBACK": "15% (Chỉ đánh hồi EMA20/TRAMA)",
            "VCP": "5% (Giới hạn nén biến động)",
            "ORDERFLOW": "3% (BTC/ETH quá tải)",
            "RESERVE_SPOT_DCA": "20% (Tiền mặt dự phòng & BTC Spot DCA)",
        }
        action_items = [
            "Ưu tiên DONCHIAN_1D và TREND_EMA_1D trên khung 1D; giữ tỷ trọng tiền mặt dự phòng >= 20%.",
            "Tuyệt đối tuân thủ gate cấm Short đuổi khi RSI 1D quá bán (<=32-34) và khóa SFP/MEAN_REV.",
            "Chờ BTC Spot DCA theo bậc thang <= $40,500 khi có nến đảo chiều xác nhận.",
            "Giữ giới hạn Portfolio Heat <= $1,200 và tự động hạ 50% risk khi Win Rate giảm.",
        ]
    elif crypto_avg >= 2.0 and (eq_avg >= 1.5 or eq_bull_ma > eq_bear_ma):
        outlook_title = "2027 Tăng trưởng Đồng pha (Bull Expansion Regime)"
        recommended_strategies = ["TREND_EMA_1D", "PULLBACK", "DONCHIAN_1D", "VCP"]
        recommended_2027_allocation = {
            "TREND_EMA_1D": "42% (Chủ lực Swing TP2 5.5R)",
            "PULLBACK": "22% (Động cơ 4H hợp lưu)",
            "DONCHIAN_1D": "14% (Breakout 20D)",
            "VCP": "10% (Squeeze 4H cổ phiếu dẫn dắt)",
            "ORDERFLOW": "2% (Bổ trợ phái sinh)",
            "RESERVE_SPOT_DCA": "10% (Đệm margin linh hoạt)",
        }
        action_items = [
            "Tập trung 64% vốn vào TREND_EMA_1D + PULLBACK theo các mã dẫn dắt trên EMA50 1D.",
            "Áp dụng Trailing SL EMA20 1D / 10D sau khi chốt 50% TP1 để ăn trọn sóng lớn 2027.",
            "Không Long đuổi khi giá giãn >= 6.5%-7.0% so với EMA20 1D; chờ nhịp Pullback.",
            "Duy trì chặn VCP 1D trên nhóm US Stock/BNB để tránh nhiễu gap phiên.",
        ]
    elif eq_avg >= 1.0 and crypto_avg < 0:
        outlook_title = "2027 Phân hóa Vĩ mô (US Equity Dẫn dắt · Crypto Tích lũy)"
        recommended_strategies = ["TREND_EMA_1D", "DONCHIAN_1D", "PULLBACK"]
        recommended_2027_allocation = {
            "TREND_EMA_1D": "40% (Ưu tiên US Bull Leaders)",
            "PULLBACK": "20% (Pullback 4H chọn lọc)",
            "DONCHIAN_1D": "15% (BTC/ETH Bear-Bull breakout)",
            "VCP": "7% (Chỉ khung 4H trên US Tech)",
            "ORDERFLOW": "3% (Crypto quá tải)",
            "RESERVE_SPOT_DCA": "15% (Dự phòng & BTC DCA)",
        }
        action_items = [
            "Tập trung Long thuận EMA50 1D ở nhóm US Stock dẫn dắt (V, HWM, LMT, PANW, PLTR, LLY, COST, WMT, BRK.B).",
            "Với Crypto: dùng DONCHIAN_1D cho BTC, TREND_EMA_1D cho ETH/BNB và PULLBACK 4H có lọc RSI cho SOL.",
            "Chặn triệt để VCP 1D ở cổ phiếu Mỹ và chặn Short ngược EMA50 ở nhóm Bull Leaders.",
            "Giữ 15% dự phòng ($1,500/$10k) để tận dụng cơ hội DCA BTC nếu quét thanh khoản sâu.",
        ]
    else:
        outlook_title = "2027 Xoay vòng Có chọn lọc (Mixed Rotation · 1D Core)"
        recommended_strategies = ["TREND_EMA_1D", "PULLBACK", "DONCHIAN_1D"]
        recommended_2027_allocation = {
            "TREND_EMA_1D": "40% (Chủ lực 1D Trailing)",
            "PULLBACK": "20% (4H hợp lưu TRAMA)",
            "DONCHIAN_1D": "14% (Breakout 20D/10D)",
            "VCP": "8% (4H Squeeze chọn lọc)",
            "ORDERFLOW": "3% (BTC/ETH bổ trợ)",
            "RESERVE_SPOT_DCA": "15% (Tiền mặt dự phòng)",
        }
        action_items = [
            "Duy trì phân bổ chuẩn $10,000 @ 2.3x với 40% TREND_EMA_1D và 20% PULLBACK.",
            "Tuân thủ nghiêm per-symbol profile: BTC tránh PULLBACK, BNB chỉ đánh 1D, US Stock chặn VCP 1D.",
            "Không mở lệnh SFP/MEAN_REV tự động khi biến động ATR 1D còn cao.",
            "Đánh giá lại hiệu suất hàng tuần qua /hieusuat để ưu tiên phương thức có Profit Factor > 1.5.",
        ]

    return {
        "generated_at": now_str,
        "kpi": kpi,
        "by_strategy": by_strategy,
        "by_timeframe": by_timeframe,
        "top_winners": top_winners,
        "top_losers": top_losers,
        "regime_2027": {
            "outlook_title": outlook_title,
            "crypto_score_1d_avg": round(crypto_avg, 2),
            "equity_score_1d_avg": round(eq_avg, 2),
            "crypto_atr_avg": round(crypto_atr_avg, 2),
            "signals": signals_detail,
            "recommended_strategies": recommended_strategies,
            "recommended_2027_allocation": recommended_2027_allocation,
            "action_items": action_items,
        },
    }
