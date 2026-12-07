"""NIFTY option leg selection and multi-leg strategy construction."""

from __future__ import annotations

from auto_opt_ind.config import SignalConfig
from auto_opt_ind.models import LegSpec, OptionQuote, OptionType, Side


def _pick_by_delta(
    quotes: list[OptionQuote],
    target_abs_delta: float,
    min_abs_delta: float,
    max_abs_delta: float,
) -> OptionQuote | None:
    """Pick the liquid quote whose |delta| is closest to target_abs_delta."""
    candidates = [
        q for q in quotes if min_abs_delta <= abs(q.greeks.delta) <= max_abs_delta
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda q: abs(abs(q.greeks.delta) - target_abs_delta))


def _pick_wing(
    quotes: list[OptionQuote],
    target_strike: float,
    direction: int,
) -> OptionQuote | None:
    """Pick the closest liquid option at or beyond target_strike in the given direction (+1/-1)."""
    if direction > 0:
        candidates = [q for q in quotes if q.strike_price >= target_strike]
    else:
        candidates = [q for q in quotes if q.strike_price <= target_strike]
    if not candidates:
        return None
    return min(candidates, key=lambda q: abs(q.strike_price - target_strike))


def build_strategy_legs(
    strategy_name: str,
    calls: list[OptionQuote],
    puts: list[OptionQuote],
    signals_cfg: SignalConfig,
    lots: int,
) -> tuple[LegSpec, ...] | None:
    """Construct validated single- or multi-leg option specs for the named strategy."""
    name = strategy_name.strip().lower()
    if name == "none":
        return None

    if name == "long_ce":
        long_ce = _pick_by_delta(
            calls,
            signals_cfg.long_delta_target,
            signals_cfg.long_delta_min,
            signals_cfg.long_delta_max,
        )
        if long_ce is None:
            return None
        return (LegSpec(quote=long_ce, side=Side.BUY, lots=lots, role="long_call"),)

    if name == "long_pe":
        long_pe = _pick_by_delta(
            puts,
            signals_cfg.long_delta_target,
            signals_cfg.long_delta_min,
            signals_cfg.long_delta_max,
        )
        if long_pe is None:
            return None
        return (LegSpec(quote=long_pe, side=Side.BUY, lots=lots, role="long_put"),)

    if name == "bull_call_spread":
        long_ce = _pick_by_delta(
            calls,
            signals_cfg.long_delta_target,
            signals_cfg.long_delta_min,
            signals_cfg.long_delta_max,
        )
        if long_ce is None:
            return None
        short_ce = _pick_wing(
            [q for q in calls if q.strike_price > long_ce.strike_price],
            long_ce.strike_price + signals_cfg.wing_width_points,
            direction=1,
        )
        if short_ce is None:
            return None
        return (
            LegSpec(quote=long_ce, side=Side.BUY, lots=lots, role="long_call"),
            LegSpec(quote=short_ce, side=Side.SELL, lots=lots, role="short_call_cap"),
        )

    if name == "bear_put_spread":
        long_pe = _pick_by_delta(
            puts,
            signals_cfg.long_delta_target,
            signals_cfg.long_delta_min,
            signals_cfg.long_delta_max,
        )
        if long_pe is None:
            return None
        short_pe = _pick_wing(
            [q for q in puts if q.strike_price < long_pe.strike_price],
            long_pe.strike_price - signals_cfg.wing_width_points,
            direction=-1,
        )
        if short_pe is None:
            return None
        return (
            LegSpec(quote=long_pe, side=Side.BUY, lots=lots, role="long_put"),
            LegSpec(quote=short_pe, side=Side.SELL, lots=lots, role="short_put_floor"),
        )

    if name == "short_strangle":
        short_ce = _pick_by_delta(
            calls,
            signals_cfg.short_delta_target,
            signals_cfg.short_delta_min,
            signals_cfg.short_delta_max,
        )
        short_pe = _pick_by_delta(
            puts,
            signals_cfg.short_delta_target,
            signals_cfg.short_delta_min,
            signals_cfg.short_delta_max,
        )
        if short_ce is None or short_pe is None or short_pe.strike_price >= short_ce.strike_price:
            return None
        return (
            LegSpec(quote=short_ce, side=Side.SELL, lots=lots, role="short_call"),
            LegSpec(quote=short_pe, side=Side.SELL, lots=lots, role="short_put"),
        )

    if name == "iron_condor":
        short_ce = _pick_by_delta(
            calls,
            signals_cfg.short_delta_target,
            signals_cfg.short_delta_min,
            signals_cfg.short_delta_max,
        )
        short_pe = _pick_by_delta(
            puts,
            signals_cfg.short_delta_target,
            signals_cfg.short_delta_min,
            signals_cfg.short_delta_max,
        )
        if short_ce is None or short_pe is None or short_pe.strike_price >= short_ce.strike_price:
            return None

        long_ce_wing = _pick_wing(
            [q for q in calls if q.strike_price > short_ce.strike_price],
            short_ce.strike_price + signals_cfg.wing_width_points,
            direction=1,
        )
        long_pe_wing = _pick_wing(
            [q for q in puts if q.strike_price < short_pe.strike_price],
            short_pe.strike_price - signals_cfg.wing_width_points,
            direction=-1,
        )
        if long_ce_wing is None or long_pe_wing is None:
            return None

        return (
            LegSpec(quote=short_ce, side=Side.SELL, lots=lots, role="short_call"),
            LegSpec(quote=long_ce_wing, side=Side.BUY, lots=lots, role="long_call_wing"),
            LegSpec(quote=short_pe, side=Side.SELL, lots=lots, role="short_put"),
            LegSpec(quote=long_pe_wing, side=Side.BUY, lots=lots, role="long_put_wing"),
        )

    raise ValueError(f"Unsupported strategy name: {strategy_name}")
