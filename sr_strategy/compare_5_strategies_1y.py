from __future__ import annotations

import csv
import math
import os
import sys
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any, Literal

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sr_strategy.paper_runner import DEFAULT_FUT_KEY, load_dotenv_if_present  # noqa: E402
from sr_strategy.sr_spot_fut_ladder_backtest import (  # noqa: E402
    IST,
    _classify_trend,
    _compute_rsi,
    fetch_futures_1m_candles,
    fetch_spot_1m_candles,
    tick_ceil,
    tick_floor,
    tick_round,
)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_option_price(
    spot: float,
    strike: float,
    t_years: float,
    opt_type: Literal["CE", "PE"],
    iv: float = 0.14,
    rate: float = 0.065,
) -> float:
    """Black-Scholes ATM option price proxy from 1m NIFTY 50 spot bars."""
    t = max(t_years, 0.25 / 365.0)
    sigma = max(iv, 0.05)
    sqrt_t = math.sqrt(t)
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * t) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    disc = math.exp(-rate * t)
    if opt_type == "CE":
        px = spot * _norm_cdf(d1) - strike * disc * _norm_cdf(d2)
    else:
        px = strike * disc * _norm_cdf(-d2) - spot * _norm_cdf(-d1)
    return max(px, 0.05)


def _next_weekly_expiry(d: date) -> date:
    """Nearest upcoming Tuesday expiry (strictly after trade date on expiry day)."""
    days_ahead = (1 - d.weekday()) % 7  # Tuesday = 1
    if days_ahead == 0:
        days_ahead = 7
    return d + timedelta(days=days_ahead)


@dataclass(frozen=True)
class StrategySpec:
    name: str
    mode: Literal["FUTURES", "OPTIONS"]
    use_ema: bool
    use_rsi: bool
    fees_per_trade: float
    spread_pts: float


@dataclass
class ActiveTrade:
    side: Literal["LONG", "SHORT"]       # Signal direction (LONG=CE, SHORT=PE for options)
    zone: str
    entry_ts: datetime
    entry_px: float
    stop_px: float
    target_px: float
    t1_px: float
    t2_px: float
    t3_px: float
    pre_t1_trigger_px: float
    t3_mod_trigger_px: float
    peak_px: float
    stage: str = "INITIAL"
    strike: float = 0.0
    expiry: date | None = None
    opt_type: Literal["CE", "PE"] | None = None


def simulate_strategy(
    spot_by_day: dict[str, dict[str, list[Any]]],
    fut_by_day: dict[str, dict[str, list[Any]]],
    spec: StrategySpec,
    qty: int = 65,
    entry_start: dtime = dtime(10, 0),
    entry_end: dtime = dtime(15, 0),
    square_off: dtime = dtime(15, 14),
    buf_pts: float = 8.0,
    min_sr_band_pts: float = 20.0,
    min_rvol: float = 1.0,
    ema_proximity_pct: float = 0.0015,
    rsi_overbought: float = 70.0,
    rsi_oversold: float = 25.0,
    daily_trades_cap: int = 5,
    max_trades_per_zone: int = 2,
    cooldown_minutes: int = 10,
) -> dict[str, Any]:
    days = sorted(set(spot_by_day.keys()) & set(fut_by_day.keys()))
    is_opt = spec.mode == "OPTIONS"

    # Futures uses scaled 0.10%/0.20%/0.30% ladder; Options uses full 10%/20%/30% premium ladder
    initial_sl_pct = 0.10 if is_opt else 0.0010
    t1_pct = 0.10 if is_opt else 0.0010
    t2_pct = 0.20 if is_opt else 0.0020
    t3_pct = 0.30 if is_opt else 0.0030
    pre_t1_pct = 0.08 if is_opt else 0.0008
    t3_mod_below_pct = 0.02 if is_opt else 0.0002
    t3_ext_pct = 0.50 if is_opt else 0.0050
    trail_pct = 0.08 if is_opt else 0.0008

    prev_sr: tuple[float, float] | None = None
    trades: list[dict[str, Any]] = []

    for day_str in days:
        spot_map = spot_by_day[day_str]
        fut_map = fut_by_day[day_str]
        common_ts = sorted(set(spot_map.keys()) & set(fut_map.keys()))
        if len(common_ts) < 20:
            continue

        day_date = date.fromisoformat(day_str)
        day_open = float(spot_map[common_ts[0]][1])
        day_close = float(spot_map[common_ts[-1]][4])
        day_high = max(float(spot_map[ts][2]) for ts in common_ts)
        day_low = min(float(spot_map[ts][3]) for ts in common_ts)
        trend = _classify_trend(day_open, day_close, 0.35)

        sr_low, sr_high = prev_sr if prev_sr is not None else (day_open, day_open)
        band_ok = prev_sr is not None and (sr_high - sr_low) >= min_sr_band_pts

        vol_hist: deque[float] = deque(maxlen=20)
        spot_closes: list[float] = []
        ema9: float | None = None
        k9 = 2.0 / 10.0

        cur_5m_bucket: int | None = None
        cur_5m_open: float | None = None
        last_5m_dir = "NEUTRAL"

        pos: ActiveTrade | None = None
        locked_zones: set[str] = set()
        zone_counts: dict[str, int] = {}
        day_trade_count = 0
        last_exit_dt: datetime | None = None

        for ts in common_ts:
            dt = datetime.fromisoformat(ts)
            dt = dt.astimezone(IST) if dt.tzinfo else dt.replace(tzinfo=IST)
            s_o, s_h, s_l, s_c = (
                float(spot_map[ts][1]),
                float(spot_map[ts][2]),
                float(spot_map[ts][3]),
                float(spot_map[ts][4]),
            )
            f_o, f_h, f_l, f_c, f_v = (
                float(fut_map[ts][1]),
                float(fut_map[ts][2]),
                float(fut_map[ts][3]),
                float(fut_map[ts][4]),
                float(fut_map[ts][5]),
            )

            avg_v = (sum(vol_hist) / len(vol_hist)) if vol_hist else f_v
            rvol = (f_v / avg_v) if avg_v > 0 else 1.0
            vol_hist.append(f_v)

            spot_closes.append(s_c)
            ema9 = s_c if ema9 is None else (s_c * k9 + ema9 * (1.0 - k9))

            bucket = (dt.hour * 60 + dt.minute) // 5
            if cur_5m_bucket != bucket:
                if cur_5m_open is not None and len(spot_closes) >= 2:
                    prev_c = spot_closes[-2]
                    last_5m_dir = "BULL" if prev_c > cur_5m_open else ("BEAR" if prev_c < cur_5m_open else "NEUTRAL")
                cur_5m_bucket = bucket
                cur_5m_open = s_o

            # --- Manage open position ---
            if pos is not None:
                if is_opt:
                    assert pos.expiry is not None and pos.opt_type is not None
                    mins_left = max((15 * 60 + 30) - (dt.hour * 60 + dt.minute), 0)
                    dte_days = max((pos.expiry - day_date).days, 0) + mins_left / (375.0)
                    t_yrs = dte_days / 365.0
                    opt_c = bs_option_price(s_c, pos.strike, t_yrs, pos.opt_type)
                    opt_h = bs_option_price(s_h if pos.opt_type == "CE" else s_l, pos.strike, t_yrs, pos.opt_type)
                    opt_l = bs_option_price(s_l if pos.opt_type == "CE" else s_h, pos.strike, t_yrs, pos.opt_type)
                    px_o, px_h, px_l, px_c = opt_c, max(opt_h, opt_c), min(opt_l, opt_c), opt_c
                    # Options are always LONG (buying CE or PE)
                    is_long_trade = True
                else:
                    px_o, px_h, px_l, px_c = f_o, f_h, f_l, f_c
                    is_long_trade = pos.side == "LONG"

                exit_reason: str | None = None
                exit_px = px_c
                if dt.time() >= square_off:
                    exit_reason = "SQUAREOFF"
                    exit_px = px_c
                elif is_long_trade:
                    if px_l <= pos.stop_px:
                        exit_reason = pos.stage if pos.stage != "INITIAL" else "SL"
                        exit_px = px_o if px_o <= pos.stop_px else pos.stop_px
                    elif px_h >= pos.target_px:
                        exit_reason = "TARGET"
                        exit_px = px_o if px_o >= pos.target_px else pos.target_px
                    else:
                        if px_h > pos.peak_px:
                            pos.peak_px = px_h
                        if px_h >= pos.t2_px and pos.stage != "SL_TRAIL_T3":
                            pos.stage = "SL_TRAIL_T2"
                        if pos.stage != "SL_TRAIL_T3" and px_h >= pos.t3_mod_trigger_px:
                            pos.target_px = tick_round(pos.entry_px * (1.0 + t3_ext_pct))
                            pos.stop_px = max(pos.stop_px, tick_floor(pos.peak_px * (1.0 - trail_pct)))
                            pos.stage = "SL_TRAIL_T3"
                        elif pos.stage == "INITIAL" and px_h >= pos.pre_t1_trigger_px:
                            pos.stop_px = max(pos.stop_px, tick_floor(pos.peak_px * (1.0 - trail_pct)))
                            pos.stage = "SL_TRAIL_T1"
                        elif pos.stage in ("SL_TRAIL_T1", "SL_TRAIL_T2", "SL_TRAIL_T3"):
                            pos.stop_px = max(pos.stop_px, tick_floor(pos.peak_px * (1.0 - trail_pct)))
                else:
                    if px_h >= pos.stop_px:
                        exit_reason = pos.stage if pos.stage != "INITIAL" else "SL"
                        exit_px = px_o if px_o >= pos.stop_px else pos.stop_px
                    elif px_l <= pos.target_px:
                        exit_reason = "TARGET"
                        exit_px = px_o if px_o <= pos.target_px else pos.target_px
                    else:
                        if px_l < pos.peak_px:
                            pos.peak_px = px_l
                        if px_l <= pos.t2_px and pos.stage != "SL_TRAIL_T3":
                            pos.stage = "SL_TRAIL_T2"
                        if pos.stage != "SL_TRAIL_T3" and px_l <= pos.t3_mod_trigger_px:
                            pos.target_px = tick_round(pos.entry_px * (1.0 - t3_ext_pct))
                            pos.stop_px = min(pos.stop_px, tick_ceil(pos.peak_px * (1.0 + trail_pct)))
                            pos.stage = "SL_TRAIL_T3"
                        elif pos.stage == "INITIAL" and px_l <= pos.pre_t1_trigger_px:
                            pos.stop_px = min(pos.stop_px, tick_ceil(pos.peak_px * (1.0 + trail_pct)))
                            pos.stage = "SL_TRAIL_T1"
                        elif pos.stage in ("SL_TRAIL_T1", "SL_TRAIL_T2", "SL_TRAIL_T3"):
                            pos.stop_px = min(pos.stop_px, tick_ceil(pos.peak_px * (1.0 + trail_pct)))

                if exit_reason is not None:
                    slip = spec.spread_pts / 2.0
                    fill_exit = (exit_px - slip) if is_long_trade else (exit_px + slip)
                    if is_opt:
                        fill_exit = max(0.05, fill_exit)
                    pts = (fill_exit - pos.entry_px) if is_long_trade else (pos.entry_px - fill_exit)
                    gross = round(pts * qty, 2)
                    net = round(gross - spec.fees_per_trade, 2)
                    if exit_reason in ("SL", "SL_TRAIL_T1", "SL_TRAIL_T2", "SL_TRAIL_T3"):
                        locked_zones.add(pos.zone)
                    last_exit_dt = dt
                    day_trade_count += 1
                    trades.append(
                        {
                            "session_date": day_str,
                            "market_trend": trend,
                            "side": pos.side,
                            "exit_reason": exit_reason,
                            "gross_pnl_inr": gross,
                            "est_fees_inr": spec.fees_per_trade,
                            "net_pnl_inr": net,
                        }
                    )
                    pos = None
                continue

            # --- Entry checks ---
            if not band_ok or f_v <= 0 or rvol < min_rvol:
                continue
            t_now = dt.time()
            if t_now < entry_start or t_now > entry_end:
                continue
            if day_trade_count >= daily_trades_cap:
                continue
            if last_exit_dt is not None and (dt - last_exit_dt).total_seconds() / 60.0 < cooldown_minutes:
                continue

            side: Literal["LONG", "SHORT"] | None = None
            zone = ""
            if s_c >= sr_high + buf_pts and last_5m_dir == "BULL":
                side, zone = "LONG", f"R1_{sr_high:.2f}"
            elif s_c <= sr_low - buf_pts and last_5m_dir == "BEAR":
                side, zone = "SHORT", f"S1_{sr_low:.2f}"

            if not side or zone in locked_zones or zone_counts.get(zone, 0) >= max_trades_per_zone:
                continue

            if spec.use_ema and ema9 is not None and s_c > 0:
                if (abs(s_c - ema9) / s_c) <= ema_proximity_pct:
                    continue

            if spec.use_rsi:
                rsi_val = _compute_rsi(spot_closes, 14)
                if side == "LONG" and rsi_val >= rsi_overbought:
                    continue
                if side == "SHORT" and rsi_val <= rsi_oversold:
                    continue

            zone_counts[zone] = zone_counts.get(zone, 0) + 1
            slip = spec.spread_pts / 2.0

            if is_opt:
                opt_type: Literal["CE", "PE"] = "CE" if side == "LONG" else "PE"
                strike = round(s_c / 50.0) * 50.0
                expiry = _next_weekly_expiry(day_date)
                mins_left = max((15 * 60 + 30) - (dt.hour * 60 + dt.minute), 0)
                t_yrs = (max((expiry - day_date).days, 0) + mins_left / 375.0) / 365.0
                entry_px = tick_round(bs_option_price(s_c, strike, t_yrs, opt_type) + slip)
                sl = tick_floor(entry_px * (1.0 - initial_sl_pct))
                t1 = tick_round(entry_px * (1.0 + t1_pct))
                t2 = tick_round(entry_px * (1.0 + t2_pct))
                t3 = tick_round(entry_px * (1.0 + t3_pct))
                pre_t1 = entry_px * (1.0 + pre_t1_pct)
                t3_mod = t3 * (1.0 - t3_mod_below_pct)
                pos = ActiveTrade(
                    side=side,
                    zone=zone,
                    entry_ts=dt,
                    entry_px=entry_px,
                    stop_px=sl,
                    target_px=t3,
                    t1_px=t1,
                    t2_px=t2,
                    t3_px=t3,
                    pre_t1_trigger_px=pre_t1,
                    t3_mod_trigger_px=t3_mod,
                    peak_px=entry_px,
                    strike=strike,
                    expiry=expiry,
                    opt_type=opt_type,
                )
            else:
                entry_px = (f_c + slip) if side == "LONG" else (f_c - slip)
                if side == "LONG":
                    sl = tick_floor(entry_px * (1.0 - initial_sl_pct))
                    t1 = tick_round(entry_px * (1.0 + t1_pct))
                    t2 = tick_round(entry_px * (1.0 + t2_pct))
                    t3 = tick_round(entry_px * (1.0 + t3_pct))
                    pre_t1 = entry_px * (1.0 + pre_t1_pct)
                    t3_mod = t3 * (1.0 - t3_mod_below_pct)
                else:
                    sl = tick_ceil(entry_px * (1.0 + initial_sl_pct))
                    t1 = tick_round(entry_px * (1.0 - t1_pct))
                    t2 = tick_round(entry_px * (1.0 - t2_pct))
                    t3 = tick_round(entry_px * (1.0 - t3_pct))
                    pre_t1 = entry_px * (1.0 - pre_t1_pct)
                    t3_mod = t3 * (1.0 + t3_mod_below_pct)
                pos = ActiveTrade(
                    side=side,
                    zone=zone,
                    entry_ts=dt,
                    entry_px=entry_px,
                    stop_px=sl,
                    target_px=t3,
                    t1_px=t1,
                    t2_px=t2,
                    t3_px=t3,
                    pre_t1_trigger_px=pre_t1,
                    t3_mod_trigger_px=t3_mod,
                    peak_px=entry_px,
                )

        prev_sr = (day_low, day_high)

    n = len(trades)
    wins = sum(1 for t in trades if t["net_pnl_inr"] > 0)
    gross_sum = round(sum(t["gross_pnl_inr"] for t in trades), 2)
    fees_sum = round(sum(t["est_fees_inr"] for t in trades), 2)
    net_sum = round(sum(t["net_pnl_inr"] for t in trades), 2)
    by_reason = defaultdict(int)
    for t in trades:
        by_reason[t["exit_reason"]] += 1

    return {
        "strategy": spec.name,
        "mode": spec.mode,
        "ema_filter": spec.use_ema,
        "rsi_filter": spec.use_rsi,
        "trades": n,
        "wins": wins,
        "win_rate_pct": round((wins / n) * 100.0, 2) if n else 0.0,
        "sl_hits": by_reason["SL"],
        "t1_trail_hits": by_reason["SL_TRAIL_T1"],
        "t2_trail_hits": by_reason["SL_TRAIL_T2"],
        "t3_trail_hits": by_reason["SL_TRAIL_T3"],
        "target_hits": by_reason["TARGET"],
        "gross_pnl_inr": gross_sum,
        "est_fees_inr": fees_sum,
        "net_pnl_inr": net_sum,
    }


def main() -> None:
    load_dotenv_if_present(REPO_ROOT / ".env")
    token = (
        os.getenv("UPSTOX_PAPER_TOKEN")
        or os.getenv("UPSTOX_LIVE_ACCESS_TOKEN")
        or os.getenv("UPSTOX_ACCESS_TOKEN")
        or ""
    ).strip()
    fut_key = (os.getenv("UPSTOX_FUT_KEY") or DEFAULT_FUT_KEY).strip()

    end_d = date(2026, 12, 25)
    start_d = date(2025, 12, 25)
    out_dir = REPO_ROOT / "sr_strategy" / "runs" / "backtest_1y_v2"
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"[5-STRAT] Fetching NIFTY 50 Spot + Futures 1m bars ({start_d}..{end_d})...")
    spot_by_day = fetch_spot_1m_candles(token, start_d, end_d)
    fut_by_day = fetch_futures_1m_candles(token, fut_key, start_d, end_d)
    print(f"[5-STRAT] Days loaded: Spot={len(spot_by_day)}, Futures={len(fut_by_day)}\n")

    specs = [
        StrategySpec("1_fut_ema_rsi", "FUTURES", use_ema=True, use_rsi=True, fees_per_trade=145.0, spread_pts=1.0),
        StrategySpec("2_opt_none", "OPTIONS", use_ema=False, use_rsi=False, fees_per_trade=55.0, spread_pts=0.5),
        StrategySpec("3_opt_rsi_only", "OPTIONS", use_ema=False, use_rsi=True, fees_per_trade=55.0, spread_pts=0.5),
        StrategySpec("4_opt_ema_only", "OPTIONS", use_ema=True, use_rsi=False, fees_per_trade=55.0, spread_pts=0.5),
        StrategySpec("5_opt_ema_rsi", "OPTIONS", use_ema=True, use_rsi=True, fees_per_trade=55.0, spread_pts=0.5),
    ]

    results = [simulate_strategy(spot_by_day, fut_by_day, s) for s in specs]

    comp_csv = out_dir / "compare_5_strategies_1y.csv"
    with comp_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(results[0].keys()))
        w.writeheader()
        w.writerows(results)

    print(f"{'Strategy':16s} | {'Mode':7s} | {'EMA':5s} | {'RSI':5s} | {'N':>3s} | {'WR%':>6s} | {'Gross':>11s} | {'Fees':>9s} | {'Net PnL':>11s}")
    print("-" * 96)
    for r in results:
        print(
            f"{r['strategy']:16s} | {r['mode']:7s} | {str(r['ema_filter']):5s} | {str(r['rsi_filter']):5s} | "
            f"{r['trades']:3d} | {r['win_rate_pct']:6.2f} | {r['gross_pnl_inr']:11,.2f} | {r['est_fees_inr']:9,.2f} | {r['net_pnl_inr']:11,.2f}"
        )
    print(f"\nSaved: {comp_csv}")


if __name__ == "__main__":
    main()
