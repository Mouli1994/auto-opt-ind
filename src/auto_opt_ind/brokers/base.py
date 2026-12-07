"""Abstract broker interface shared across paper, sandbox, and live modes."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime

from auto_opt_ind.models import (
    AccountSummary,
    OptionChainSnapshot,
    OrderFill,
    StrategyPosition,
    TradeSignal,
)


class BrokerAdapter(ABC):
    """Unified execution and position-tracking contract."""

    @abstractmethod
    def execute_signal(self, signal: TradeSignal) -> tuple[StrategyPosition, list[OrderFill]]:
        """Execute all legs of a TradeSignal and return the opened StrategyPosition and fills."""

    @abstractmethod
    def mark_to_market(self, chain: OptionChainSnapshot) -> None:
        """Update open leg prices and peak PnL using the latest option chain snapshot."""

    @abstractmethod
    def close_strategy(
        self,
        strategy_id: str,
        chain: OptionChainSnapshot,
        reason: str,
        timestamp: datetime | None = None,
    ) -> tuple[StrategyPosition, list[OrderFill]]:
        """Close all legs of an open strategy position and record realized PnL."""

    @abstractmethod
    def get_open_positions(self) -> list[StrategyPosition]:
        """Return currently open strategy positions."""

    @abstractmethod
    def get_account_summary(self) -> AccountSummary:
        """Return current capital, realized/unrealized PnL, and trade counts."""
