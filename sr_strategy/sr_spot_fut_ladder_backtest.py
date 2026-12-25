from __future__ import annotations

import csv
import math
import os
import sys
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sr_strategy.paper_runner import DEFAULT_FUT_KEY, load_dotenv_if_present  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
API_BASE = "https://api.upstox.com"
SPOT_KEY = "NSE_INDEX|Nifty 50"
TICK = Decimal("0.05")


def tick_floor(value: float | Decimal, tick: Decimal = TICK) -> float:
    d = value if isinstance(value, Decimal) else Decimal(str(value))
    return float(((d / tick).to_integral_value(rounding=ROUND_FLOOR) * tick).quantize(tick))


def tick_ceil(value: float | Decimal, tick: Decimal = TICK) -> float:
    d = value if isinstance(value, Decimal) else Decimal(str(value))
    return float(((d / tick).to_integral_value(rounding=ROUND_CEILING) * tick).quantize(tick))


def tick_round(value: float | Decimal, tick: Decimal = TICK) -> float:
    d = value if isinstance(value, Decimal) else Decimal(str(value))
    return float(((d / tick).to_integral_value(rounding=ROUND_HALF_UP) * tick).quantize(tick))


@dataclass(frozen=True)
class LadderConfig:
    capital_inr: float = 250_000.0
    daily_loss_cap_pct: float = 0.015       # 1.5% = -3,750 on 250,000
    daily_trades_cap: int = 5
    max_trades_per_zone: int = 2
    cooldown_minutes: int = 10
    qty: int = 65                           # 1 lot NIFTY
    entry_start: dtime = dtime(9, 45)
    entry_end: dtime = dtime(15, 0)
    square_off: dtime = dtime(15, 14)

    # S/R & signal filters (on NIFTY 50 spot + futures volume)
    buf_pts: float = 8.0
    min_sr_band_pts: float = 20.0
    min_rvol: float = 1.0
    rvol_lookback: int = 20
    ema_proximity_pct: float = 0.0015       # Skip entry when spot is within 0.15% of EMA9 (~38 pts)
    spread_pts: float = 1.0
    est_fees_per_trade: float = 145.0

    # Scaled percentage ladder for NIFTY Futures (~25pt SL, ~25/50/75pt T1/T2/T3, ~20pt dynamic trail)
    enable_headroom_cap: bool = False
    initial_sl_pct: float = 0.0010          # -0.10% (~25 pts at 25,000)
    t1_pct: float = 0.0010                  # +0.10% (~25 pts)
    t2_pct: float = 0.0020                  # +0.20% (~50 pts)
    t3_pct: float = 0.0030                  # +0.30% (~75 pts)
    pre_t1_trigger_pct: float = 0.0008      # +0.08% (~20 pts, 80% of T1)
    t3_modify_below_pct: float = 0.0002     # 0.02% below T3
    t3_extended_pct: float = 0.0050         # +0.50% (~125 pts)
    dynamic_trail_pct: float = 0.0008       # 0.08% dynamic trail from peak (~20 pts)

    # Market trend classification threshold (day close vs open)
    trend_threshold_pct: float = 0.35


@dataclass
class OpenPosition:
    trade_id: str
    side: Literal["LONG", "SHORT"]
    zone: str
    entry_ts: datetime
    entry_spot_px: float
    entry_fill_px: float
    stop_px: float
    target_px: float
    t1_px: float
    t2_px: float
    t3_px: float
    pre_t1_trigger_px: float
    t3_modify_trigger_px: float
    peak_px: float
    stage: str = "INITIAL"                  # INITIAL | SL_TRAIL_T1 | SL_TRAIL_T2 | SL_TRAIL_T3
    rvol_fut: float = 1.0
    ema9: float = 0.0
    rsi14: float = 50.0
    milestones: list[str] = field(default_factory=list)


def _headers(token: str) -> dict[str, str]:
    return {"Accept": "application/json", "Authorization": f"Bearer {token}"}


def fetch_spot_1m_candles(token: str, start_d: date, end_d: date, chunk_days: int = 25) -> dict[str, dict[str, list[Any]]]:
    h = _headers(token)
    qk = quote(SPOT_KEY, safe="")
    by_day: dict[str, dict[str, list[Any]]] = defaultdict(dict)
    cur = start_d
    while cur <= end_d:
        cur_end = min(cur + timedelta(days=chunk_days - 1), end_d)
        url = f"{API_BASE}/v3/historical-candle/{qk}/minutes/1/{cur_end.isoformat()}/{cur.isoformat()}"
        r = requests.get(url, headers=h, timeout=30)
        if r.status_code == 200:
            for row in r.json().get("data", {}).get("candles", []):
                ts = str(row[0])
                by_day[ts[:10]][ts] = row[:6]
        cur = cur_end + timedelta(days=1)

    ri = requests.get(f"{API_BASE}/v3/historical-candle/intraday/{qk}/minutes/1", headers=h, timeout=20)
    if ri.status_code == 200:
        for row in ri.json().get("data", {}).get("candles", []):
            ts = str(row[0])
            d_str = ts[:10]
            if start_d.isoformat() <= d_str <= end_d.isoformat():
                by_day[d_str][ts] = row[:6]
    return by_day


def fetch_futures_1m_candles(token: str, fut_key: str, start_d: date, end_d: date) -> dict[str, dict[str, list[Any]]]:
    h = _headers(token)
    r = requests.get(
        f"{API_BASE}/v2/expired-instruments/expiries",
        params={"instrument_key": SPOT_KEY},
        headers=h,
        timeout=20,
    )
    r.raise_for_status()
    all_exps = sorted(r.json().get("data", []))
    by_month: dict[str, str] = {}
    for e in all_exps:
        by_month[e[:7]] = e

    contracts: list[dict[str, Any]] = []
    for ym in sorted(by_month.keys()):
        exp_str = by_month[ym]
        exp_d = date.fromisoformat(exp_str)
        if exp_d < start_d or exp_d > end_d:
            continue
        cr = requests.get(
            f"{API_BASE}/v2/expired-instruments/future/contract",
            params={"instrument_key": SPOT_KEY, "expiry_date": exp_str},
            headers=h,
            timeout=20,
        )
        if cr.status_code == 200 and cr.json().get("data"):
            contracts.append(cr.json()["data"][0])

    by_day: dict[str, dict[str, list[Any]]] = defaultdict(dict)
    prev_end = start_d - timedelta(days=1)
    for c in contracts:
        exp_d = date.fromisoformat(c["expiry"])
        win_start = max(start_d, prev_end + timedelta(days=1))
        win_end = min(end_d, exp_d)
        if win_start > win_end:
            continue
        qk = quote(c["instrument_key"], safe="")
        cur = win_start
        while cur <= win_end:
            cur_end = min(cur + timedelta(days=24), win_end)
            url = f"{API_BASE}/v2/expired-instruments/historical-candle/{qk}/1minute/{cur_end.isoformat()}/{cur.isoformat()}"
            rr = requests.get(url, headers=h, timeout=30)
            if rr.status_code == 200:
                for row in rr.json().get("data", {}).get("candles", []):
                    ts = str(row[0])
                    by_day[ts[:10]][ts] = row[:6]
            cur = cur_end + timedelta(days=1)
        prev_end = win_end

    if prev_end < end_d:
        win_start = prev_end + timedelta(days=1)
        qk = quote(fut_key, safe="")
        rh = requests.get(f"{API_BASE}/v3/historical-candle/{qk}/minutes/1/{end_d.isoformat()}/{win_start.isoformat()}", headers=h, timeout=30)
        if rh.status_code == 200:
            for row in rh.json().get("data", {}).get("candles", []):
                ts = str(row[0])
                by_day[ts[:10]][ts] = row[:6]
        ri = requests.get(f"{API_BASE}/v3/historical-candle/intraday/{qk}/minutes/1", headers=h, timeout=20)
        if ri.status_code == 200:
            for row in ri.json().get("data", {}).get("candles", []):
                ts = str(row[0])
                if win_start.isoformat() <= ts[:10] <= end_d.isoformat():
                    by_day[ts[:10]][ts] = row[:6]

    return by_day


def _classify_trend(open_px: float, close_px: float, threshold_pct: float) -> str:
    if open_px <= 0:
        return "SIDEWAYS"
    chg_pct = ((close_px - open_px) / open_px) * 100.0
    if chg_pct >= threshold_pct:
        return "BULLISH"
    if chg_pct <= -threshold_pct:
        return "BEARISH"
    return "SIDEWAYS"


def _compute_rsi(closes: list[float], period: int = 14) -> float:
    if len(closes) < period + 1:
        return 50.0
    gains = 0.0
    losses = 0.0
    for i in range(-period, 0):
        diff = closes[i] - closes[i - 1]
        if diff >= 0:
            gains += diff
        else:
            losses += -diff
    if losses == 0:
        return 100.0 if gains > 0 else 50.0
    rs = gains / losses
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def run_backtest(
    spot_by_day: dict[str, dict[str, list[Any]]],
    fut_by_day: dict[str, dict[str, list[Any]]],
    cfg: LadderConfig,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    days = sorted(set(spot_by_day.keys()) & set(fut_by_day.keys()))
    daily_rows: list[dict[str, Any]] = []
    all_trades: list[dict[str, Any]] = []

    loss_cap = -cfg.capital_inr * cfg.daily_loss_cap_pct
    prev_sr: tuple[float, float] | None = None
    cum_pnl = 0.0

    for day_str in days:
        spot_map = spot_by_day[day_str]
        fut_map = fut_by_day[day_str]
        common_ts = sorted(set(spot_map.keys()) & set(fut_map.keys()))
        if len(common_ts) < 20:
            continue

        day_open = float(spot_map[common_ts[0]][1])
        day_close = float(spot_map[common_ts[-1]][4])
        day_high = max(float(spot_map[ts][2]) for ts in common_ts)
        day_low = min(float(spot_map[ts][3]) for ts in common_ts)
        trend = _classify_trend(day_open, day_close, cfg.trend_threshold_pct)

        # Carry previous session's 1d high/low S/R band into this session (no look-ahead)
        sr_low, sr_high = prev_sr if prev_sr is not None else (day_open, day_open)
        band_ok = prev_sr is not None and (sr_high - sr_low) >= cfg.min_sr_band_pts

        vol_hist: deque[float] = deque(maxlen=cfg.rvol_lookback)
        spot_closes: list[float] = []
        ema9: float | None = None
        k9 = 2.0 / 10.0

        # 5-minute confirmation tracker
        cur_5m_bucket: int | None = None
        cur_5m_open: float | None = None
        last_5m_dir = "NEUTRAL"

        pos: OpenPosition | None = None
        locked_zones: set[str] = set()
        zone_counts: dict[str, int] = {}
        day_trades: list[dict[str, Any]] = []
        day_realized = 0.0
        last_exit_dt: datetime | None = None
        halted = False
        seq = 0

        for ts in common_ts:
            dt = datetime.fromisoformat(ts)
            dt = dt.astimezone(IST) if dt.tzinfo else dt.replace(tzinfo=IST)
            s_row = spot_map[ts]
            f_row = fut_map[ts]

            s_o, s_h, s_l, s_c = float(s_row[1]), float(s_row[2]), float(s_row[3]), float(s_row[4])
            f_o, f_h, f_l, f_c, f_v = float(f_row[1]), float(f_row[2]), float(f_row[3]), float(f_row[4]), float(f_row[5])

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
                exit_reason: str | None = None
                exit_px = f_c
                t_now = dt.time()

                if t_now >= cfg.square_off:
                    exit_reason = "SQUAREOFF"
                    exit_px = f_c
                elif pos.side == "LONG":
                    if f_l <= pos.stop_px:
                        exit_reason = pos.stage if pos.stage != "INITIAL" else "SL"
                        exit_px = f_o if f_o <= pos.stop_px else pos.stop_px
                    elif f_h >= pos.target_px:
                        exit_reason = "TARGET"
                        exit_px = f_o if f_o >= pos.target_px else pos.target_px
                    else:
                        if f_h > pos.peak_px:
                            pos.peak_px = f_h
                        if f_h >= pos.t1_px and "T1" not in pos.milestones:
                            pos.milestones.append("T1")
                        if f_h >= pos.t2_px and "T2" not in pos.milestones:
                            pos.milestones.append("T2")
                            pos.stage = "SL_TRAIL_T2"
                        # Post-T3 trigger (98% of T3 -> 127.4 on 100): target -> +50% of entry, SL -> 8% below LTP
                        if pos.stage != "SL_TRAIL_T3" and f_h >= pos.t3_modify_trigger_px:
                            pos.target_px = tick_round(pos.entry_fill_px * (1.0 + cfg.t3_extended_pct))
                            new_sl = tick_floor(pos.peak_px * (1.0 - cfg.dynamic_trail_pct))
                            pos.stop_px = max(pos.stop_px, new_sl)
                            pos.stage = "SL_TRAIL_T3"
                        # Pre-T1 trigger (+8% of entry -> 108 on 100): SL -> 8% below LTP (99.35 on 108)
                        elif pos.stage == "INITIAL" and f_h >= pos.pre_t1_trigger_px:
                            new_sl = tick_floor(pos.peak_px * (1.0 - cfg.dynamic_trail_pct))
                            pos.stop_px = max(pos.stop_px, new_sl)
                            pos.stage = "SL_TRAIL_T1"
                        # Dynamic 8% trail once trailing is active
                        elif pos.stage in ("SL_TRAIL_T1", "SL_TRAIL_T2", "SL_TRAIL_T3"):
                            new_sl = tick_floor(pos.peak_px * (1.0 - cfg.dynamic_trail_pct))
                            pos.stop_px = max(pos.stop_px, new_sl)
                else:  # SHORT (symmetric % ladder)
                    if f_h >= pos.stop_px:
                        exit_reason = pos.stage if pos.stage != "INITIAL" else "SL"
                        exit_px = f_o if f_o >= pos.stop_px else pos.stop_px
                    elif f_l <= pos.target_px:
                        exit_reason = "TARGET"
                        exit_px = f_o if f_o <= pos.target_px else pos.target_px
                    else:
                        if f_l < pos.peak_px:
                            pos.peak_px = f_l
                        if f_l <= pos.t1_px and "T1" not in pos.milestones:
                            pos.milestones.append("T1")
                        if f_l <= pos.t2_px and "T2" not in pos.milestones:
                            pos.milestones.append("T2")
                            pos.stage = "SL_TRAIL_T2"
                        if pos.stage != "SL_TRAIL_T3" and f_l <= pos.t3_modify_trigger_px:
                            pos.target_px = tick_round(pos.entry_fill_px * (1.0 - cfg.t3_extended_pct))
                            new_sl = tick_ceil(pos.peak_px * (1.0 + cfg.dynamic_trail_pct))
                            pos.stop_px = min(pos.stop_px, new_sl)
                            pos.stage = "SL_TRAIL_T3"
                        elif pos.stage == "INITIAL" and f_l <= pos.pre_t1_trigger_px:
                            new_sl = tick_ceil(pos.peak_px * (1.0 + cfg.dynamic_trail_pct))
                            pos.stop_px = min(pos.stop_px, new_sl)
                            pos.stage = "SL_TRAIL_T1"
                        elif pos.stage in ("SL_TRAIL_T1", "SL_TRAIL_T2", "SL_TRAIL_T3"):
                            new_sl = tick_ceil(pos.peak_px * (1.0 + cfg.dynamic_trail_pct))
                            pos.stop_px = min(pos.stop_px, new_sl)

                if exit_reason is not None:
                    slip = cfg.spread_pts / 2.0
                    fill_exit = (exit_px - slip) if pos.side == "LONG" else (exit_px + slip)
                    pts = (fill_exit - pos.entry_fill_px) if pos.side == "LONG" else (pos.entry_fill_px - fill_exit)
                    gross = round(pts * cfg.qty, 2)
                    net = round(gross - cfg.est_fees_per_trade, 2)
                    day_realized = round(day_realized + net, 2)
                    if exit_reason in ("SL", "SL_TRAIL_T1", "SL_TRAIL_T2", "SL_TRAIL_T3"):
                        locked_zones.add(pos.zone)
                    if day_realized <= loss_cap:
                        halted = True
                    last_exit_dt = dt
                    day_trades.append(
                        {
                            "session_date": day_str,
                            "market_trend": trend,
                            "trade_id": pos.trade_id,
                            "side": pos.side,
                            "zone": pos.zone,
                            "entry_ts": pos.entry_ts.isoformat(),
                            "exit_ts": dt.isoformat(),
                            "entry_spot_px": round(pos.entry_spot_px, 2),
                            "entry_fill_px": round(pos.entry_fill_px, 2),
                            "exit_fill_px": round(fill_exit, 2),
                            "exit_reason": exit_reason,
                            "qty": cfg.qty,
                            "rvol_fut": round(pos.rvol_fut, 3),
                            "ema9_spot": round(pos.ema9, 2),
                            "rsi14_spot": pos.rsi14,
                            "gross_pnl_inr": gross,
                            "est_fees_inr": cfg.est_fees_per_trade,
                            "net_pnl_inr": net,
                        }
                    )
                    pos = None
                continue

            # --- Entry checks ---
            if halted or not band_ok or f_v <= 0 or rvol < cfg.min_rvol:
                continue
            t_now = dt.time()
            if t_now < cfg.entry_start or t_now > cfg.entry_end:
                continue
            if len(day_trades) >= cfg.daily_trades_cap:
                continue
            if last_exit_dt is not None and (dt - last_exit_dt).total_seconds() / 60.0 < cfg.cooldown_minutes:
                continue

            side: Literal["LONG", "SHORT"] | None = None
            zone = ""
            if s_c >= sr_high + cfg.buf_pts and last_5m_dir == "BULL":
                side, zone = "LONG", f"R1_{sr_high:.2f}"
            elif s_c <= sr_low - cfg.buf_pts and last_5m_dir == "BEAR":
                side, zone = "SHORT", f"S1_{sr_low:.2f}"

            if not side or zone in locked_zones or zone_counts.get(zone, 0) >= cfg.max_trades_per_zone:
                continue
            if ema9 is not None and s_c > 0 and (abs(s_c - ema9) / s_c) <= cfg.ema_proximity_pct:
                continue

            slip = cfg.spread_pts / 2.0
            fill_entry = (f_c + slip) if side == "LONG" else (f_c - slip)
            if cfg.enable_headroom_cap:
                worst_case_loss = cfg.qty * (fill_entry * cfg.initial_sl_pct + cfg.spread_pts) + cfg.est_fees_per_trade
                if (day_realized - worst_case_loss) < loss_cap:
                    continue

            seq += 1
            zone_counts[zone] = zone_counts.get(zone, 0) + 1
            if side == "LONG":
                sl = tick_floor(fill_entry * (1.0 - cfg.initial_sl_pct))
                t1 = tick_round(fill_entry * (1.0 + cfg.t1_pct))
                t2 = tick_round(fill_entry * (1.0 + cfg.t2_pct))
                t3 = tick_round(fill_entry * (1.0 + cfg.t3_pct))
                pre_t1 = fill_entry * (1.0 + cfg.pre_t1_trigger_pct)
                t3_mod = t3 * (1.0 - cfg.t3_modify_below_pct)
            else:
                sl = tick_ceil(fill_entry * (1.0 + cfg.initial_sl_pct))
                t1 = tick_round(fill_entry * (1.0 - cfg.t1_pct))
                t2 = tick_round(fill_entry * (1.0 - cfg.t2_pct))
                t3 = tick_round(fill_entry * (1.0 - cfg.t3_pct))
                pre_t1 = fill_entry * (1.0 - cfg.pre_t1_trigger_pct)
                t3_mod = t3 * (1.0 + cfg.t3_modify_below_pct)

            pos = OpenPosition(
                trade_id=f"V2-{day_str}-{seq:02d}",
                side=side,
                zone=zone,
                entry_ts=dt,
                entry_spot_px=s_c,
                entry_fill_px=fill_entry,
                stop_px=sl,
                target_px=t3,
                t1_px=t1,
                t2_px=t2,
                t3_px=t3,
                pre_t1_trigger_px=pre_t1,
                t3_modify_trigger_px=t3_mod,
                peak_px=fill_entry,
                stage="INITIAL",
                rvol_fut=rvol,
                ema9=ema9,
                rsi14=_compute_rsi(spot_closes, 14),
            )

        prev_sr = (day_low, day_high)
        wins = sum(1 for t in day_trades if t["net_pnl_inr"] > 0)
        losses = len(day_trades) - wins
        gross_sum = round(sum(t["gross_pnl_inr"] for t in day_trades), 2)
        fees_sum = round(sum(t["est_fees_inr"] for t in day_trades), 2)
        cum_pnl = round(cum_pnl + day_realized, 2)

        daily_rows.append(
            {
                "session_date": day_str,
                "market_trend": trend,
                "bars": len(common_ts),
                "trades": len(day_trades),
                "wins": wins,
                "losses": losses,
                "gross_pnl_inr": gross_sum,
                "est_fees_inr": fees_sum,
                "net_pnl_inr": day_realized,
                "cum_pnl_inr": cum_pnl,
                "locked_zones": ";".join(sorted(locked_zones)),
                "loss_cap_hit": halted,
            }
        )
        all_trades.extend(day_trades)

    return daily_rows, all_trades


def main() -> None:
    load_dotenv_if_present(REPO_ROOT / ".env")
    token = (
        os.getenv("UPSTOX_PAPER_TOKEN")
        or os.getenv("UPSTOX_LIVE_ACCESS_TOKEN")
        or os.getenv("UPSTOX_ACCESS_TOKEN")
        or ""
    ).strip()
    if not token:
        raise SystemExit("Missing UPSTOX_ACCESS_TOKEN in .env")

    fut_key = (os.getenv("UPSTOX_FUT_KEY") or DEFAULT_FUT_KEY).strip()
    end_d = date(2026, 12, 25)
    start_d = date(2025, 12, 25)
    out_dir = REPO_ROOT / "sr_strategy" / "runs" / "backtest_1y_v2"
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"[V2 1Y] Fetching NIFTY 50 Spot 1m bars ({start_d}..{end_d})...")
    spot_by_day = fetch_spot_1m_candles(token, start_d, end_d)
    print(f"[V2 1Y] Spot days loaded: {len(spot_by_day)}")

    print(f"[V2 1Y] Fetching NIFTY Futures 1m bars ({start_d}..{end_d})...")
    fut_by_day = fetch_futures_1m_candles(token, fut_key, start_d, end_d)
    print(f"[V2 1Y] Futures days loaded: {len(fut_by_day)}")

    cfg = LadderConfig()
    daily_rows, all_trades = run_backtest(spot_by_day, fut_by_day, cfg)

    daily_csv = out_dir / "daily_report_1y_v2.csv"
    with daily_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(daily_rows[0].keys()))
        w.writeheader()
        w.writerows(daily_rows)

    trades_csv = out_dir / "all_trades_1y_v2.csv"
    if all_trades:
        with trades_csv.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(all_trades[0].keys()))
            w.writeheader()
            w.writerows(all_trades)

    total_trades = len(all_trades)
    wins = sum(1 for t in all_trades if t["net_pnl_inr"] > 0)
    win_rate = round((wins / total_trades) * 100.0, 2) if total_trades else 0.0
    net_pnl = round(sum(t["net_pnl_inr"] for t in all_trades), 2)
    gross_pnl = round(sum(t["gross_pnl_inr"] for t in all_trades), 2)
    fees = round(sum(t["est_fees_inr"] for t in all_trades), 2)

    by_reason: dict[str, list[float]] = defaultdict(list)
    by_trend: dict[str, list[float]] = defaultdict(list)
    for t in all_trades:
        by_reason[t["exit_reason"]].append(t["net_pnl_inr"])
        by_trend[t["market_trend"]].append(t["net_pnl_inr"])

    print(f"\n[V2 1Y DONE] Days={len(daily_rows)} | Trades={total_trades} | Wins={wins} ({win_rate}%)")
    print(f"Gross=INR {gross_pnl:,.2f} | Fees=INR {fees:,.2f} | Net=INR {net_pnl:,.2f}")
    print("\nBy Exit Reason:")
    for r_key, vals in sorted(by_reason.items()):
        print(f"  {r_key:14s}: trades={len(vals):3d} | net=INR {sum(vals):,.2f} | avg=INR {sum(vals)/len(vals):,.2f}")
    print("\nBy Market Trend:")
    for tr_key, vals in sorted(by_trend.items()):
        print(f"  {tr_key:10s}: trades={len(vals):3d} | net=INR {sum(vals):,.2f} | avg=INR {sum(vals)/len(vals):,.2f}")
    print(f"\nDaily CSV: {daily_csv}")
    print(f"Trades CSV: {trades_csv}")


if __name__ == "__main__":
    main()
