from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import time
from decimal import Decimal
from pathlib import Path
from typing import Dict

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_ENV_PATH = BASE_DIR / ".env"


def load_env_file(env_path: Path = DEFAULT_ENV_PATH) -> None:
    """Loads key=value pairs from .env without overriding already-set env vars."""
    if not env_path.exists():
        raise FileNotFoundError(f".env file not found at: {env_path}")

    try:
        from dotenv import load_dotenv  # type: ignore

        load_dotenv(dotenv_path=env_path, override=False)
        return
    except ImportError:
        pass

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def redact_secret(value: str | None) -> str:
    """Safe representation for logs — never prints raw tokens or secrets."""
    if not value:
        return "<missing>"
    if len(value) <= 6:
        return "***"
    return f"{value[:2]}***{value[-2:]}"


@dataclass(frozen=True)
class UpstoxEnvConfig:
    trading_env: str          # "sandbox" or "live"
    is_sandbox: bool
    access_token: str
    api_key: str
    api_secret: str
    redirect_uri: str = ""

    def safe_summary(self) -> str:
        return (
            f"env={self.trading_env} sandbox={self.is_sandbox} "
            f"api_key={redact_secret(self.api_key)} "
            f"token={redact_secret(self.access_token)} "
            f"redirect_uri={self.redirect_uri or '<unset>'}"
        )


def load_upstox_config(
    env_override: str | None = None,
    env_path: Path = DEFAULT_ENV_PATH,
) -> UpstoxEnvConfig:
    """Strictly loads sandbox or live Upstox credentials from .env with zero fallback."""
    load_env_file(env_path)

    mode = (env_override or os.getenv("TRADING_ENV", "")).strip().lower()
    if mode not in {"sandbox", "live"}:
        raise ValueError(
            "Pass --env sandbox|live or set TRADING_ENV=sandbox|live in .env "
            f"(got {mode!r}). Cross-environment fallback is disabled."
        )

    redirect_uri = os.getenv("UPSTOX_REDIRECT_URI", "http://127.0.0.1:8000/callback").strip()

    if mode == "sandbox":
        api_key = os.getenv("UPSTOX_SANDBOX_API_KEY", "").strip()
        api_secret = os.getenv("UPSTOX_SANDBOX_API_SECRET", "").strip()
        token = os.getenv("UPSTOX_SANDBOX_ACCESS_TOKEN", "").strip()
        if not token:
            raise ValueError("Missing UPSTOX_SANDBOX_ACCESS_TOKEN in .env.")
        return UpstoxEnvConfig("sandbox", True, token, api_key, api_secret, redirect_uri)

    api_key = os.getenv("UPSTOX_LIVE_API_KEY", "").strip()
    api_secret = os.getenv("UPSTOX_LIVE_API_SECRET", "").strip()
    token = os.getenv("UPSTOX_LIVE_ACCESS_TOKEN", "").strip()
    if not token:
        raise ValueError("Missing UPSTOX_LIVE_ACCESS_TOKEN in .env.")
    return UpstoxEnvConfig("live", False, token, api_key, api_secret, redirect_uri)


@dataclass(frozen=True)
class StrategyConfig:
    # Account & Risk
    total_capital: float = 100_000.0
    max_daily_loss_pct: float = 0.015            # 1.5% daily loss cap
    max_trades_per_day: int = 5
    entry_cooldown_minutes: int = 15             # 15-min entry cooldown (still log opportunities)
    lot_size: int = 65                           # 1 lot NIFTY 50 options
    product_type: str = "I"                      # Intraday
    order_type: str = "LIMIT"                    # Configurable later

    # Session Window (IST)
    market_open: time = time(9, 15)
    entry_start: time = time(9, 45)              # No entries before 09:45
    entry_end: time = time(15, 0)                # No fresh entries post 15:00
    square_off_time: time = time(15, 14)         # Mandatory square-off at 15:14
    market_close: time = time(15, 30)

    # Option Contract Filters
    strike_step: int = 50
    option_ltp_min: Decimal = Decimal("140.00")
    option_ltp_max: Decimal = Decimal("190.00")
    tick_size: Decimal = Decimal("0.05")

    # Option SL / Targets / Trailing Ladder
    initial_sl_pct: Decimal = Decimal("0.08")                # 8% below entry (100 -> 92.00)
    t1_pct: Decimal = Decimal("0.10")                        # +10% (110.00)
    t2_pct: Decimal = Decimal("0.20")                        # +20% (120.00)
    t3_pct: Decimal = Decimal("0.30")                        # +30% (130.00)
    pre_t1_trigger_pct: Decimal = Decimal("0.08")            # +8% above entry (108.00)
    t3_modify_below_pct: Decimal = Decimal("0.02")           # 2% below T3 (127.40)
    t3_extension_above_ltp_pct: Decimal = Decimal("0.50")    # New T3 = +50% of LTP (191.10)
    trail_below_peak_pct: Decimal = Decimal("0.08")          # 8% below peak LTP
    trail_step_points: Decimal = Decimal("5.00")             # Min 5-point move before modifying SL

    # Spot Technical Parameters
    fast_ema_period: int = 9
    slow_ema_period: int = 21
    sma_fallback_period: int = 20
    ema_proximity_pct: float = 0.0015                        # 0.15% of NIFTY spot price
    ema_momentum_body_mult: float = 1.4                      # Body >= 1.4x recent avg body
    ema_avg_body_lookback: int = 10

    # S/R Formation, Session Anchor & Confirmation
    sr_breakout_only_entries: bool = True                    # Enter only on S/R breakout/breakdown
    sr_cluster_tolerance_pct: float = 0.0012                 # ~30 pts clustering around NIFTY 25,800
    sr_break_buffer_bps: float = 8.0                         # ~20 pts breakout/breakdown buffer
    sr_break_buffer_bps: float = 8.0                         # Fallback pct if price is near zero
    level_flip_cooldown_minutes: int = 30                    # Per-level flip cooldown (still log)
    sr_1d_weak_resistance_max_count: int = 1                 # If fewer than this many strong 1d res, use 1w
    sr_min_touches: Dict[str, int] = field(
        default_factory=lambda: {
            "1w": 2,
            "1d": 5,
            "1h": 3,
            "15m": 2,
            "5m": 2,
            "1m": 2,
        }
    )
    htf_obstacle_pct: float = 0.0015
    require_htf_clear: bool = False

    # RSI (Informational Only)
    rsi_period: int = 14
    rsi_support_zone: tuple[float, float] = (14.0, 25.0)
    rsi_resistance_zone: tuple[float, float] = (70.0, 80.0)
    rsi_sharp_move_delta: float = 5.0

    # Data Safety
    max_stale_seconds: int = 120