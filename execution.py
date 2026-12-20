from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from datetime import datetime, time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
UTC = ZoneInfo("UTC")


def _to_ist(ts_value: str | datetime, assume_utc_if_naive: bool = False) -> datetime:
    dt = ts_value if isinstance(ts_value, datetime) else datetime.fromisoformat(str(ts_value))
    if dt.tzinfo is None:
        base_tz = UTC if assume_utc_if_naive else IST
        return dt.replace(tzinfo=base_tz)
    return dt.astimezone(IST)


def _parse_hhmm(value: str) -> time:
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Expected HH:MM time string, got: {value}")
    return time(int(parts[0]), int(parts[1]))


@dataclass
class Position:
    trade_id: str
    session_date: str
    option_type: str  # "CE" or "PE"
    zone_id: str
    entry_ts: str
    entry_price: float
    stop_price: float
    target_price: float
    best_price: float
    qty: int


@dataclass
class ClosedTrade:
    trade_id: str
    session_date: str
    option_type: str
    zone_id: str
    entry_ts: str
    exit_ts: str
    exit_reason: str  # "STOP", "TARGET", "TRAIL", "EOD_SQUAREOFF"
    entry_price: float
    exit_price: float
    qty: int
    gross_pts: float
    net_pts: float
    gross_pnl: float
    net_pnl: float


def _directional_points(option_type: str, entry_price: float, exit_price: float) -> float:
    if option_type == "CE":
        return exit_price - entry_price
    if option_type == "PE":
        return entry_price - exit_price
    raise ValueError(f"Unsupported option_type: {option_type}")


def simulate_executions(
    backtest_json_path: Path,
    output_path: Optional[Path] = None,
    qty_per_trade: int = 1,
    stop_pts: float = 35.0,
    target_pts: float = 70.0,
    trail_activation_pts: float = 40.0,
    trail_offset_pts: float = 20.0,
    slippage_pts_per_side: float = 1.5,
    fee_per_trade: float = 0.0,
    max_daily_loss: float = 5000.0,
    square_off_hhmm: str = "15:20",
    entry_cutoff_hhmm: str = "15:25",
    assume_utc_if_naive: bool = False,
    kill_switch: bool = False,
    lockout_zone_after_stop: bool = True,
    lockout_zone_after_trail: bool = False,
    zone_cooldown_minutes: float = 0.0,
    max_trades_per_zone: int = 0,
) -> Path:
    data = json.loads(backtest_json_path.read_text(encoding="utf-8"))
    candles: List[Dict[str, Any]] = data.get("candles", [])
    events: List[Dict[str, Any]] = data.get("events", [])

    square_off_t = _parse_hhmm(square_off_hhmm)
    entry_cutoff_t = _parse_hhmm(entry_cutoff_hhmm)

    candles_by_day: Dict[str, List[Dict[str, Any]]] = {}
    for c in candles:
        dt_ist = _to_ist(c["timestamp"], assume_utc_if_naive=assume_utc_if_naive)
        day = dt_ist.strftime("%Y-%m-%d")
        candles_by_day.setdefault(day, []).append(c)
    for day in candles_by_day:
        candles_by_day[day].sort(
            key=lambda x: _to_ist(x["timestamp"], assume_utc_if_naive=assume_utc_if_naive)
        )

    entries_by_day_ts: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    for ev in events:
        if ev.get("status") != "ELIGIBLE_ENTRY":
            continue
        dt_ist = _to_ist(ev["timestamp"], assume_utc_if_naive=assume_utc_if_naive)
        if (dt_ist.hour, dt_ist.minute) >= (entry_cutoff_t.hour, entry_cutoff_t.minute):
            continue
        day = dt_ist.strftime("%Y-%m-%d")
        entries_by_day_ts.setdefault(day, {}).setdefault(ev["timestamp"], []).append(ev)

    closed_trades: List[ClosedTrade] = []
    skipped_entries: List[Dict[str, Any]] = []
    trade_seq = 0

    for day in sorted(candles_by_day.keys()):
        day_candles = candles_by_day[day]
        day_entries = entries_by_day_ts.get(day, {})
        open_pos: Optional[Position] = None
        realized_day_pnl = 0.0
        day_halted = kill_switch
        stopped_zones_today: Set[str] = set()
        trailed_zones_today: Set[str] = set()
        last_zone_exit_ts: Dict[str, datetime] = {}
        zone_trade_counts: Dict[str, int] = {}

        def close_position(pos: Position, exit_ts: str, raw_exit_price: float, reason: str) -> None:
            nonlocal realized_day_pnl
            if pos.option_type == "CE":
                adj_entry = pos.entry_price + slippage_pts_per_side
                adj_exit = raw_exit_price - slippage_pts_per_side
            else:
                adj_entry = pos.entry_price - slippage_pts_per_side
                adj_exit = raw_exit_price + slippage_pts_per_side

            gross_pts = _directional_points(pos.option_type, pos.entry_price, raw_exit_price)
            net_pts = _directional_points(pos.option_type, adj_entry, adj_exit)
            gross_pnl = gross_pts * pos.qty
            net_pnl = (net_pts * pos.qty) - fee_per_trade
            realized_day_pnl += net_pnl

            if pos.zone_id:
                last_zone_exit_ts[pos.zone_id] = _to_ist(exit_ts, assume_utc_if_naive=assume_utc_if_naive)
                if reason == "STOP" and lockout_zone_after_stop:
                    stopped_zones_today.add(pos.zone_id)
                if reason == "TRAIL" and lockout_zone_after_trail:
                    trailed_zones_today.add(pos.zone_id)

            closed_trades.append(
                ClosedTrade(
                    trade_id=pos.trade_id,
                    session_date=pos.session_date,
                    option_type=pos.option_type,
                    zone_id=pos.zone_id,
                    entry_ts=pos.entry_ts,
                    exit_ts=exit_ts,
                    exit_reason=reason,
                    entry_price=round(pos.entry_price, 2),
                    exit_price=round(raw_exit_price, 2),
                    qty=pos.qty,
                    gross_pts=round(gross_pts, 2),
                    net_pts=round(net_pts, 2),
                    gross_pnl=round(gross_pnl, 2),
                    net_pnl=round(net_pnl, 2),
                )
            )

        for bar in day_candles:
            ts_str = str(bar["timestamp"])
            dt_ist = _to_ist(ts_str, assume_utc_if_naive=assume_utc_if_naive)
            bar_t = (dt_ist.hour, dt_ist.minute)
            high = float(bar["h"])
            low = float(bar["l"])
            close = float(bar["c"])

            if open_pos is not None:
                exit_reason: Optional[str] = None
                exit_price: Optional[float] = None

                if bar_t >= (square_off_t.hour, square_off_t.minute):
                    exit_reason = "EOD_SQUAREOFF"
                    exit_price = close
                elif open_pos.option_type == "CE":
                    open_pos.best_price = max(open_pos.best_price, high)
                    if open_pos.best_price - open_pos.entry_price >= trail_activation_pts:
                        trail_stop = open_pos.best_price - trail_offset_pts
                        open_pos.stop_price = max(open_pos.stop_price, trail_stop)

                    if low <= open_pos.stop_price:
                        exit_reason = "TRAIL" if open_pos.stop_price > (open_pos.entry_price - stop_pts) else "STOP"
                        exit_price = open_pos.stop_price
                    elif high >= open_pos.target_price:
                        exit_reason = "TARGET"
                        exit_price = open_pos.target_price
                else:
                    open_pos.best_price = min(open_pos.best_price, low)
                    if open_pos.entry_price - open_pos.best_price >= trail_activation_pts:
                        trail_stop = open_pos.best_price + trail_offset_pts
                        open_pos.stop_price = min(open_pos.stop_price, trail_stop)

                    if high >= open_pos.stop_price:
                        exit_reason = "TRAIL" if open_pos.stop_price < (open_pos.entry_price + stop_pts) else "STOP"
                        exit_price = open_pos.stop_price
                    elif low <= open_pos.target_price:
                        exit_reason = "TARGET"
                        exit_price = open_pos.target_price

                if exit_reason is not None and exit_price is not None:
                    close_position(open_pos, ts_str, exit_price, exit_reason)
                    open_pos = None

            if realized_day_pnl <= -abs(max_daily_loss):
                day_halted = True

            if bar_t >= (entry_cutoff_t.hour, entry_cutoff_t.minute):
                continue

            bar_entries = day_entries.get(ts_str, [])
            for ev in bar_entries:
                zone_id = str(ev.get("zone_id", ""))
                if day_halted:
                    skipped_entries.append({**ev, "skip_reason": "KILL_SWITCH_OR_DAILY_LOSS_CAP"})
                    continue
                if open_pos is not None:
                    skipped_entries.append({**ev, "skip_reason": "POSITION_ALREADY_OPEN"})
                    continue
                if lockout_zone_after_stop and zone_id and zone_id in stopped_zones_today:
                    skipped_entries.append({**ev, "skip_reason": "ZONE_LOCKED_AFTER_STOP"})
                    continue
                if lockout_zone_after_trail and zone_id and zone_id in trailed_zones_today:
                    skipped_entries.append({**ev, "skip_reason": "ZONE_LOCKED_AFTER_TRAIL"})
                    continue
                if zone_cooldown_minutes > 0 and zone_id and zone_id in last_zone_exit_ts:
                    elapsed_min = (dt_ist - last_zone_exit_ts[zone_id]).total_seconds() / 60.0
                    if elapsed_min < zone_cooldown_minutes:
                        skipped_entries.append({**ev, "skip_reason": "ZONE_COOLDOWN"})
                        continue
                if max_trades_per_zone > 0 and zone_id and zone_trade_counts.get(zone_id, 0) >= max_trades_per_zone:
                    skipped_entries.append({**ev, "skip_reason": "MAX_TRADES_PER_ZONE"})
                    continue

                trade_seq += 1
                opt_type = str(ev["option_type"])
                entry_px = float(ev.get("spot_price", close))
                if opt_type == "CE":
                    stop_px = entry_px - stop_pts
                    target_px = entry_px + target_pts
                else:
                    stop_px = entry_px + stop_pts
                    target_px = entry_px - target_pts

                if zone_id:
                    zone_trade_counts[zone_id] = zone_trade_counts.get(zone_id, 0) + 1

                open_pos = Position(
                    trade_id=f"T{trade_seq:04d}",
                    session_date=day,
                    option_type=opt_type,
                    zone_id=zone_id,
                    entry_ts=ts_str,
                    entry_price=entry_px,
                    stop_price=stop_px,
                    target_price=target_px,
                    best_price=entry_px,
                    qty=qty_per_trade,
                )
                break

        if open_pos is not None:
            last_bar = day_candles[-1]
            close_position(open_pos, str(last_bar["timestamp"]), float(last_bar["c"]), "EOD_SQUAREOFF")

    if output_path is None:
        output_path = backtest_json_path.with_name(f"{backtest_json_path.stem}_executions.json")

    total_net_pnl = round(sum(t.net_pnl for t in closed_trades), 2)
    wins = sum(1 for t in closed_trades if t.net_pnl > 0)
    losses = sum(1 for t in closed_trades if t.net_pnl < 0)

    payload = {
        "source_run_id": data.get("run_id"),
        "generated_at": datetime.now(IST).isoformat(),
        "config": {
            "qty_per_trade": qty_per_trade,
            "stop_pts": stop_pts,
            "target_pts": target_pts,
            "trail_activation_pts": trail_activation_pts,
            "trail_offset_pts": trail_offset_pts,
            "slippage_pts_per_side": slippage_pts_per_side,
            "fee_per_trade": fee_per_trade,
            "max_daily_loss": max_daily_loss,
            "square_off_hhmm": square_off_hhmm,
            "entry_cutoff_hhmm": entry_cutoff_hhmm,
            "assume_utc_if_naive": assume_utc_if_naive,
            "kill_switch": kill_switch,
            "lockout_zone_after_stop": lockout_zone_after_stop,
            "lockout_zone_after_trail": lockout_zone_after_trail,
            "zone_cooldown_minutes": zone_cooldown_minutes,
            "max_trades_per_zone": max_trades_per_zone,
        },
        "summary": {
            "eligible_entry_events": sum(1 for e in events if e.get("status") == "ELIGIBLE_ENTRY"),
            "closed_trades": len(closed_trades),
            "skipped_entries": len(skipped_entries),
            "wins": wins,
            "losses": losses,
            "win_rate_pct": round((wins / len(closed_trades)) * 100.0, 2) if closed_trades else 0.0,
            "total_net_pnl": total_net_pnl,
        },
        "trades": [asdict(t) for t in closed_trades],
        "skipped_entries": skipped_entries,
    }
    output_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return output_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Simulate exits, trailing stops, and EOD square-off.")
    parser.add_argument("--backtest-json", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--qty", type=int, default=1)
    parser.add_argument("--stop-pts", type=float, default=35.0)
    parser.add_argument("--target-pts", type=float, default=70.0)
    parser.add_argument("--trail-activation-pts", type=float, default=40.0)
    parser.add_argument("--trail-offset-pts", type=float, default=20.0)
    parser.add_argument("--slippage-pts", type=float, default=1.5)
    parser.add_argument("--fee-per-trade", type=float, default=0.0)
    parser.add_argument("--max-daily-loss", type=float, default=5000.0)
    parser.add_argument("--square-off", default="15:20")
    parser.add_argument("--entry-cutoff", default="15:25")
    parser.add_argument("--assume-utc-if-naive", action="store_true")
    parser.add_argument("--kill-switch", action="store_true")
    parser.add_argument("--no-lockout-zone-after-stop", action="store_true")
    parser.add_argument("--lockout-zone-after-trail", action="store_true")
    parser.add_argument("--zone-cooldown-minutes", type=float, default=0.0)
    parser.add_argument("--max-trades-per-zone", type=int, default=0)
    args = parser.parse_args()

    out = simulate_executions(
        backtest_json_path=args.backtest_json,
        output_path=args.out,
        qty_per_trade=args.qty,
        stop_pts=args.stop_pts,
        target_pts=args.target_pts,
        trail_activation_pts=args.trail_activation_pts,
        trail_offset_pts=args.trail_offset_pts,
        slippage_pts_per_side=args.slippage_pts,
        fee_per_trade=args.fee_per_trade,
        max_daily_loss=args.max_daily_loss,
        square_off_hhmm=args.square_off,
        entry_cutoff_hhmm=args.entry_cutoff,
        assume_utc_if_naive=args.assume_utc_if_naive,
        kill_switch=args.kill_switch,
        lockout_zone_after_stop=not args.no_lockout_zone_after_stop,
        lockout_zone_after_trail=args.lockout_zone_after_trail,
        zone_cooldown_minutes=args.zone_cooldown_minutes,
        max_trades_per_zone=args.max_trades_per_zone,
    )
    print(f"Saved execution simulation: {out}")


if __name__ == "__main__":
    main()