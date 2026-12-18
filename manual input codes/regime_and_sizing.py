from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
import math
from typing import Iterable

FIXED_CAPITAL = 100_000.0
LOT_SIZE = 65
RISK_PER_TRADE_PCT = 0.015  # 1.5% -> Rs 1,500 risk budget per trade


@dataclass(frozen=True)
class SampleBar:
    timestamp: datetime
    spot_open: float
    spot_high: float
    spot_low: float
    spot_close: float


@dataclass(frozen=True)
class SampleTrade:
    regime: str
    net_pnl: float


def classify_trading_days(
    bars: Iterable,
    trend_threshold: float = 0.0045,  # ~0.45% session move
    min_range_ratio: float = 0.45,   # net move >= 45% of day's high-low range
) -> dict[date, str]:
    """Classify each trading day as Bullish, Bearish, or Sideways from spot bars."""
    by_day: dict[date, list] = defaultdict(list)
    for b in bars:
        by_day[b.timestamp.date()].append(b)

    regimes: dict[date, str] = {}
    for d, day_bars in sorted(by_day.items()):
        day_bars.sort(key=lambda x: x.timestamp)
        day_open = day_bars[0].spot_open
        day_close = day_bars[-1].spot_close
        day_high = max(b.spot_high for b in day_bars)
        day_low = min(b.spot_low for b in day_bars)

        if day_open <= 0:
            regimes[d] = "Sideways"
            continue

        day_return = (day_close - day_open) / day_open
        day_range = max(day_high - day_low, 1e-9)
        net_move = abs(day_close - day_open)
        efficiency = net_move / day_range

        if day_return >= trend_threshold and efficiency >= min_range_ratio:
            regimes[d] = "Bullish"
        elif day_return <= -trend_threshold and efficiency >= min_range_ratio:
            regimes[d] = "Bearish"
        else:
            regimes[d] = "Sideways"

    return regimes


def spot_to_strike(spot_price: float, step: int = 50, offset_steps: int = 0) -> int:
    """Return nearest Nifty strike (0 = ATM, +1 = 1 step up, -1 = 1 step down)."""
    atm = int(round(spot_price / step) * step)
    return atm + (offset_steps * step)


def resolve_dynamic_keys(
    spot_price: float,
    expiry_date: str,
    contract_lookup: dict[tuple[str, int, str], str],
    step: int = 50,
) -> tuple[int, str | None, str | None]:
    """
    Resolve strike and CE/PE instrument keys from spot price and active expiry.
    contract_lookup maps (expiry_iso, strike, option_type) -> instrument_key.
    """
    strike = spot_to_strike(spot_price, step=step, offset_steps=0)
    ce_key = contract_lookup.get((expiry_date, strike, "CE"))
    pe_key = contract_lookup.get((expiry_date, strike, "PE"))
    return strike, ce_key, pe_key


def calc_fixed_capital_lots(
    entry_premium: float,
    stop_loss_points: float,
    fixed_capital: float = FIXED_CAPITAL,
    lot_size: int = LOT_SIZE,
    risk_pct: float = RISK_PER_TRADE_PCT,
    max_capital_usage_pct: float = 0.80,
) -> int:
    """Compute whole Nifty lots using fixed capital and upfront premium outlay cap."""
    if entry_premium <= 0 or stop_loss_points <= 0:
        return 0

    risk_budget = fixed_capital * risk_pct
    risk_per_lot = stop_loss_points * lot_size
    lots_by_risk = math.floor(risk_budget / risk_per_lot)

    cost_per_lot = entry_premium * lot_size
    max_outlay = fixed_capital * max_capital_usage_pct
    lots_by_capital = math.floor(max_outlay / cost_per_lot)

    return max(0, min(lots_by_risk, lots_by_capital))


def summarize_by_regime(trades: list) -> None:
    """Print trade count, win rate, profit factor, and net P&L per regime."""
    for regime in ("Bullish", "Bearish", "Sideways"):
        r_trades = [t for t in trades if t.regime == regime]
        if not r_trades:
            print(f"{regime:9s} | Trades: 0")
            continue

        wins = [t for t in r_trades if t.net_pnl > 0]
        losses = [t for t in r_trades if t.net_pnl < 0]
        net_pnl = sum(t.net_pnl for t in r_trades)
        gross_win = sum(t.net_pnl for t in wins)
        gross_loss = abs(sum(t.net_pnl for t in losses))
        pf = (gross_win / gross_loss) if gross_loss > 0 else float("inf")
        win_rate = (len(wins) / len(r_trades)) * 100.0

        print(
            f"{regime:9s} | Trades: {len(r_trades):3d} | "
            f"Win%: {win_rate:5.1f}% | PF: {pf:4.2f} | Net P&L: Rs {net_pnl:10.2f}"
        )


if __name__ == "__main__":
    # 1. Sample 3-day spot bars (Bullish, Bearish, Sideways)
    sample_bars = [
        # Day 1: Bullish (~+0.78% move, wide directional efficiency)
        SampleBar(datetime(2026, 12, 14, 9, 15), 25600.0, 25640.0, 25590.0, 25635.0),
        SampleBar(datetime(2026, 12, 14, 15, 25), 25760.0, 25810.0, 25750.0, 25800.0),
        # Day 2: Bearish (~-0.85% move, wide directional efficiency)
        SampleBar(datetime(2026, 12, 15, 9, 15), 25800.0, 25815.0, 25760.0, 25770.0),
        SampleBar(datetime(2026, 12, 15, 15, 25), 25610.0, 25625.0, 25570.0, 25580.0),
        # Day 3: Sideways (low net change despite a 120-pt range)
        SampleBar(datetime(2026, 12, 16, 9, 15), 25620.0, 25680.0, 25610.0, 25650.0),
        SampleBar(datetime(2026, 12, 16, 15, 25), 25635.0, 25660.0, 25560.0, 25625.0),
    ]

    day_regimes = classify_trading_days(sample_bars)
    print("Day Regimes:", day_regimes)

    # 2. Sample contract lookup & dynamic strike resolution
    lookup = {
        ("2026-12-22", 25650, "CE"): "NSE_FO|58626",
        ("2026-12-22", 25650, "PE"): "NSE_FO|58630",
        ("2026-12-22", 25800, "CE"): "NSE_FO|58701",
        ("2026-12-22", 25800, "PE"): "NSE_FO|58702",
    }
    strike, ce_key, pe_key = resolve_dynamic_keys(25792.0, "2026-12-22", lookup)
    print(f"Resolved Strike: {strike} | CE: {ce_key} | PE: {pe_key}")

    # 3. Fixed Rs 1,00,000 lot sizing check
    lots = calc_fixed_capital_lots(entry_premium=145.0, stop_loss_points=18.0)
    print(f"Fixed-Capital Lots (Rs 1,00,000): {lots}")

    # 4. Sample regime summary
    sample_trades = [
        SampleTrade("Bullish", 3200.0),
        SampleTrade("Bullish", -1400.0),
        SampleTrade("Bearish", 2400.0),
        SampleTrade("Bearish", -1500.0),
        SampleTrade("Sideways", -1200.0),
        SampleTrade("Sideways", -1350.0),
    ]
    print("\nRegime Summary:")
    summarize_by_regime(sample_trades)