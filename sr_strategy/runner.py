from __future__ import annotations

import argparse
from datetime import date, datetime
from decimal import Decimal
from typing import Iterable, List, Optional
from zoneinfo import ZoneInfo

from .broker_adapter import BrokerAdapter, ReplayAdapter, UpstoxBrokerAdapter
from .config import StrategyConfig, load_upstox_config
from .indicators import SpotSignalEngine
from .models import Candle, OptionContract, OptionSide, OrderIntent
from .option_selector import OptionSelector
from .position_manager import PositionManager, SessionGuard

IST = ZoneInfo("Asia/Kolkata")


class SRStrategyRunner:
    def __init__(self, cfg: StrategyConfig, adapter: BrokerAdapter) -> None:
        self.cfg = cfg
        self.adapter = adapter
        self.signal_engine = SpotSignalEngine(cfg)
        self.selector = OptionSelector(cfg)
        self.guard = SessionGuard(cfg)
        self.positions = PositionManager(cfg)

    def _emit(self, intents: List[OrderIntent]) -> None:
        for intent in intents:
            self.adapter.submit(intent)

    def on_spot_candle(
        self,
        candle: Candle,
        option_chain: Optional[Iterable[OptionContract]] = None,
    ) -> Optional[str]:
        signal = self.signal_engine.on_spot_candle(candle)
        if signal is None:
            return None
        if self.positions.active is not None:
            return f"Ignored signal ({signal.trigger_source}): position already open"

        allowed, reason = self.guard.can_enter(candle.timestamp)
        if not allowed:
            return f"Blocked entry: {reason}"

        if option_chain is None:
            return f"Signal {signal.direction.value} ({signal.trigger_source}) — awaiting option chain"

        trade_date = candle.timestamp.astimezone(IST).date() if candle.timestamp.tzinfo else candle.timestamp.date()
        contract, msg = self.selector.select_contract(
            spot_price=signal.spot_price,
            option_side=signal.direction,
            trade_date=trade_date,
            option_chain=option_chain,
        )
        if contract is None:
            return f"Option filter skip: {msg}"

        intents = self.positions.open_position(contract, contract.ltp, candle.timestamp)
        self.guard.record_entry(candle.timestamp)
        self._emit(intents)
        return f"Entered {contract.trading_symbol} | {signal.trigger_source} | {' ; '.join(signal.reasons)}"

    def on_option_ltp(self, ltp: float | Decimal, ts: datetime) -> None:
        intents, _ = self.positions.on_option_ltp(ltp, ts, self.guard)
        self._emit(intents)


def run_selftest() -> None:
    cfg = StrategyConfig()
    adapter = ReplayAdapter()
    runner = SRStrategyRunner(cfg, adapter)

    # 1. Verify exact 100 -> 108 -> 127.40 -> 131 (no mod) -> 132.40 (mod) -> 191.10 ladder
    c = OptionContract("NSE_FO|TEST", "NIFTY_TEST_CE", date(2026, 12, 31), 24500, OptionSide.CE, Decimal("100.00"))
    ts = datetime(2026, 12, 17, 10, 0, tzinfo=IST)
    runner._emit(runner.positions.open_position(c, Decimal("100.00"), ts))
    runner.guard.record_entry(ts)

    for px in ("107.95", "108.00", "110.00", "120.00", "127.40", "131.00", "132.40", "191.10"):
        runner.on_option_ltp(Decimal(px), ts)

    actions = [(i.action, str(i.price)) for i in adapter.history]
    assert ("MODIFY_SL", "99.35") in actions, f"Expected 99.35 SL at 108.00, got {actions}"
    assert ("MODIFY_TARGET", "191.10") in actions, f"Expected T3->191.10 at 127.40, got {actions}"
    assert ("MODIFY_SL", "117.20") in actions, f"Expected SL->117.20 at 127.40, got {actions}"
    assert ("MODIFY_SL", "121.80") in actions, f"Expected SL->121.80 at 132.40 (+5pt step), got {actions}"
    # Confirm 131.00 did NOT emit a modify SL
    sl_mods = [p for a, p in actions if a == "MODIFY_SL"]
    assert sl_mods == ["99.35", "117.20", "121.80"], f"Unexpected SL modifications: {sl_mods}"

    # 2. Verify session window cutoffs
    g = SessionGuard(cfg)
    assert not g.can_enter(datetime(2026, 12, 17, 9, 44, tzinfo=IST))[0]
    assert g.can_enter(datetime(2026, 12, 17, 9, 45, tzinfo=IST))[0]
    assert g.can_enter(datetime(2026, 12, 17, 15, 0, tzinfo=IST))[0]
    assert not g.can_enter(datetime(2026, 12, 17, 15, 1, tzinfo=IST))[0]
    assert g.must_square_off(datetime(2026, 12, 17, 15, 14, tzinfo=IST))[0]

    # 3. Verify expiry-day rollover & 140–190 LTP filter
    sel = OptionSelector(cfg)
    today = date(2026, 12, 17)
    chain = [
        OptionContract("K1", "EXP_TODAY", today, 24500, OptionSide.CE, Decimal("160.00")),
        OptionContract("K2", "NEXT_WEEK_OK", date(2026, 12, 24), 24500, OptionSide.CE, Decimal("165.00")),
        OptionContract("K3", "NEXT_WEEK_HIGH", date(2026, 12, 24), 24550, OptionSide.CE, Decimal("210.00")),
    ]
    picked, note = sel.select_contract(24510.0, OptionSide.CE, today, chain)
    assert picked is not None and picked.trading_symbol == "NEXT_WEEK_OK", note

    print("\nALL SELFTESTS PASSED.")


def main() -> None:
    parser = argparse.ArgumentParser(description="NIFTY 50 S/R + EMA technical strategy runner")
    parser.add_argument("--selftest", action="store_true", help="Run rulebook self-tests without broker calls")
    parser.add_argument("--env", choices=["sandbox", "live"], help="Override TRADING_ENV from .env")
    args = parser.parse_args()

    if args.selftest:
        run_selftest()
        return

    env_cfg = load_upstox_config(env_override=args.env)
    print(f"Loaded Upstox config: {env_cfg.safe_summary()}")
    cfg = StrategyConfig()
    adapter = UpstoxBrokerAdapter(env_cfg)
    _runner = SRStrategyRunner(cfg, adapter)
    print("Runner initialized. Feed spot candles via _runner.on_spot_candle(...) and option ticks via _runner.on_option_ltp(...).")


if __name__ == "__main__":
    main()