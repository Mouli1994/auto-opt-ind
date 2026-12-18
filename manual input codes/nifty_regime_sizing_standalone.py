from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import math
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from nifty_upstox_standalone_backtest import (
    DEFAULT_SPOT_KEY,
    fetch_contracts,
    fetch_contracts_for_expiry,
    fetch_historical_expiries,
    fetch_upstox_v3_candles,
)

FIXED_CAPITAL = 100_000.0
LOT_SIZE = 65


@dataclass
class SpotBar:
    timestamp: datetime
    spot_open: float
    spot_high: float
    spot_low: float
    spot_close: float


@dataclass
class OptionTrade:
    regime: str
    leg: str
    strike: int
    expiry: str
    entry_time: datetime
    exit_time: datetime
    lots: int
    pnl_rs: float
    note: str


def spot_candles_to_bars(spot_candles: Dict[datetime, Dict[str, float]]) -> List[SpotBar]:
    bars: List[SpotBar] = []
    for ts in sorted(spot_candles.keys()):
        c = spot_candles[ts]
        bars.append(
            SpotBar(
                timestamp=ts,
                spot_open=float(c["open"]),
                spot_high=float(c["high"]),
                spot_low=float(c["low"]),
                spot_close=float(c["close"]),
            )
        )
    return bars


def classify_day_regimes(
    spot_bars: List[SpotBar],
    trend_threshold_pct: float = 0.35,
    range_threshold_pct: float = 0.45,
) -> Dict[date, str]:
    by_day: Dict[date, List[SpotBar]] = defaultdict(list)
    for b in spot_bars:
        by_day[b.timestamp.date()].append(b)

    regimes: Dict[date, str] = {}
    for d, day_bars in sorted(by_day.items()):
        if not day_bars:
            regimes[d] = "Sideways"
            continue
        day_open = day_bars[0].spot_open
        day_close = day_bars[-1].spot_close
        day_high = max(x.spot_high for x in day_bars)
        day_low = min(x.spot_low for x in day_bars)

        if day_open <= 0:
            regimes[d] = "Sideways"
            continue

        ret_pct = ((day_close - day_open) / day_open) * 100.0
        range_pct = ((day_high - day_low) / day_open) * 100.0

        if ret_pct >= trend_threshold_pct:
            regimes[d] = "Bullish"
        elif ret_pct <= -trend_threshold_pct:
            regimes[d] = "Bearish"
        elif range_pct <= range_threshold_pct:
            regimes[d] = "Sideways"
        else:
            regimes[d] = "Bullish" if ret_pct >= 0 else "Bearish"

    return regimes


def _normalize_expiry_date(raw: Any) -> Optional[date]:
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, (int, float)):
        ts = float(raw) / (1000.0 if raw > 1e11 else 1.0)
        return datetime.fromtimestamp(ts).date()
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
            try:
                return datetime.strptime(s[:10], fmt).date()
            except ValueError:
                continue
        return date.fromisoformat(s[:10])
    return None


def collect_expiries_from_contracts(
    contracts: List[Dict[str, Any]],
    extra_expiries: Iterable[Any] = (),
) -> List[date]:
    exp_set: Set[date] = set()
    for c in contracts:
        if not isinstance(c, dict):
            continue
        raw_exp = c.get("expiry") or c.get("expiry_date") or c.get("expiryDate")
        d = _normalize_expiry_date(raw_exp)
        if d is not None:
            exp_set.add(d)
    for item in extra_expiries:
        d = _normalize_expiry_date(item)
        if d is not None:
            exp_set.add(d)
    return sorted(exp_set)


def make_expiry_resolver(
    expiries: Iterable[date],
    roll_on_expiry_day: bool = False,
    fallback_expiry: str = "",
) -> Callable[[date], str]:
    sorted_expiries = sorted(set(expiries))

    def expiry_for_date(d: date) -> str:
        if not sorted_expiries:
            return fallback_expiry
        idx = bisect_right(sorted_expiries, d) if roll_on_expiry_day else bisect_left(sorted_expiries, d)
        if idx < len(sorted_expiries):
            return sorted_expiries[idx].isoformat()
        return fallback_expiry

    return expiry_for_date


def build_12m_expiry_resolver(
    token: str,
    underlying_key: str = DEFAULT_SPOT_KEY,
    roll_on_expiry_day: bool = False,
    extra_expiries: Iterable[Any] = (),
) -> Tuple[Callable[[date], str], List[date]]:
    active_contracts = fetch_contracts(token=token, underlying_key=underlying_key)

    hist_expiries: List[str] = []
    try:
        hist_expiries = fetch_historical_expiries(token=token, underlying_key=underlying_key)
    except RuntimeError as exc:
        msg = str(exc)
        if "UDAPI1149" in msg or "401" in msg:
            print(
                "Warning: Historical expiries returned UDAPI1149/401; "
                "verify your Upstox Plus token is active. Using active contract expiries + fallbacks."
            )
        else:
            raise

    all_expiries = collect_expiries_from_contracts(
        contracts=active_contracts,
        extra_expiries=[*hist_expiries, *extra_expiries],
    )
    resolver = make_expiry_resolver(all_expiries, roll_on_expiry_day=roll_on_expiry_day)
    return resolver, all_expiries


def spot_to_strike(spot_price: float, step: int = 50, offset_steps: int = 0) -> int:
    atm = int(round(spot_price / step) * step)
    return atm + (offset_steps * step)


def _extract_strike(contract: Dict[str, Any]) -> Optional[int]:
    raw = contract.get("strike_price") or contract.get("strike") or contract.get("strikePrice")
    if raw is None:
        return None
    try:
        return int(round(float(raw)))
    except (TypeError, ValueError):
        return None


def _extract_leg(contract: Dict[str, Any]) -> str:
    raw = (
        contract.get("instrument_type")
        or contract.get("option_type")
        or contract.get("contract_type")
        or ""
    )
    leg = str(raw).strip().upper()
    return leg if leg in ("CE", "PE") else ""


def build_contracts_list_for_replay(
    spot_bars: List[SpotBar],
    expiry_for_date: Callable[[date], str],
    token: str,
    underlying_key: str = DEFAULT_SPOT_KEY,
    strike_step: int = 50,
    band_steps: int = 4,
    as_of_date: Optional[date] = None,
) -> List[Tuple[str, int, str, str]]:
    """
    Build (expiry_iso, strike, leg, instrument_key) tuples using spot prices
    observed ONLY during each expiry's active window (never 12 months of spot on 1 expiry).
    """
    today_ref = as_of_date or date.today()
    spots_by_expiry: Dict[str, List[float]] = defaultdict(list)

    for b in spot_bars:
        exp_iso = expiry_for_date(b.timestamp.date())
        if exp_iso:
            spots_by_expiry[exp_iso].append(b.spot_close)

    contracts_list: List[Tuple[str, int, str, str]] = []
    seen: Set[Tuple[str, int, str, str]] = set()

    for exp_iso, exp_spots in sorted(spots_by_expiry.items()):
        if not exp_spots:
            continue
        exp_date = date.fromisoformat(exp_iso[:10])
        is_expired = exp_date < today_ref

        try:
            raw_contracts = fetch_contracts_for_expiry(
                token=token,
                expiry_iso=exp_iso,
                underlying_key=underlying_key,
                is_expired=is_expired,
            )
        except RuntimeError as exc:
            msg = str(exc)
            if is_expired and ("UDAPI1149" in msg or "401" in msg):
                continue
            raise

        # Guard against mapping an entire 12-month span onto a single expiry:
        # keep only spot points within 14 calendar days prior to exp_date when available.
        recent_spots = [
            b.spot_close
            for b in spot_bars
            if (exp_date - timedelta(days=14)) <= b.timestamp.date() <= exp_date
            and expiry_for_date(b.timestamp.date()) == exp_iso
        ]
        effective_spots = recent_spots if recent_spots else exp_spots

        lo_strike = spot_to_strike(min(effective_spots), step=strike_step, offset_steps=-band_steps)
        hi_strike = spot_to_strike(max(effective_spots), step=strike_step, offset_steps=band_steps)
        allowed_strikes = set(range(lo_strike, hi_strike + strike_step, strike_step))

        for c in raw_contracts:
            strike = _extract_strike(c)
            leg = _extract_leg(c)
            inst_key = str(c.get("instrument_key") or "").strip()
            if strike is None or leg not in ("CE", "PE") or not inst_key:
                continue
            if strike not in allowed_strikes:
                continue

            item = (exp_iso, strike, leg, inst_key)
            if item not in seen:
                seen.add(item)
                contracts_list.append(item)

    return contracts_list


def get_option_bar(
    option_candles: Dict[Tuple[str, int, str], Dict[datetime, Dict[str, float]]],
    expiry_iso: str,
    strike: int,
    leg: str,
    ts: datetime,
) -> Optional[Dict[str, float]]:
    series = option_candles.get((expiry_iso, int(strike), leg.upper()))
    if not series:
        return None
    return series.get(ts)


def replay_with_real_option_candles(
    spot_bars: List[SpotBar],
    contract_lookup: Dict[Tuple[str, int, str], str],
    option_candles: Dict[Tuple[str, int, str], Dict[datetime, Dict[str, float]]],
    expiry_for_date: Callable[[date], str],
    allow_pe: bool = False,
    sl_points: float = 18.0,
    rr_ratio: float = 1.5,
    cost_per_trade: float = 45.0,
    fixed_capital: float = FIXED_CAPITAL,
    lot_size: int = LOT_SIZE,
    strike_step: int = 50,
    entry_start: time = time(9, 30),
    entry_end: time = time(14, 30),
    square_off_time: time = time(15, 15),
) -> List[OptionTrade]:
    regimes = classify_day_regimes(spot_bars)
    trades: List[OptionTrade] = []

    in_pos = False
    pos_leg = ""
    pos_strike = 0
    pos_expiry = ""
    pos_regime = ""
    pos_entry_time: Optional[datetime] = None
    pos_entry_price = 0.0
    pos_lots = 0
    pos_sl = 0.0
    pos_tp = 0.0

    prev_bar: Optional[SpotBar] = None
    current_day: Optional[date] = None

    for bar in spot_bars:
        d = bar.timestamp.date()
        t = bar.timestamp.time()
        regime = regimes.get(d, "Sideways")

        if d != current_day:
            if in_pos and prev_bar is not None and pos_entry_time is not None:
                prev_opt = get_option_bar(option_candles, pos_expiry, pos_strike, pos_leg, prev_bar.timestamp)
                exit_px = prev_opt["close"] if prev_opt else pos_entry_price
                gross = (exit_px - pos_entry_price) * (pos_lots * lot_size)
                net = gross - (cost_per_trade * pos_lots)
                trades.append(
                    OptionTrade(
                        regime=pos_regime,
                        leg=pos_leg,
                        strike=pos_strike,
                        expiry=pos_expiry,
                        entry_time=pos_entry_time,
                        exit_time=prev_bar.timestamp,
                        lots=pos_lots,
                        pnl_rs=net,
                        note=f"EOD_ROLL @ {exit_px:.2f} (entry {pos_entry_price:.2f})",
                    )
                )
            in_pos = False
            pos_entry_time = None
            current_day = d
            prev_bar = None

        exp_iso = expiry_for_date(d)
        atm_strike = spot_to_strike(bar.spot_close, step=strike_step)

        if in_pos and pos_entry_time is not None:
            opt_bar = get_option_bar(option_candles, pos_expiry, pos_strike, pos_leg, bar.timestamp)
            if opt_bar is not None:
                exit_px: Optional[float] = None
                reason = ""
                if opt_bar["low"] <= pos_sl:
                    exit_px = pos_sl
                    reason = "SL"
                elif opt_bar["high"] >= pos_tp:
                    exit_px = pos_tp
                    reason = "TARGET"
                elif t >= square_off_time:
                    exit_px = opt_bar["close"]
                    reason = "TIME_EXIT"

                if exit_px is not None:
                    gross = (exit_px - pos_entry_price) * (pos_lots * lot_size)
                    net = gross - (cost_per_trade * pos_lots)
                    trades.append(
                        OptionTrade(
                            regime=pos_regime,
                            leg=pos_leg,
                            strike=pos_strike,
                            expiry=pos_expiry,
                            entry_time=pos_entry_time,
                            exit_time=bar.timestamp,
                            lots=pos_lots,
                            pnl_rs=net,
                            note=f"{reason} @ {exit_px:.2f} (entry {pos_entry_price:.2f})",
                        )
                    )
                    in_pos = False
                    pos_entry_time = None

        if (
            not in_pos
            and prev_bar is not None
            and prev_bar.timestamp.date() == d
            and entry_start <= t <= entry_end
            and exp_iso
        ):
            signal_leg: Optional[str] = None
            if regime == "Bullish" and bar.spot_close > prev_bar.spot_high:
                signal_leg = "CE"
            elif allow_pe and regime == "Bearish" and bar.spot_close < prev_bar.spot_low:
                signal_leg = "PE"

            if signal_leg is not None and (exp_iso, atm_strike, signal_leg) in contract_lookup:
                opt_bar = get_option_bar(option_candles, exp_iso, atm_strike, signal_leg, bar.timestamp)
                if opt_bar is not None and opt_bar["close"] > 0:
                    entry_px = float(opt_bar["close"])
                    risk_per_share = min(sl_points, max(2.0, entry_px * 0.25))
                    risk_per_lot = risk_per_share * lot_size
                    max_risk_rs = fixed_capital * 0.015
                    max_outlay_rs = fixed_capital * 0.80
                    lots_by_risk = math.floor(max_risk_rs / risk_per_lot) if risk_per_lot > 0 else 0
                    lots_by_cap = math.floor(max_outlay_rs / (entry_px * lot_size)) if entry_px > 0 else 0
                    lots = max(1, min(lots_by_risk, lots_by_cap))

                    in_pos = True
                    pos_leg = signal_leg
                    pos_strike = atm_strike
                    pos_expiry = exp_iso
                    pos_regime = regime
                    pos_entry_time = bar.timestamp
                    pos_entry_price = entry_px
                    pos_lots = lots
                    pos_sl = max(0.05, round(entry_px - risk_per_share, 2))
                    pos_tp = round(entry_px + (risk_per_share * rr_ratio), 2)

        prev_bar = bar

    if in_pos and prev_bar is not None and pos_entry_time is not None:
        prev_opt = get_option_bar(option_candles, pos_expiry, pos_strike, pos_leg, prev_bar.timestamp)
        exit_px = prev_opt["close"] if prev_opt else pos_entry_price
        gross = (exit_px - pos_entry_price) * (pos_lots * lot_size)
        net = gross - (cost_per_trade * pos_lots)
        trades.append(
            OptionTrade(
                regime=pos_regime,
                leg=pos_leg,
                strike=pos_strike,
                expiry=pos_expiry,
                entry_time=pos_entry_time,
                exit_time=prev_bar.timestamp,
                lots=pos_lots,
                pnl_rs=net,
                note=f"END_OF_DATA @ {exit_px:.2f} (entry {pos_entry_price:.2f})",
            )
        )

    return trades


def summarize_by_regime(trades: List[OptionTrade]) -> None:
    grouped: Dict[str, List[OptionTrade]] = defaultdict(list)
    for tr in trades:
        grouped[tr.regime].append(tr)

    for reg in ("Bullish", "Bearish", "Sideways"):
        items = grouped.get(reg, [])
        if not items:
            print(f"{reg:9s} | Trades:   0")
            continue
        wins = [x.pnl_rs for x in items if x.pnl_rs > 0]
        losses = [x.pnl_rs for x in items if x.pnl_rs < 0]
        pf = (sum(wins) / abs(sum(losses))) if losses else (math.inf if wins else 0.0)
        win_pct = (len(wins) / len(items)) * 100.0
        net = sum(x.pnl_rs for x in items)
        print(f"{reg:9s} | Trades: {len(items):3d} | Win%: {win_pct:5.1f}% | PF: {pf:4.2f} | Net P&L: Rs {net:10.2f}")