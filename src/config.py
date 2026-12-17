"""Shared configuration and environment loading."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any


ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = ROOT_DIR / "config" / "assets.json"


@dataclass(frozen=True)
class AssetConfig:
    """Configuration for a single tracked asset or macro benchmark."""

    symbol: str
    name: str
    category: str
    currency: str
    timeframes: tuple[str, ...]
    price_decimals: int = 2
    binance_symbol: str | None = None
    binance_futures_symbol: str | None = None
    okx_spot: str | None = None
    okx_swap: str | None = None
    yahoo_symbol: str | None = None
    vn_symbol: str | None = None
    matrix_row: int | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AssetConfig":
        return cls(
            symbol=data["symbol"],
            name=data["name"],
            category=data["category"],
            currency=data.get("currency", "USD"),
            timeframes=tuple(data.get("timeframes", ["1H", "4H", "1D", "1W", "1M"])),
            price_decimals=int(data.get("price_decimals", 2)),
            binance_symbol=data.get("binance_symbol"),
            binance_futures_symbol=data.get("binance_futures_symbol"),
            okx_spot=data.get("okx_spot"),
            okx_swap=data.get("okx_swap"),
            yahoo_symbol=data.get("yahoo_symbol"),
            vn_symbol=data.get("vn_symbol"),
            matrix_row=data.get("matrix_row"),
        )


@dataclass(frozen=True)
class AppConfig:
    """Application configuration loaded from config/assets.json and env vars."""

    spreadsheet_id: str
    timezone: str
    fixed_risk_usd: float
    short_fixed_risk_usd: float
    sync_matrix_prices: bool
    matrix_sheet_name: str
    journal_sheet_name: str
    tabs: dict[str, str]
    timeframe_weights: dict[str, float]
    short_timeframe_weights: dict[str, float]
    history_bars_export: dict[str, int]
    macro_history_bars_export: dict[str, int]
    assets: tuple[AssetConfig, ...]
    macro_assets: tuple[AssetConfig, ...]


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


def load_dotenv_if_present(env_path: Path | None = None) -> None:
    """Lightweight .env loader so users do not need python-dotenv installed."""
    target = env_path or (ROOT_DIR / ".env")
    if not target.exists():
        return
    for raw_line in target.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def load_config(config_path: Path | None = None) -> AppConfig:
    """Load application configuration from JSON and environment overrides."""
    load_dotenv_if_present()
    path = config_path or DEFAULT_CONFIG_PATH
    raw = json.loads(path.read_text(encoding="utf-8"))

    spreadsheet_id = os.getenv("SPREADSHEET_ID", "").strip() or raw["spreadsheet_id"]
    fixed_risk_env = os.getenv("FIXED_RISK_USD", "").strip()
    fixed_risk_usd = float(fixed_risk_env) if fixed_risk_env else float(raw.get("fixed_risk_usd", 100.0))
    short_fixed_risk_usd = float(raw.get("short_fixed_risk_usd", 50.0))
    sync_matrix = _parse_bool_env("SYNC_MATRIX_PRICES", bool(raw.get("sync_matrix_prices", False)))

    return AppConfig(
        spreadsheet_id=spreadsheet_id,
        timezone=raw.get("timezone", "Asia/Bangkok"),
        fixed_risk_usd=fixed_risk_usd,
        short_fixed_risk_usd=short_fixed_risk_usd,
        sync_matrix_prices=sync_matrix,
        matrix_sheet_name=raw.get("matrix_sheet_name", "Ma tran & Phan bien"),
        journal_sheet_name=raw.get("journal_sheet_name", "Nhat ky Lenh"),
        tabs=dict(raw["tabs"]),
        timeframe_weights={k: float(v) for k, v in raw["timeframe_weights"].items()},
        short_timeframe_weights={
            k: float(v)
            for k, v in raw.get("short_timeframe_weights", {"1H": 0.40, "30M": 0.30, "15M": 0.30}).items()
        },
        history_bars_export={k: int(v) for k, v in raw["history_bars_export"].items()},
        macro_history_bars_export={k: int(v) for k, v in raw["macro_history_bars_export"].items()},
        assets=tuple(AssetConfig.from_dict(a) for a in raw["assets"]),
        macro_assets=tuple(AssetConfig.from_dict(a) for a in raw.get("macro_assets", [])),
    )
