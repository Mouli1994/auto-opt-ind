from __future__ import annotations

from datetime import date
from typing import Iterable, Optional

from .config import StrategyConfig
from .models import OptionContract, OptionSide


class OptionSelector:
    def __init__(self, cfg: StrategyConfig) -> None:
        self.cfg = cfg

    def atm_strike(self, spot_price: float) -> int:
        step = self.cfg.strike_step
        return int(round(spot_price / step) * step)

    def select_expiry(self, available_expiries: Iterable[date], trade_date: date) -> Optional[date]:
        """Nearest weekly expiry; on expiry day itself, move to the next expiry."""
        future = sorted({d for d in available_expiries if d > trade_date})
        return future[0] if future else None

    def select_contract(
        self,
        spot_price: float,
        option_side: OptionSide,
        trade_date: date,
        option_chain: Iterable[OptionContract],
    ) -> tuple[Optional[OptionContract], str]:
        chain = list(option_chain)
        if not chain:
            return None, "Empty option chain"

        target_expiry = self.select_expiry((c.expiry for c in chain), trade_date)
        if target_expiry is None:
            return None, f"No expiry strictly after {trade_date}"

        atm = self.atm_strike(spot_price)
        matches = [
            c
            for c in chain
            if c.expiry == target_expiry
            and c.option_side == option_side
            and c.strike == atm
        ]
        if not matches:
            return None, f"ATM contract not found: {target_expiry} {atm} {option_side.value}"

        contract = matches[0]
        if not (self.cfg.option_ltp_min <= contract.ltp <= self.cfg.option_ltp_max):
            return (
                None,
                f"Rejected {contract.trading_symbol}: LTP {contract.ltp} outside "
                f"[{self.cfg.option_ltp_min}, {self.cfg.option_ltp_max}]",
            )

        return contract, f"Selected {contract.trading_symbol} @ {contract.ltp}"