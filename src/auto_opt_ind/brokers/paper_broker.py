"""Local paper-trading simulator with bid/ask fills, slippage, and F&O charges."""

from __future__ import annotations

import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from auto_opt_ind.brokers.base import BrokerAdapter
from auto_opt_ind.brokers.storage import PaperLedgerStore
from auto_opt_ind.config import RiskConfig
from auto_opt_ind.models import (
    AccountSummary,
    LegSpec,
    OpenLegPosition,
    OptionChainSnapshot,
    OrderFill,
    OrderStatus,
    Side,
    StrategyPosition,
    TradeSignal,
)

IST = ZoneInfo("Asia/Kolkata")


class PaperBroker(BrokerAdapter):
    """Simulates realistic option fills and tracks MTM/PnL locally in SQLite."""

    def __init__(self, risk_config: RiskConfig, store: PaperLedgerStore) -> None:
        self.risk = risk_config
        self.store = store

    def _simulate_fill_price(
        self,
        base_price: float,
        side: Side,
    ) -> float:
        slip = self.risk.slippage_bps / 10_000.0
        if side == Side.BUY:
            return round(base_price * (1.0 + slip), 2)
        return round(max(0.05, base_price * (1.0 - slip)), 2)

    def _estimate_charges(self, side: Side, fill_price: float, quantity: int) -> float:
        turnover = fill_price * quantity
        brokerage = self.risk.brokerage_per_order
        exchange_fee = turnover * (self.risk.exchange_txn_pct / 100.0)
        stt = turnover * (self.risk.stt_sell_pct / 100.0) if side == Side.SELL else 0.0
        gst = 0.18 * (brokerage + exchange_fee)
        return round(brokerage + exchange_fee + stt + gst, 2)

    def _estimate_capital_at_risk(self, legs: tuple[LegSpec, ...], fills: list[OrderFill]) -> float:
        """Estimate risk capital for SL/TP sizing across debit, credit, and short strategies."""
        net_debit = 0.0
        has_short = False
        short_notional = 0.0

        for leg, fill in zip(legs, fills):
            value = fill.fill_price * fill.quantity
            if leg.side == Side.BUY:
                net_debit += value
            else:
                has_short = True
                net_debit -= value
                short_notional += leg.quote.strike_price * leg.quantity

        if not has_short:
            return max(net_debit, 1.0)

        # Estimate defined-risk max width when matching CE/PE wings exist.
        calls = sorted([l for l in legs if l.quote.option_type.value == "CE"], key=lambda l: l.quote.strike_price)
        puts = sorted([l for l in legs if l.quote.option_type.value == "PE"], key=lambda l: l.quote.strike_price)
        max_width = 0.0
        if len(calls) == 2 and calls[0].side != calls[1].side:
            max_width = max(max_width, abs(calls[1].quote.strike_price - calls[0].quote.strike_price) * calls[0].quantity)
        if len(puts) == 2 and puts[0].side != puts[1].side:
            max_width = max(max_width, abs(puts[1].quote.strike_price - puts[0].quote.strike_price) * puts[0].quantity)

        if max_width > 0:
            net_credit = max(0.0, -net_debit)
            return max(max_width - net_credit, net_credit, 1.0)

        # Naked / strangle fallback: 15% of short notional as margin proxy.
        return max(short_notional * 0.15, 1.0)

    def execute_signal(self, signal: TradeSignal) -> tuple[StrategyPosition, list[OrderFill]]:
        strategy_id = f"STRAT-{uuid.uuid4().hex[:10].upper()}"
        fills: list[OrderFill] = []
        open_legs: list[OpenLegPosition] = []
        total_charges = 0.0

        for leg in signal.legs:
            exec_base = leg.quote.executable_price(leg.side)
            fill_price = self._simulate_fill_price(exec_base, leg.side)
            charges = self._estimate_charges(leg.side, fill_price, leg.quantity)
            total_charges += charges

            fill = OrderFill(
                order_id=f"PAPER-{uuid.uuid4().hex[:10].upper()}",
                instrument_key=leg.quote.instrument_key,
                trading_symbol=leg.quote.trading_symbol,
                side=leg.side,
                quantity=leg.quantity,
                fill_price=fill_price,
                charges=charges,
                status=OrderStatus.FILLED,
                timestamp=signal.timestamp,
                strategy_id=strategy_id,
                message=leg.role or "paper_entry",
            )
            fills.append(fill)
            open_legs.append(
                OpenLegPosition(
                    instrument_key=leg.quote.instrument_key,
                    trading_symbol=leg.quote.trading_symbol,
                    option_type=leg.quote.option_type,
                    strike_price=leg.quote.strike_price,
                    expiry_date=leg.quote.expiry_date,
                    side=leg.side,
                    quantity=leg.quantity,
                    entry_price=fill_price,
                    current_price=leg.quote.ltp,
                    entry_charges=charges,
                )
            )

        capital_at_risk = self._estimate_capital_at_risk(signal.legs, fills)
        position = StrategyPosition(
            strategy_id=strategy_id,
            strategy_name=signal.strategy_name,
            expiry_date=signal.expiry_date,
            opened_at=signal.timestamp,
            legs=open_legs,
            capital_at_risk=capital_at_risk,
            peak_pnl=0.0,
            status="OPEN",
            total_charges=round(total_charges, 2),
        )
        self.store.save_opened_strategy(position, fills, signal.timestamp.date())
        return position, fills

    def mark_to_market(self, chain: OptionChainSnapshot) -> None:
        for position in self.store.load_strategies(status="OPEN"):
            updated = False
            for leg in position.legs:
                quote = chain.find_quote(leg.instrument_key)
                if quote is not None:
                    leg.current_price = quote.ltp
                    updated = True
            if updated:
                net_pnl = position.net_unrealized_pnl
                if net_pnl > position.peak_pnl:
                    position.peak_pnl = round(net_pnl, 2)
                self.store.update_mtm(position)

    def close_strategy(
        self,
        strategy_id: str,
        chain: OptionChainSnapshot,
        reason: str,
        timestamp: datetime | None = None,
    ) -> tuple[StrategyPosition, list[OrderFill]]:
        open_positions = {p.strategy_id: p for p in self.store.load_strategies(status="OPEN")}
        position = open_positions.get(strategy_id)
        if position is None:
            raise KeyError(f"Open strategy not found: {strategy_id}")

        close_ts = timestamp or chain.timestamp or datetime.now(IST)
        exit_fills: list[OrderFill] = []
        exit_charges = 0.0
        gross_realized = 0.0

        for leg in position.legs:
            exit_side = Side.SELL if leg.side == Side.BUY else Side.BUY
            quote = chain.find_quote(leg.instrument_key)
            base_px = quote.executable_price(exit_side) if quote is not None else leg.current_price
            fill_price = self._simulate_fill_price(base_px, exit_side)
            charges = self._estimate_charges(exit_side, fill_price, leg.quantity)
            exit_charges += charges

            leg.current_price = fill_price
            gross_realized += (fill_price - leg.entry_price) * leg.signed_quantity

            exit_fills.append(
                OrderFill(
                    order_id=f"PAPER-{uuid.uuid4().hex[:10].upper()}",
                    instrument_key=leg.instrument_key,
                    trading_symbol=leg.trading_symbol,
                    side=exit_side,
                    quantity=leg.quantity,
                    fill_price=fill_price,
                    charges=charges,
                    status=OrderStatus.FILLED,
                    timestamp=close_ts,
                    strategy_id=strategy_id,
                    message=f"exit: {reason}",
                )
            )

        position.status = "CLOSED"
        position.closed_at = close_ts
        position.close_reason = reason
        position.realized_pnl = round(gross_realized, 2)
        position.total_charges = round(position.total_charges + exit_charges, 2)

        self.store.save_closed_strategy(position, exit_fills, round(exit_charges, 2))
        return position, exit_fills

    def get_open_positions(self) -> list[StrategyPosition]:
        return self.store.load_strategies(status="OPEN")

    def get_account_summary(self) -> AccountSummary:
        return self.store.get_account_summary()
