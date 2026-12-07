"""Configuration loading for trading strategy rules and runtime credentials."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional fallback if dotenv is missing
    def load_dotenv(*_args: Any, **_kwargs: Any) -> bool:
        return False


@dataclass(frozen=True)
class UnderlyingConfig:
    symbol: str = "NIFTY"
    instrument_key: str = "NSE_INDEX|Nifty 50"
    exchange: str = "NFO"
    lot_size: int = 75
    strike_step: int = 50


@dataclass(frozen=True)
class SessionConfig:
    timezone: str = "Asia/Kolkata"
    entry_start: str = "09:20"
    entry_end: str = "14:45"
    square_off_time: str = "15:15"
    intraday_only: bool = True
    enforce_market_hours: bool = True


@dataclass(frozen=True)
class LiquidityConfig:
    min_dte: int = 0
    max_dte: int = 7
    min_oi: int = 100_000
    min_volume: int = 1_000
    max_bid_ask_spread_pct: float = 3.0
    min_option_ltp: float = 5.0
    max_option_ltp: float = 500.0


@dataclass(frozen=True)
class SignalConfig:
    pcr_bullish_min: float = 1.15
    pcr_bearish_max: float = 0.85
    bullish_strategy: str = "bull_call_spread"
    bearish_strategy: str = "bear_put_spread"
    neutral_strategy: str = "iron_condor"
    min_atm_iv: float = 8.0
    max_atm_iv: float = 35.0
    long_delta_target: float = 0.40
    long_delta_min: float = 0.25
    long_delta_max: float = 0.55
    short_delta_target: float = 0.20
    short_delta_min: float = 0.12
    short_delta_max: float = 0.30
    wing_width_points: int = 150


@dataclass(frozen=True)
class RiskConfig:
    initial_capital: float = 500_000.0
    lots_per_trade: int = 1
    max_open_strategies: int = 1
    max_trades_per_day: int = 3
    max_daily_loss: float = 10_000.0
    stop_loss_pct: float = 30.0
    target_profit_pct: float = 50.0
    trailing_stop_pct: float = 15.0
    slippage_bps: float = 10.0
    brokerage_per_order: float = 20.0
    stt_sell_pct: float = 0.10
    exchange_txn_pct: float = 0.03503


@dataclass(frozen=True)
class GateConfig:
    mode: str = "passthrough"
    model_id: str = "convaiinnovations/laya"
    min_confidence: float = 0.75


@dataclass(frozen=True)
class AppConfig:
    underlying: UnderlyingConfig = field(default_factory=UnderlyingConfig)
    session: SessionConfig = field(default_factory=SessionConfig)
    liquidity: LiquidityConfig = field(default_factory=LiquidityConfig)
    signals: SignalConfig = field(default_factory=SignalConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    gate: GateConfig = field(default_factory=GateConfig)


@dataclass(frozen=True)
class EnvSettings:
    upstox_api_key: str = ""
    upstox_api_secret: str = ""
    upstox_redirect_uri: str = "http://127.0.0.1:8000/callback"
    upstox_access_token: str = ""
    upstox_sandbox_access_token: str = ""
    allow_live_trading: bool = False
    paper_db_path: str = "data/paper_trades.db"


def _build_section(cls: type[Any], raw: dict[str, Any] | None) -> Any:
    if not raw:
        return cls()
    valid = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
    return cls(**valid)


def load_config(path: str | Path) -> AppConfig:
    """Load an AppConfig from a YAML file."""
    cfg_path = Path(path)
    if not cfg_path.exists():
        raise FileNotFoundError(f"Strategy config not found: {cfg_path}")

    with cfg_path.open("r", encoding="utf-8") as handle:
        raw = yaml.safe_load(handle) or {}

    return AppConfig(
        underlying=_build_section(UnderlyingConfig, raw.get("underlying")),
        session=_build_section(SessionConfig, raw.get("session")),
        liquidity=_build_section(LiquidityConfig, raw.get("liquidity")),
        signals=_build_section(SignalConfig, raw.get("signals")),
        risk=_build_section(RiskConfig, raw.get("risk")),
        gate=_build_section(GateConfig, raw.get("gate")),
    )


def load_env_settings(env_file: str | Path | None = None) -> EnvSettings:
    """Load Upstox credentials and runtime paths from environment variables."""
    if env_file is not None:
        load_dotenv(dotenv_path=env_file, override=False)
    else:
        load_dotenv(override=False)

    return EnvSettings(
        upstox_api_key=os.getenv("UPSTOX_API_KEY", "").strip(),
        upstox_api_secret=os.getenv("UPSTOX_API_SECRET", "").strip(),
        upstox_redirect_uri=os.getenv("UPSTOX_REDIRECT_URI", "http://127.0.0.1:8000/callback").strip(),
        upstox_access_token=os.getenv("UPSTOX_ACCESS_TOKEN", "").strip(),
        upstox_sandbox_access_token=os.getenv("UPSTOX_SANDBOX_ACCESS_TOKEN", "").strip(),
        allow_live_trading=os.getenv("ALLOW_LIVE_TRADING", "false").strip().lower() == "true",
        paper_db_path=os.getenv("PAPER_DB_PATH", "data/paper_trades.db").strip() or "data/paper_trades.db",
    )
