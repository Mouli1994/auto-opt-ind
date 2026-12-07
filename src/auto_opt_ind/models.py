"""Core domain models for options data, signals, orders, and paper positions."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Any


class OptionType(str, Enum):
    CE = "CE"
    PE = "PE"


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class OrderStatus(str, Enum):
    PENDING = "PENDING"
    FILLED = "FILLED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"


class MarketBias(str, Enum):
    BULLISH = "BULLISH"
    BEARISH = "BEARISH"
    NEUTRAL = "NEUTRAL"


@dataclass(frozen=True)
class OptionGreeks:
    """Option Greeks and implied volatility from Upstox or model estimates."""

    iv: float = 0.0
    delta: float = 0.0
    theta: float = 0.0
    gamma: float = 0.0
    vega: float = 0.0


@dataclass(frozen=True)
class OptionQuote:
    """Single option contract quote (CE or PE) at a specific strike."""

    instrument_key: str
    trading_symbol: str
    strike_price: float
    option_type: OptionType
    expiry_date: date
    ltp: float
    bid_price: float = 0.0
    ask_price: float = 0.0
    volume: int = 0
    oi: int = 0
    prev_oi: int = 0
    lot_size: int = 75
    greeks: OptionGreeks = field(default_factory=OptionGreeks)

    @property
    def bid_ask_spread_pct(self) -> float | None:
        """Return bid-ask spread as a percentage of mid price, if both quotes exist."""
        if self.bid_price <= 0 or self.ask_price <= 0 or self.ask_price < self.bid_price:
            return None
        mid = (self.bid_price + self.ask_price) / 2.0
        if mid <= 0:
            return None
        return ((self.ask_price - self.bid_price) / mid) * 100.0

    def executable_price(self, side: Side) -> float:
        """Return best available executable quote for a given order side."""
        if side == Side.BUY and self.ask_price > 0:
            return self.ask_price
        if side == Side.SELL and self.bid_price > 0:
            return self.bid_price
        return self.ltp


@dataclass(frozen=True)
class OptionStrikeRow:
    """Paired Call and Put quotes at a single strike price."""

    strike_price: float
    call: OptionQuote | None = None
    put: OptionQuote | None = None


@dataclass(frozen=True)
class OptionChainSnapshot:
    """Point-in-time option chain snapshot for an underlying and expiry."""

    underlying_key: str
    underlying_symbol: str
    spot_price: float
    expiry_date: date
    timestamp: datetime
    strikes: tuple[OptionStrikeRow, ...]

    @property
    def total_call_oi(self) -> int:
        return sum(row.call.oi for row in self.strikes if row.call is not None)

    @property
    def total_put_oi(self) -> int:
        return sum(row.put.oi for row in self.strikes if row.put is not None)

    @property
    def pcr_oi(self) -> float:
        """Put-Call Ratio by Open Interest."""
        call_oi = self.total_call_oi
        if call_oi <= 0:
            return 1.0
        return self.total_put_oi / call_oi

    @property
    def atm_strike(self) -> float | None:
        """Return the strike closest to the current spot price."""
        if not self.strikes:
            return None
        closest = min(self.strikes, key=lambda r: abs(r.strike_price - self.spot_price))
        return closest.strike_price

    @property
    def atm_iv(self) -> float | None:
        """Return average CE/PE implied volatility at the ATM strike."""
        atm = self.atm_strike
        if atm is None:
            return None
        for row in self.strikes:
            if row.strike_price == atm:
                ivs = []
                if row.call and row.call.greeks.iv > 0:
                    ivs.append(row.call.greeks.iv)
                if row.put and row.put.greeks.iv > 0:
                    ivs.append(row.put.greeks.iv)
                return sum(ivs) / len(ivs) if ivs else None
        return None

    def find_quote(self, instrument_key: str) -> OptionQuote | None:
        """Locate an OptionQuote in this snapshot by its instrument key."""
        for row in self.strikes:
            if row.call and row.call.instrument_key == instrument_key:
                return row.call
            if row.put and row.put.instrument_key == instrument_key:
                return row.put
        return None

    def all_quotes(self, option_type: OptionType | None = None) -> list[OptionQuote]:
        """Flatten all CE and/or PE quotes sorted by strike."""
        quotes: list[OptionQuote] = []
        for row in sorted(self.strikes, key=lambda r: r.strike_price):
            if row.call and option_type in (None, OptionType.CE):
                quotes.append(row.call)
            if row.put and option_type in (None, OptionType.PE):
                quotes.append(row.put)
        return quotes


@dataclass(frozen=True)
class LegSpec:
    """A single option leg within a trade signal."""

    quote: OptionQuote
    side: Side
    lots: int
    role: str = ""

    @property
    def quantity(self) -> int:
        return self.lots * self.quote.lot_size


@dataclass(frozen=True)
class TradeSignal:
    """Actionable multi-leg or single-leg options signal produced by rules."""

    strategy_name: str
    bias: MarketBias
    expiry_date: date
    legs: tuple[LegSpec, ...]
    reason: str
    timestamp: datetime
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def net_premium_per_unit(self) -> float:
        """Positive = net credit, negative = net debit (per 1 unit of underlying)."""
        net = 0.0
        for leg in self.legs:
            px = leg.quote.executable_price(leg.side)
            net += px if leg.side == Side.SELL else -px
        return net


@dataclass(frozen=True)
class OrderRequest:
    """Broker-agnostic order request."""

    instrument_key: str
    trading_symbol: str
    side: Side
    quantity: int
    strategy_id: str
    reference_price: float
    bid_price: float = 0.0
    ask_price: float = 0.0
    order_type: str = "MARKET"
    product: str = "I"
    tag: str = ""


@dataclass(frozen=True)
class OrderFill:
    """Execution confirmation for an order."""

    order_id: str
    instrument_key: str
    trading_symbol: str
    side: Side
    quantity: int
    fill_price: float
    charges: float
    status: OrderStatus
    timestamp: datetime
    strategy_id: str
    message: str = ""


@dataclass
class OpenLegPosition:
    """Tracked leg inside an open strategy position."""

    instrument_key: str
    trading_symbol: str
    option_type: OptionType
    strike_price: float
    expiry_date: date
    side: Side
    quantity: int
    entry_price: float
    current_price: float
    entry_charges: float = 0.0

    @property
    def signed_quantity(self) -> int:
        return self.quantity if self.side == Side.BUY else -self.quantity

    @property
    def unrealized_pnl(self) -> float:
        return (self.current_price - self.entry_price) * self.signed_quantity


@dataclass
class StrategyPosition:
    """Composite single- or multi-leg strategy position tracked for risk exits."""

    strategy_id: str
    strategy_name: str
    expiry_date: date
    opened_at: datetime
    legs: list[OpenLegPosition]
    capital_at_risk: float
    peak_pnl: float = 0.0
    status: str = "OPEN"
    closed_at: datetime | None = None
    close_reason: str = ""
    realized_pnl: float = 0.0
    total_charges: float = 0.0

    @property
    def unrealized_pnl(self) -> float:
        return sum(leg.unrealized_pnl for leg in self.legs)

    @property
    def net_unrealized_pnl(self) -> float:
        return self.unrealized_pnl - self.total_charges


@dataclass(frozen=True)
class AccountSummary:
    """Broker portfolio/account snapshot."""

    initial_capital: float
    available_cash: float
    realized_pnl: float
    unrealized_pnl: float
    total_charges: float
    open_positions_count: int
    trades_today: int

    @property
    def equity(self) -> float:
        return self.initial_capital + self.realized_pnl + self.unrealized_pnl - self.total_charges
