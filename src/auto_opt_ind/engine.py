"""Core orchestration loop connecting data feed, quantitative rules, gate, and broker."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from zoneinfo import ZoneInfo

from auto_opt_ind.brokers.base import BrokerAdapter
from auto_opt_ind.config import AppConfig
from auto_opt_ind.data.base import MarketDataProvider
from auto_opt_ind.gates.base import GateContext, GateDecision, PassThroughGate, SignalGate
from auto_opt_ind.models import AccountSummary, OrderFill, StrategyPosition
from auto_opt_ind.rules.engine import QuantitativeRuleEngine

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CycleReport:
    """Summary of one evaluation cycle of the trading engine."""

    timestamp: datetime
    expiry_date: date
    spot_price: float
    pcr_oi: float
    atm_iv: float | None
    closed_positions: list[StrategyPosition] = field(default_factory=list)
    opened_position: StrategyPosition | None = None
    fills: list[OrderFill] = field(default_factory=list)
    entry_status: str = ""
    gate_decision: GateDecision | None = None
    account: AccountSummary | None = None


class TradingEngine:
    """Runs single or continuous paper-trading cycles."""

    def __init__(
        self,
        config: AppConfig,
        data_provider: MarketDataProvider,
        broker: BrokerAdapter,
        rule_engine: QuantitativeRuleEngine | None = None,
        gate: SignalGate | None = None,
    ) -> None:
        self.config = config
        self.data_provider = data_provider
        self.broker = broker
        self.rule_engine = rule_engine or QuantitativeRuleEngine(config)
        self.gate = gate or PassThroughGate()
        self._tz = ZoneInfo(config.session.timezone)

    def select_target_expiry(self, as_of_date: date | None = None) -> date:
        """Select nearest expiry inside configured [min_dte, max_dte] window."""
        today = as_of_date or datetime.now(self._tz).date()
        expiries = self.data_provider.list_expiries(self.config.underlying.instrument_key)
        if not expiries:
            raise RuntimeError(
                f"No option expiries returned for {self.config.underlying.instrument_key}."
            )

        min_dte = self.config.liquidity.min_dte
        max_dte = self.config.liquidity.max_dte
        in_window = [exp for exp in expiries if min_dte <= (exp - today).days <= max_dte]
        if in_window:
            return in_window[0]

        upcoming = [exp for exp in expiries if (exp - today).days >= min_dte]
        if upcoming:
            return upcoming[0]
        return expiries[-1]

    def run_cycle(
        self,
        expiry_date: date | None = None,
        headlines: tuple[str, ...] = (),
    ) -> CycleReport:
        """Execute one data -> MTM -> exit rules -> entry rules -> gate -> broker pass."""
        target_expiry = expiry_date or self.select_target_expiry()
        chain = self.data_provider.get_option_chain(
            self.config.underlying.instrument_key,
            target_expiry,
        )

        self.broker.mark_to_market(chain)

        closed_positions: list[StrategyPosition] = []
        all_fills: list[OrderFill] = []
        account = self.broker.get_account_summary()

        for position in self.broker.get_open_positions():
            exit_decision = self.rule_engine.evaluate_exit(
                position=position,
                now=chain.timestamp,
                account=account,
            )
            if exit_decision.should_exit:
                closed_pos, exit_fills = self.broker.close_strategy(
                    strategy_id=position.strategy_id,
                    chain=chain,
                    reason=exit_decision.reason,
                    timestamp=chain.timestamp,
                )
                closed_positions.append(closed_pos)
                all_fills.extend(exit_fills)
                account = self.broker.get_account_summary()
                logger.info(
                    "Closed %s (%s): Net PnL=%.2f",
                    closed_pos.strategy_id,
                    exit_decision.reason,
                    closed_pos.realized_pnl - closed_pos.total_charges,
                )

        entry_eval = self.rule_engine.evaluate_entry(chain=chain, account=account)
        opened_position: StrategyPosition | None = None
        gate_decision: GateDecision | None = None

        if not entry_eval.allowed or entry_eval.signal is None:
            entry_status = "; ".join(entry_eval.reasons)
        else:
            gate_decision = self.gate.evaluate(
                GateContext(signal=entry_eval.signal, chain=chain, headlines=headlines)
            )
            if not gate_decision.allow:
                entry_status = f"Blocked by gate: {gate_decision.reason}"
            else:
                opened_position, entry_fills = self.broker.execute_signal(entry_eval.signal)
                all_fills.extend(entry_fills)
                entry_status = (
                    f"Opened {opened_position.strategy_name} ({opened_position.strategy_id}): "
                    f"{entry_eval.signal.reason}"
                )
                logger.info(entry_status)

        final_account = self.broker.get_account_summary()
        return CycleReport(
            timestamp=chain.timestamp,
            expiry_date=target_expiry,
            spot_price=chain.spot_price,
            pcr_oi=chain.pcr_oi,
            atm_iv=chain.atm_iv,
            closed_positions=closed_positions,
            opened_position=opened_position,
            fills=all_fills,
            entry_status=entry_status,
            gate_decision=gate_decision,
            account=final_account,
        )

    def run_loop(
        self,
        cycles: int = 1,
        interval_seconds: float = 15.0,
        expiry_date: date | None = None,
    ) -> list[CycleReport]:
        """Run N evaluation cycles separated by interval_seconds."""
        reports: list[CycleReport] = []
        for idx in range(cycles):
            report = self.run_cycle(expiry_date=expiry_date)
            reports.append(report)
            if idx < cycles - 1 and interval_seconds > 0:
                time.sleep(interval_seconds)
        return reports
