"""Base interfaces for qualitative signal gating."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from auto_opt_ind.models import OptionChainSnapshot, TradeSignal


@dataclass(frozen=True)
class GateContext:
    """Context passed to a qualitative gate before executing a quantitative signal."""

    signal: TradeSignal
    chain: OptionChainSnapshot
    headlines: tuple[str, ...] = ()


@dataclass(frozen=True)
class GateDecision:
    """Result of evaluating a quantitative signal through a qualitative gate."""

    allow: bool
    confidence: float
    reason: str
    raw_scores: dict[str, Any] = field(default_factory=dict)


class SignalGate(ABC):
    """Optional qualitative filter placed between quantitative rules and broker execution."""

    @abstractmethod
    def evaluate(self, context: GateContext) -> GateDecision:
        """Return whether the trade signal should proceed to order execution."""


class PassThroughGate(SignalGate):
    """Default Phase 1 gate: approves all quantitative signals with zero overhead."""

    def evaluate(self, context: GateContext) -> GateDecision:
        return GateDecision(
            allow=True,
            confidence=1.0,
            reason="Quantitative-only mode (passthrough gate).",
        )
