from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import List, Optional
from zoneinfo import ZoneInfo

from .config import StrategyConfig
from .models import OptionContract, OrderIntent, TrailStage, tick_floor, tick_round, to_decimal

IST = ZoneInfo("Asia/Kolkata")


def to_ist(ts: datetime) -> datetime:
    return ts.replace(tzinfo=IST) if ts.tzinfo is None else ts.astimezone(IST)


class SessionGuard:
    """
    Enforces 09:45–15:00 entry window, 15:14 square-off, 5 max trades,
    1.5% daily loss cap, and 15-minute entry cooldown.
    """

    def __init__(self, cfg: StrategyConfig) -> None:
        self.cfg = cfg
        self.current_day: Optional[date] = None
        self.trades_taken: int = 0
        self.realized_pnl: Decimal = Decimal("0.00")
        self.last_trade_ts: Optional[datetime] = None

    def _roll_day_if_needed(self, ts: datetime) -> None:
        d = to_ist(ts).date()
        if self.current_day != d:
            self.current_day = d
            self.trades_taken = 0
            self.realized_pnl = Decimal("0.00")
            self.last_trade_ts = None

    @property
    def max_daily_loss(self) -> Decimal:
        return to_decimal(self.cfg.total_capital) * to_decimal(self.cfg.max_daily_loss_pct)

    def _in_entry_cooldown(self, ts: datetime) -> bool:
        if self.last_trade_ts is None:
            return False
        return (to_ist(ts) - to_ist(self.last_trade_ts)) < timedelta(minutes=self.cfg.entry_cooldown_minutes)

    def can_enter(self, ts: datetime, unrealized_pnl: Decimal = Decimal("0.00")) -> tuple[bool, str]:
        self._roll_day_if_needed(ts)
        now_t = to_ist(ts).time()

        if now_t < self.cfg.entry_start:
            return False, f"Before entry window ({now_t} < {self.cfg.entry_start})"
        if now_t > self.cfg.entry_end:
            return False, f"After entry cutoff ({now_t} > {self.cfg.entry_end})"
        if self._in_entry_cooldown(ts):
            return False, f"Entry cooldown active ({self.cfg.entry_cooldown_minutes}m)"
        if self.trades_taken >= self.cfg.max_trades_per_day:
            return False, f"Max daily trades reached ({self.trades_taken}/{self.cfg.max_trades_per_day})"
        if (self.realized_pnl + unrealized_pnl) <= -self.max_daily_loss:
            return False, f"Daily loss cap hit ({self.realized_pnl + unrealized_pnl} <= -{self.max_daily_loss})"
        return True, "OK"

    def must_square_off(self, ts: datetime, unrealized_pnl: Decimal = Decimal("0.00")) -> tuple[bool, str]:
        self._roll_day_if_needed(ts)
        now_t = to_ist(ts).time()
        if now_t >= self.cfg.square_off_time:
            return True, f"Mandatory square-off ({now_t} >= {self.cfg.square_off_time})"
        if (self.realized_pnl + unrealized_pnl) <= -self.max_daily_loss:
            return True, f"Daily loss cap breached ({self.realized_pnl + unrealized_pnl})"
        return False, ""

    def record_entry(self, ts: datetime) -> None:
        self._roll_day_if_needed(ts)
        self.trades_taken += 1
        self.last_trade_ts = ts

    def record_realized_pnl(self, ts: datetime, pnl: Decimal) -> None:
        self._roll_day_if_needed(ts)
        self.realized_pnl += pnl


@dataclass
class ActivePosition:
    contract: OptionContract
    entry_price: Decimal
    entry_ts: datetime
    stop_loss: Decimal
    target_1: Decimal
    target_2: Decimal
    target_3: Decimal
    pre_t1_trigger: Decimal
    t3_modify_trigger: Decimal
    stage: TrailStage = TrailStage.INITIAL
    peak_ltp: Decimal = Decimal("0.00")
    last_sl_anchor_ltp: Decimal = Decimal("0.00")
    milestones_logged: List[str] = field(default_factory=list)


class PositionManager:
    """
    Single-position lifecycle manager for NIFTY 50 option trades (1 lot = 65 qty).
    T1/T2 are tracked as milestones; T3 is modified (NOT canceled) to +50% of LTP
    when LTP comes within 2% of T3.
    """

    def __init__(self, cfg: StrategyConfig) -> None:
        self.cfg = cfg
        self.active: Optional[ActivePosition] = None

    def open_position(self, contract: OptionContract, fill_price: Decimal, ts: datetime) -> List[OrderIntent]:
        if self.active is not None:
            raise RuntimeError("Cannot open a new position while one is already active.")

        t = self.cfg.tick_size
        entry = tick_round(fill_price, t)
        sl = tick_floor(entry * (Decimal("1") - self.cfg.initial_sl_pct), t)
        t1 = tick_round(entry * (Decimal("1") + self.cfg.t1_pct), t)
        t2 = tick_round(entry * (Decimal("1") + self.cfg.t2_pct), t)
        t3 = tick_round(entry * (Decimal("1") + self.cfg.t3_pct), t)
        pre_t1_trigger = entry * (Decimal("1") + self.cfg.pre_t1_trigger_pct)
        t3_modify_trigger = t3 * (Decimal("1") - self.cfg.t3_modify_below_pct)

        self.active = ActivePosition(
            contract=contract,
            entry_price=entry,
            entry_ts=ts,
            stop_loss=sl,
            target_1=t1,
            target_2=t2,
            target_3=t3,
            pre_t1_trigger=pre_t1_trigger,
            t3_modify_trigger=t3_modify_trigger,
            peak_ltp=entry,
            last_sl_anchor_ltp=entry,
        )

        qty = self.cfg.lot_size
        return [
            OrderIntent(
                action="ENTRY",
                instrument_key=contract.instrument_key,
                trading_symbol=contract.trading_symbol,
                transaction_type="BUY",
                quantity=qty,
                order_type=self.cfg.order_type,
                product=self.cfg.product_type,
                price=entry,
                order_role="ENTRY",
                reason=f"Entry @ {entry} | SL={sl} T1={t1} T2={t2} T3={t3}",
                timestamp=ts,
            ),
            OrderIntent(
                action="PLACE_SL",
                instrument_key=contract.instrument_key,
                trading_symbol=contract.trading_symbol,
                transaction_type="SELL",
                quantity=qty,
                order_type="SL",
                product=self.cfg.product_type,
                price=sl,
                trigger_price=sl,
                order_role="STOP_LOSS",
                reason=f"Initial SL (-8%) @ {sl}",
                timestamp=ts,
            ),
            OrderIntent(
                action="PLACE_TARGET",
                instrument_key=contract.instrument_key,
                trading_symbol=contract.trading_symbol,
                transaction_type="SELL",
                quantity=qty,
                order_type="LIMIT",
                product=self.cfg.product_type,
                price=t3,
                order_role="TARGET_3",
                reason=f"Resting T3 (+30%) @ {t3}",
                timestamp=ts,
            ),
        ]

    def unrealized_pnl(self, ltp: Decimal) -> Decimal:
        if self.active is None:
            return Decimal("0.00")
        return (to_decimal(ltp) - self.active.entry_price) * Decimal(self.cfg.lot_size)

    def _close(self, ltp: Decimal, ts: datetime, reason: str) -> tuple[List[OrderIntent], Decimal]:
        assert self.active is not None
        pos = self.active
        pnl = (ltp - pos.entry_price) * Decimal(self.cfg.lot_size)
        exit_intent = OrderIntent(
            action="EXIT",
            instrument_key=pos.contract.instrument_key,
            trading_symbol=pos.contract.trading_symbol,
            transaction_type="SELL",
            quantity=self.cfg.lot_size,
            order_type=self.cfg.order_type,
            product=self.cfg.product_type,
            price=tick_floor(ltp, self.cfg.tick_size),
            order_role="EXIT",
            reason=f"{reason} | PnL={pnl:+.2f}",
            timestamp=ts,
        )
        self.active = None
        return [exit_intent], pnl

    def on_option_ltp(
        self, ltp_raw: float | Decimal, ts: datetime, guard: SessionGuard
    ) -> tuple[List[OrderIntent], Optional[Decimal]]:
        """Processes a real-time option LTP update and emits any SL/T3/EXIT actions."""
        if self.active is None:
            return [], None

        pos = self.active
        ltp = to_decimal(ltp_raw)
        t = self.cfg.tick_size
        unr_pnl = self.unrealized_pnl(ltp)

        # 1. Mandatory square-off / daily loss cap
        force_exit, exit_reason = guard.must_square_off(ts, unr_pnl)
        if force_exit:
            intents, pnl = self._close(ltp, ts, exit_reason)
            guard.record_realized_pnl(ts, pnl)
            return intents, pnl

        # 2. Check SL hit
        if ltp <= pos.stop_loss:
            intents, pnl = self._close(pos.stop_loss, ts, f"SL hit @ {pos.stop_loss}")
            guard.record_realized_pnl(ts, pnl)
            return intents, pnl

        # 3. Check T3 hit (resting or extended T3)
        if ltp >= pos.target_3:
            intents, pnl = self._close(pos.target_3, ts, f"T3 hit @ {pos.target_3}")
            guard.record_realized_pnl(ts, pnl)
            return intents, pnl

        # Log T1/T2 milestones for single-lot tracking
        if ltp >= pos.target_1 and "T1" not in pos.milestones_logged:
            pos.milestones_logged.append("T1")
        if ltp >= pos.target_2 and "T2" not in pos.milestones_logged:
            pos.milestones_logged.append("T2")

        actions: List[OrderIntent] = []

        # 4. When LTP reaches within 2% of T3 (e.g., 127.40 on 100 entry):
        #    DO NOT cancel T3 — modify T3 to +50% of LTP (191.10) and move SL to 8% below LTP (117.20).
        if pos.stage != TrailStage.POST_T3_EXTENDED_TRAIL and ltp >= pos.t3_modify_trigger:
            new_t3 = tick_round(ltp * (Decimal("1") + self.cfg.t3_extension_above_ltp_pct), t)
            new_sl = max(pos.stop_loss, tick_floor(ltp * (Decimal("1") - self.cfg.trail_below_peak_pct), t))

            pos.target_3 = new_t3
            pos.stop_loss = new_sl
            pos.stage = TrailStage.POST_T3_EXTENDED_TRAIL
            pos.peak_ltp = max(pos.peak_ltp, ltp)
            pos.last_sl_anchor_ltp = ltp

            actions.append(
                OrderIntent(
                    action="MODIFY_TARGET",
                    instrument_key=pos.contract.instrument_key,
                    trading_symbol=pos.contract.trading_symbol,
                    transaction_type="SELL",
                    quantity=self.cfg.lot_size,
                    order_type="LIMIT",
                    product=self.cfg.product_type,
                    price=new_t3,
                    order_role="TARGET_3",
                    reason=f"LTP {ltp} within 2% of T3 -> T3 extended +50% to {new_t3}",
                    timestamp=ts,
                )
            )
            actions.append(
                OrderIntent(
                    action="MODIFY_SL",
                    instrument_key=pos.contract.instrument_key,
                    trading_symbol=pos.contract.trading_symbol,
                    transaction_type="SELL",
                    quantity=self.cfg.lot_size,
                    order_type="SL",
                    product=self.cfg.product_type,
                    price=new_sl,
                    trigger_price=new_sl,
                    order_role="STOP_LOSS",
                    reason=f"Post-T3 trigger SL moved to {new_sl} (8% below {ltp})",
                    timestamp=ts,
                )
            )
            return actions, None

        # 5. Post-T3 trailing SL: 8% below highest LTP, gated by >= 5.00 point upward move
        if pos.stage == TrailStage.POST_T3_EXTENDED_TRAIL:
            if ltp > pos.peak_ltp:
                pos.peak_ltp = ltp
            if (pos.peak_ltp - pos.last_sl_anchor_ltp) >= self.cfg.trail_step_points:
                candidate_sl = tick_floor(pos.peak_ltp * (Decimal("1") - self.cfg.trail_below_peak_pct), t)
                pos.last_sl_anchor_ltp = pos.peak_ltp
                if candidate_sl > pos.stop_loss:
                    pos.stop_loss = candidate_sl
                    actions.append(
                        OrderIntent(
                            action="MODIFY_SL",
                            instrument_key=pos.contract.instrument_key,
                            trading_symbol=pos.contract.trading_symbol,
                            transaction_type="SELL",
                            quantity=self.cfg.lot_size,
                            order_type="SL",
                            product=self.cfg.product_type,
                            price=candidate_sl,
                            trigger_price=candidate_sl,
                            order_role="STOP_LOSS",
                            reason=f"Trailed SL to {candidate_sl} (peak={pos.peak_ltp}, step>=5.00)",
                            timestamp=ts,
                        )
                    )
            return actions, None

        # 6. Pre-T1 trail trigger (e.g., LTP hits 108.00 -> SL moves to 99.35)
        if pos.stage == TrailStage.INITIAL and ltp >= pos.pre_t1_trigger:
            candidate_sl = tick_floor(ltp * (Decimal("1") - self.cfg.trail_below_peak_pct), t)
            if candidate_sl > pos.stop_loss:
                pos.stop_loss = candidate_sl
                pos.stage = TrailStage.PRE_T1_TRAIL
                pos.peak_ltp = max(pos.peak_ltp, ltp)
                pos.last_sl_anchor_ltp = ltp
                actions.append(
                    OrderIntent(
                        action="MODIFY_SL",
                        instrument_key=pos.contract.instrument_key,
                        trading_symbol=pos.contract.trading_symbol,
                        transaction_type="SELL",
                        quantity=self.cfg.lot_size,
                        order_type="SL",
                        product=self.cfg.product_type,
                        price=candidate_sl,
                        trigger_price=candidate_sl,
                        order_role="STOP_LOSS",
                        reason=f"Pre-T1 trigger ({ltp}) -> SL moved to {candidate_sl}",
                        timestamp=ts,
                    )
                )

        return actions, None