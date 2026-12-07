"""Deterministic quantitative rule evaluation for entries and risk exits."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time
from zoneinfo import ZoneInfo

from auto_opt_ind.config import AppConfig
from auto_opt_ind.models import (
    AccountSummary,
    MarketBias,
    OptionChainSnapshot,
    OptionQuote,
    OptionType,
    StrategyPosition,
    TradeSignal,
)
from auto_opt_ind.rules.nifty_strategies import build_strategy_legs


def _parse_hhmm(value: str) -> time:
    hour_str, minute_str = value.strip().split(":", 1)
    return time(hour=int(hour_str), minute=int(minute_str))


@dataclass(frozen=True)
class RuleEvaluation:
    """Outcome of running quantitative entry rules on a market snapshot."""

    allowed: bool
    signal: TradeSignal | None = None
    reasons: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ExitDecision:
    """Outcome of evaluating exit/risk rules on an open strategy position."""

    should_exit: bool
    reason: str = ""


class QuantitativeRuleEngine:
    """Evaluates deterministic session, liquidity, signal, and risk rules."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._tz = ZoneInfo(config.session.timezone)
        self._entry_start = _parse_hhmm(config.session.entry_start)
        self._entry_end = _parse_hhmm(config.session.entry_end)
        self._square_off = _parse_hhmm(config.session.square_off_time)

    def _to_local_dt(self, dt: datetime) -> datetime:
        if dt.tzinfo is None:
            return dt.replace(tzinfo=self._tz)
        return dt.astimezone(self._tz)

    def filter_liquid_quotes(
        self,
        chain: OptionChainSnapshot,
        option_type: OptionType,
    ) -> list[OptionQuote]:
        """Return option quotes meeting OI, volume, LTP, and bid-ask spread rules."""
        liq = self.config.liquidity
        valid: list[OptionQuote] = []
        for quote in chain.all_quotes(option_type):
            if quote.ltp < liq.min_option_ltp or quote.ltp > liq.max_option_ltp:
                continue
            if quote.oi < liq.min_oi:
                continue
            if quote.volume < liq.min_volume:
                continue
            spread_pct = quote.bid_ask_spread_pct
            if spread_pct is not None and spread_pct > liq.max_bid_ask_spread_pct:
                continue
            valid.append(quote)
        return valid

    def determine_bias(self, chain: OptionChainSnapshot) -> MarketBias:
        """Infer directional/neutral bias from option chain Put-Call Ratio."""
        pcr = chain.pcr_oi
        sig = self.config.signals
        if pcr >= sig.pcr_bullish_min:
            return MarketBias.BULLISH
        if pcr <= sig.pcr_bearish_max:
            return MarketBias.BEARISH
        return MarketBias.NEUTRAL

    def evaluate_entry(
        self,
        chain: OptionChainSnapshot,
        account: AccountSummary,
    ) -> RuleEvaluation:
        """Evaluate whether a new trade signal should be emitted."""
        reasons: list[str] = []
        local_dt = self._to_local_dt(chain.timestamp)
        local_t = local_dt.time()

        if self.config.session.enforce_market_hours:
            if local_dt.weekday() >= 5:
                reasons.append("Weekend: market closed.")
            if not (self._entry_start <= local_t <= self._entry_end):
                reasons.append(
                    f"Outside entry window ({self.config.session.entry_start}-{self.config.session.entry_end} IST)."
                )

        risk = self.config.risk
        daily_pnl = account.realized_pnl + account.unrealized_pnl - account.total_charges
        if daily_pnl <= -risk.max_daily_loss:
            reasons.append(
                f"Daily kill switch active (PnL {daily_pnl:.2f} <= -{risk.max_daily_loss:.2f})."
            )
        if account.open_positions_count >= risk.max_open_strategies:
            reasons.append(
                f"Max open strategies reached ({account.open_positions_count}/{risk.max_open_strategies})."
            )
        if account.trades_today >= risk.max_trades_per_day:
            reasons.append(
                f"Max daily trades reached ({account.trades_today}/{risk.max_trades_per_day})."
            )

        dte = (chain.expiry_date - local_dt.date()).days
        if dte < self.config.liquidity.min_dte or dte > self.config.liquidity.max_dte:
            reasons.append(
                f"Expiry DTE {dte} outside [{self.config.liquidity.min_dte}, {self.config.liquidity.max_dte}]."
            )

        atm_iv = chain.atm_iv
        if atm_iv is not None and (
            atm_iv < self.config.signals.min_atm_iv or atm_iv > self.config.signals.max_atm_iv
        ):
            reasons.append(
                f"ATM IV {atm_iv:.2f}% outside [{self.config.signals.min_atm_iv}, {self.config.signals.max_atm_iv}]."
            )

        if reasons:
            return RuleEvaluation(allowed=False, reasons=reasons)

        bias = self.determine_bias(chain)
        strategy_map = {
            MarketBias.BULLISH: self.config.signals.bullish_strategy,
            MarketBias.BEARISH: self.config.signals.bearish_strategy,
            MarketBias.NEUTRAL: self.config.signals.neutral_strategy,
        }
        strategy_name = strategy_map[bias]
        if strategy_name.strip().lower() == "none":
            return RuleEvaluation(
                allowed=False,
                reasons=[f"No strategy configured for {bias.value} bias."],
            )

        liquid_calls = self.filter_liquid_quotes(chain, OptionType.CE)
        liquid_puts = self.filter_liquid_quotes(chain, OptionType.PE)
        legs = build_strategy_legs(
            strategy_name=strategy_name,
            calls=liquid_calls,
            puts=liquid_puts,
            signals_cfg=self.config.signals,
            lots=self.config.risk.lots_per_trade,
        )
        if not legs:
            return RuleEvaluation(
                allowed=False,
                reasons=[
                    f"No valid liquid strikes found for {strategy_name} ({bias.value})."
                ],
            )

        signal = TradeSignal(
            strategy_name=strategy_name,
            bias=bias,
            expiry_date=chain.expiry_date,
            legs=legs,
            reason=(
                f"{bias.value} bias (PCR={chain.pcr_oi:.2f}, Spot={chain.spot_price:.2f}, "
                f"ATM_IV={atm_iv:.2f}%)" if atm_iv is not None else f"{bias.value} bias (PCR={chain.pcr_oi:.2f})"
            ),
            timestamp=local_dt,
            metadata={
                "pcr_oi": round(chain.pcr_oi, 4),
                "spot_price": chain.spot_price,
                "atm_strike": chain.atm_strike,
                "atm_iv": round(atm_iv, 2) if atm_iv is not None else None,
                "dte": dte,
            },
        )
        return RuleEvaluation(allowed=True, signal=signal, reasons=[signal.reason])

    def evaluate_exit(
        self,
        position: StrategyPosition,
        now: datetime,
        account: AccountSummary,
    ) -> ExitDecision:
        """Evaluate stop-loss, target, trailing stop, kill switch, and square-off exits."""
        local_dt = self._to_local_dt(now)
        risk = self.config.risk

        if self.config.session.intraday_only and self.config.session.enforce_market_hours:
            if local_dt.time() >= self._square_off:
                return ExitDecision(
                    should_exit=True,
                    reason=f"Intraday square-off time reached ({self.config.session.square_off_time} IST).",
                )

        daily_pnl = account.realized_pnl + account.unrealized_pnl - account.total_charges
        if daily_pnl <= -risk.max_daily_loss:
            return ExitDecision(
                should_exit=True,
                reason=f"Daily loss kill switch triggered ({daily_pnl:.2f} <= -{risk.max_daily_loss:.2f}).",
            )

        risk_base = max(position.capital_at_risk, 1.0)
        pnl = position.net_unrealized_pnl

        stop_loss_amt = risk_base * (risk.stop_loss_pct / 100.0)
        if pnl <= -stop_loss_amt:
            return ExitDecision(
                should_exit=True,
                reason=f"Stop-loss hit (Net PnL {pnl:.2f} <= -{stop_loss_amt:.2f}).",
            )

        target_amt = risk_base * (risk.target_profit_pct / 100.0)
        if pnl >= target_amt:
            return ExitDecision(
                should_exit=True,
                reason=f"Target profit hit (Net PnL {pnl:.2f} >= {target_amt:.2f}).",
            )

        if risk.trailing_stop_pct > 0 and position.peak_pnl > 0:
            trail_amt = risk_base * (risk.trailing_stop_pct / 100.0)
            if (position.peak_pnl - pnl) >= trail_amt:
                return ExitDecision(
                    should_exit=True,
                    reason=(
                        f"Trailing stop hit (Peak {position.peak_pnl:.2f}, Current {pnl:.2f}, "
                        f"Trail {trail_amt:.2f})."
                    ),
                )

        return ExitDecision(should_exit=False)
