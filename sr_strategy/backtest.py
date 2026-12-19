from __future__ import annotations

import argparse
from bisect import bisect_right
from datetime import date, timedelta
from typing import Dict, List, Optional

from .config import StrategyConfig
from .indicators import SpotSignalEngine
from .models import Candle, Timeframe
from .position_manager import SessionGuard
from .run_recorder import RunRecorder
from .upstox_data import UpstoxMarketDataClient, get_market_data_token


def run_spot_backtest(
    from_date: date,
    to_date: date,
    cfg: StrategyConfig,
    client: UpstoxMarketDataClient,
    run_id: Optional[str] = None,
    mode: str = "dryrun",
) -> None:
    """
    Replays historical NIFTY 50 spot candles across 1w, 1d, 1h, 15m, and 5m timeframes.
    Recomputes and clips 1d/1w S/R levels strictly per trading session day, logs
    every breakout/breakdown opportunity (including cooldowns), and persists the run
    to sr_strategy/runs/<run_id>.json via RunRecorder.
    """
    w1_candles = client.fetch_historical_candles(Timeframe.W1, from_date - timedelta(days=730), to_date)
    d1_candles = client.fetch_historical_candles(Timeframe.D1, from_date - timedelta(days=240), to_date)
    h1_candles = client.fetch_historical_candles(Timeframe.H1, from_date - timedelta(days=20), to_date)
    m15_candles = client.fetch_historical_candles(Timeframe.M15, from_date - timedelta(days=10), to_date)
    m5_candles = [
        c
        for c in client.fetch_historical_candles(Timeframe.M5, from_date - timedelta(days=5), to_date)
        if from_date <= c.timestamp.date() <= to_date
    ]

    candles_by_day: Dict[date, List[Candle]] = {}
    for c5 in m5_candles:
        candles_by_day.setdefault(c5.timestamp.date(), []).append(c5)

    htf_stream: List[Candle] = sorted(
        w1_candles + d1_candles + h1_candles + m15_candles,
        key=lambda c: c.timestamp,
    )
    htf_times = [c.timestamp for c in htf_stream]

    engine = SpotSignalEngine(cfg)
    guard = SessionGuard(cfg)

    default_id = f"{mode}-{from_date.isoformat()}_to_{to_date.isoformat()}"
    recorder = RunRecorder(run_id=run_id or default_id, mode=mode)

    htf_idx = 0
    current_day: Optional[date] = None
    signals_found = 0
    eligible_entries = 0
    cooldown_logged = 0

    for c5 in m5_candles:
        cutoff = bisect_right(htf_times, c5.timestamp)
        while htf_idx < cutoff:
            engine.on_spot_candle(htf_stream[htf_idx])
            htf_idx += 1

        day = c5.timestamp.date()
        if day != current_day:
            current_day = day
            d1_hist = [c for c in d1_candles if c.timestamp.date() < day]
            w1_hist = [c for c in w1_candles if c.timestamp.date() < day]
            session_lvls = engine.prepare_session_levels(d1_hist, w1_hist)
            day_candles = candles_by_day.get(day, [c5])
            drawn_from = day_candles[0].timestamp.isoformat()
            drawn_to = day_candles[-1].timestamp.isoformat()
            recorder.begin_session(
                session_date_str=day.isoformat(),
                drawn_from_iso=drawn_from,
                drawn_to_iso=drawn_to,
                levels=session_lvls,
                spot_price=c5.open,
            )
            top_res = next((l for l in session_lvls if l.side.value == "RESISTANCE"), None)
            top_sup = next((l for l in session_lvls if l.side.value == "SUPPORT"), None)
            print(
                f"\n=== Session {day} | 1d/1w S/R levels={len(session_lvls)} | "
                f"1st RES={f'{top_res.price:.2f} ({top_res.touches} touches, {top_res.timeframe.value})' if top_res else 'NONE'} | "
                f"1st SUP={f'{top_sup.price:.2f} ({top_sup.touches} touches, {top_sup.timeframe.value})' if top_sup else 'NONE'} ==="
            )

        recorder.record_candle(c5)

        sig = engine.on_spot_candle(c5)
        if sig is None:
            continue

        signals_found += 1
        allowed, reason = guard.can_enter(c5.timestamp)
        if sig.suppressed_by:
            cooldown_logged += 1
            status = f"COOLDOWN_{sig.suppressed_by}"
            console_status = f"LOGGED_COOLDOWN ({sig.suppressed_by})"
        elif allowed:
            eligible_entries += 1
            guard.record_entry(c5.timestamp)
            status = "ELIGIBLE_ENTRY"
            console_status = "ELIGIBLE_ENTRY"
        else:
            cooldown_logged += 1
            status = f"BLOCKED_{reason.split(' (')[0].replace(' ', '_').upper()}"
            console_status = f"LOGGED_BLOCKED ({reason})"

        recorder.record_event(
            ts=c5.timestamp,
            direction=sig.direction,
            spot_price=sig.spot_price,
            trigger_source=sig.trigger_source,
            status=status,
            reasons=sig.reasons,
        )

        print(
            f"[{c5.timestamp.strftime('%Y-%m-%d %H:%M')}] {sig.direction.value} "
            f"spot={sig.spot_price:.2f} src={sig.trigger_source} | {console_status} | "
            f"{' ; '.join(sig.reasons)}"
        )

    saved_path = recorder.save()

    confirmed_1d = len(engine.sr_store.confirmed_levels(Timeframe.D1))
    confirmed_1w = len(engine.sr_store.confirmed_levels(Timeframe.W1))
    confirmed_1h = len(engine.sr_store.confirmed_levels(Timeframe.H1))
    print("\n--- Spot Backtest Summary ---")
    print(f"Window: {from_date} to {to_date} | 5m bars evaluated: {len(m5_candles)}")
    print(
        f"Confirmed S/R levels at end: 1w={confirmed_1w}, "
        f"1d (>={cfg.sr_min_touches['1d']} touches)={confirmed_1d}, "
        f"1h (>={cfg.sr_min_touches['1h']} touches)={confirmed_1h}"
    )
    print(
        f"Spot signals: {signals_found} | Eligible entries: {eligible_entries} | "
        f"Logged/Blocked (incl. cooldown): {cooldown_logged}"
    )
    print(f"Saved run JSON: {saved_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Backtest NIFTY 50 S/R breakout rules via Upstox historical data")
    parser.add_argument("--days", type=int, default=5, help="Number of trailing calendar days to test")
    parser.add_argument("--from-date", type=str, help="Start date YYYY-MM-DD (overrides --days)")
    parser.add_argument("--to-date", type=str, help="End date YYYY-MM-DD (defaults to today)")
    parser.add_argument("--run-id", type=str, help="Optional custom run ID saved under sr_strategy/runs/")
    parser.add_argument("--mode", type=str, default="dryrun", help="Run label (e.g., dryrun, backtest, sandbox)")
    args = parser.parse_args()

    to_d = date.fromisoformat(args.to_date) if args.to_date else date.today()
    from_d = date.fromisoformat(args.from_date) if args.from_date else (to_d - timedelta(days=max(1, args.days)))

    token = get_market_data_token()
    client = UpstoxMarketDataClient(access_token=token)
    run_spot_backtest(from_d, to_d, StrategyConfig(), client, run_id=args.run_id, mode=args.mode)


if __name__ == "__main__":
    main()