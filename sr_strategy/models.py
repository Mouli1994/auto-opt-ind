from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP
from enum import Enum
from typing import Dict, List, Optional

TICK_DEFAULT = Decimal("0.05")


def to_decimal(value: float | int | str | Decimal) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def tick_floor(value: float | int | str | Decimal, tick: Decimal = TICK_DEFAULT) -> Decimal:
    d = to_decimal(value)
    return ((d / tick).to_integral_value(rounding=ROUND_FLOOR) * tick).quantize(tick)


def tick_round(value: float | int | str | Decimal, tick: Decimal = TICK_DEFAULT) -> Decimal:
    d = to_decimal(value)
    return ((d / tick).to_integral_value(rounding=ROUND_HALF_UP) * tick).quantize(tick)


class Timeframe(str, Enum):
    M1 = "1m"
    M5 = "5m"
    M15 = "15m"
    H1 = "1h"
    D1 = "1d"
    W1 = "1w"


TF_PRIORITY: Dict[Timeframe, int] = {
    Timeframe.W1: 6,
    Timeframe.D1: 5,
    Timeframe.H1: 4,
    Timeframe.M15: 3,
    Timeframe.M5: 2,
    Timeframe.M1: 1,
}


class LevelSide(str, Enum):
    SUPPORT = "SUPPORT"
    RESISTANCE = "RESISTANCE"


class OptionSide(str, Enum):
    CE = "CE"
    PE = "PE"


class TrailStage(str, Enum):
    INITIAL = "INITIAL"
    PRE_T1_TRAIL = "PRE_T1_TRAIL"
    POST_T3_EXTENDED_TRAIL = "POST_T3_EXTENDED_TRAIL"


@dataclass(frozen=True)
class Candle:
    symbol: str
    timeframe: Timeframe
    open: float
    high: float
    low: float
    close: float
    volume: float
    timestamp: datetime

    @property
    def body(self) -> float:
        return abs(self.close - self.open)

    @property
    def is_bullish(self) -> bool:
        return self.close > self.open

    @property
    def is_bearish(self) -> bool:
        return self.close < self.open


@dataclass
class SRLevel:
    timeframe: Timeframe
    price: float
    side: LevelSide
    touches: int
    last_touch_ts: datetime
    flipped_from: Optional[LevelSide] = None
    flipped_at: Optional[datetime] = None
    source_tag: str = "PRICE_ACTION"

    @property
    def priority(self) -> int:
        return TF_PRIORITY[self.timeframe]


@dataclass(frozen=True)
class RSIInfo:
    value: float
    delta: float
    zone: str          # "OVERSOLD_SUPPORT", "OVERBOUGHT_RESISTANCE", "NEUTRAL"
    note_level: str    # "MEDIUM" (sharp move in zone) or "INFO"


@dataclass(frozen=True)
class SpotSignal:
    direction: OptionSide          # CE (bullish) or PE (bearish)
    spot_price: float
    timestamp: datetime
    trigger_source: str            # "SR_BREAKOUT_1d", "SR_BREAKDOWN_1w", etc.
    ema_near: bool
    htf_summary: str
    rsi_info: Optional[RSIInfo]
    reasons: List[str] = field(default_factory=list)
    suppressed_by: Optional[str] = None


@dataclass(frozen=True)
class OpportunityLog:
    timestamp: datetime
    direction: OptionSide
    spot_price: float
    trigger_source: str
    status: str                    # "ACTIVE", "COOLDOWN_ENTRY", "COOLDOWN_LEVEL_FLIP", "BLOCKED_SESSION"
    reasons: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class OptionContract:
    instrument_key: str
    trading_symbol: str
    expiry: date
    strike: int
    option_side: OptionSide
    ltp: Decimal
    lot_size: int = 65


@dataclass(frozen=True)
class OrderIntent:
    action: str                     # "ENTRY", "MODIFY_SL", "MODIFY_TARGET", "EXIT"
    instrument_key: str
    trading_symbol: str
    transaction_type: str           # "BUY" or "SELL"
    quantity: int
    order_type: str                 # "LIMIT", "SL", "MARKET"
    product: str                    # "I"
    price: Decimal
    trigger_price: Decimal = Decimal("0.00")
    order_role: str = "ENTRY"       # "ENTRY", "STOP_LOSS", "TARGET_3", "EXIT"
    reason: str = ""
    timestamp: Optional[datetime] = None