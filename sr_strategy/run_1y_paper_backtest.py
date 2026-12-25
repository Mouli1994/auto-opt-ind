from __future__ import annotations

import csv
import os
import sys
import tempfile
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sr_strategy.paper_runner import (  # noqa: E402
    DEFAULT_FUT_KEY,
    EngineConfig,
    PaperEngine,
    load_dotenv_if_present,
)

API_BASE = "https://api.upstox.com"
UNDERLYING = "NSE_INDEX|Nifty 50"


def _headers(token: str) -> dict[str, str]:
    return {"Accept": "application/json", "Authorization": f"Bearer {token}"}


def _fetch_monthly_expired_futures(token: str, start_d: date, end_d: date) -> list[dict[str, Any]]:
    h = _headers(token)
    r = requests.get(
        f"{API_BASE}/v2/expired-instruments/expiries",
        params={"instrument_key": UNDERLYING},
        headers=h,
        timeout=20,
    )
    r.raise_for_status()
    all_exps = sorted(r.json().get("data", []))

    # Monthly futures expire on the last expiry of each YYYY-MM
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
            params={"instrument_key": UNDERLYING, "expiry_date": exp_str},
            headers=h,
            timeout=20,
        )
        if cr.status_code != 200:
            continue
        data = cr.json().get("data", [])
        if data:
            contracts.append(data[0])
    return contracts


def _fetch_expired_1m_candles(
    token: str,
    instrument_key: str,
    from_d: date,
    to_d: date,
    chunk_days: int = 25,
) -> list[list[Any]]:
    h = _headers(token)
    qk = quote(instrument_key, safe="")
    rows: list[list[Any]] = []
    cur = from_d
    while cur <= to_d:
        cur_end = min(cur + timedelta(days=chunk_days - 1), to_d)
        url = (
            f"{API_BASE}/v2/expired-instruments/historical-candle/"
            f"{qk}/1minute/{cur_end.isoformat()}/{cur.isoformat()}"
        )
        r = requests.get(url, headers=h, timeout=30)
        if r.status_code == 200:
            rows.extend(r.json().get("data", {}).get("candles", []))
        cur = cur_end + timedelta(days=1)
    return rows


def _fetch_active_1m_candles(token: str, instrument_key: str, from_d: date, to_d: date) -> list[list[Any]]:
    h = _headers(token)
    qk = quote(instrument_key, safe="")
    rows: list[list[Any]] = []
    url_hist = f"{API_BASE}/v3/historical-candle/{qk}/minutes/1/{to_d.isoformat()}/{from_d.isoformat()}"
    r = requests.get(url_hist, headers=h, timeout=30)
    if r.status_code == 200:
        rows.extend(r.json().get("data", {}).get("candles", []))

    url_intra = f"{API_BASE}/v3/historical-candle/intraday/{qk}/minutes/1"
    ri = requests.get(url_intra, headers=h, timeout=30)
    if ri.status_code == 200:
        rows.extend(ri.json().get("data", {}).get("candles", []))
    return rows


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
    end_d = date(2026, 12, 22)
    start_d = date(2025, 12, 22)

    out_dir = REPO_ROOT / "sr_strategy" / "runs" / "backtest_1y"
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"[1Y] Fetching monthly expired NIFTY futures contracts ({start_d} to {end_d})...")
    contracts = _fetch_monthly_expired_futures(token, start_d, end_d)
    print(f"[1Y] Found {len(contracts)} expired monthly contracts.")

    # Map each day to its front-month contract candles (no overlaps)
    day_bars: dict[str, dict[str, list[Any]]] = defaultdict(dict)
    prev_end = start_d - timedelta(days=1)

    for c in contracts:
        exp_d = date.fromisoformat(c["expiry"])
        win_start = max(start_d, prev_end + timedelta(days=1))
        win_end = min(end_d, exp_d)
        if win_start > win_end:
            continue
        candles = _fetch_expired_1m_candles(token, c["instrument_key"], win_start, win_end)
        print(f"  {c['trading_symbol']} ({win_start}..{win_end}): {len(candles)} bars")
        for row in candles:
            ts = str(row[0])
            day_bars[ts[:10]][ts] = row[:7]
        prev_end = win_end

    # Active contract covers remaining dates through end_d
    if prev_end < end_d:
        win_start = prev_end + timedelta(days=1)
        active_candles = _fetch_active_1m_candles(token, fut_key, win_start, end_d)
        print(f"  ACTIVE {fut_key} ({win_start}..{end_d}): {len(active_candles)} bars")
        for row in active_candles:
            ts = str(row[0])
            d_str = ts[:10]
            if win_start.isoformat() <= d_str <= end_d.isoformat():
                day_bars[d_str][ts] = row[:7]

    targets = [25.0, 40.0, 55.0]
    summary_rows: list[dict[str, Any]] = []

    def _run_for_target(target_pts: float) -> dict[str, Any]:
        daily_rows: list[dict[str, Any]] = []
        all_trades: list[dict[str, Any]] = []
        cum_pnl = 0.0
        prev_sr_levels: dict[str, list[float]] | None = None

        with tempfile.TemporaryDirectory(prefix=f"sr_1y_t{int(target_pts)}_") as tmp_dir_str:
            tmp_dir = Path(tmp_dir_str)
            for day_str in sorted(day_bars.keys()):
                bars_sorted = [day_bars[day_str][k] for k in sorted(day_bars[day_str].keys())]
                if not bars_sorted:
                    continue

                day_out = tmp_dir / f"out_{day_str}"
                day_out.mkdir(parents=True, exist_ok=True)
                cfg = EngineConfig(
                    fut_csv=tmp_dir / f"{day_str}.csv",
                    out_dir=day_out,
                    fut_key=fut_key,
                    target_pts=target_pts,
                    allow_opening_bell=False,
                    no_dashboard=True,
                    restore_same_day_state=False,
                )
                engine = PaperEngine(cfg)
                engine.mode = "RUNNING"
                if prev_sr_levels:
                    engine.sr_levels = {
                        "1d": list(prev_sr_levels.get("1d", [])),
                        "1w": list(prev_sr_levels.get("1w", [])),
                    }

                for r in bars_sorted:
                    ts = str(r[0])
                    o, h, l, cl, vol = float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])
                    engine.on_bar(dt=datetime.fromisoformat(ts), o=o, h=h, l=l, c=cl, v=vol, spread=1.0)

                # Carry previous session's 1d high/mid/low S/R levels into the next trading day
                d_hi = max(float(r[2]) for r in bars_sorted)
                d_lo = min(float(r[3]) for r in bars_sorted)
                prev_sr_levels = {
                    "1d": [round(d_lo, 2), round((d_hi + d_lo) / 2.0, 2), round(d_hi, 2)],
                    "1w": [round(d_lo * 0.992, 2), round(d_hi * 1.008, 2)],
                }

                trades = list(engine.closed_trades)
                wins = sum(1 for t in trades if float(t.get("net_pnl_inr", 0.0)) > 0)
                losses = len(trades) - wins
                gross_pnl = round(sum(float(t.get("gross_pnl_inr", 0.0)) for t in trades), 2)
                fees = round(sum(float(t.get("est_fees_inr", 0.0)) for t in trades), 2)
                net_pnl = round(engine.realized_pnl_inr, 2)
                cum_pnl = round(cum_pnl + net_pnl, 2)

                daily_rows.append(
                    {
                        "session_date": day_str,
                        "bars": len(bars_sorted),
                        "trades": len(trades),
                        "wins": wins,
                        "losses": losses,
                        "gross_pnl_inr": gross_pnl,
                        "est_fees_inr": fees,
                        "net_pnl_inr": net_pnl,
                        "cum_pnl_inr": cum_pnl,
                        "locked_zones": ";".join(sorted(engine.locked_zones)),
                        "loss_cap_hit": engine.mode == "HALTED_LOSS_CAP",
                    }
                )
                all_trades.extend(trades)

        tag = f"t{int(target_pts)}"
        daily_csv = out_dir / f"daily_report_1y_{tag}.csv"
        fieldnames = [
            "session_date",
            "bars",
            "trades",
            "wins",
            "losses",
            "gross_pnl_inr",
            "est_fees_inr",
            "net_pnl_inr",
            "cum_pnl_inr",
            "locked_zones",
            "loss_cap_hit",
        ]
        with daily_csv.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fieldnames)
            w.writeheader()
            w.writerows(daily_rows)

        trades_csv = out_dir / f"all_trades_1y_{tag}.csv"
        if all_trades:
            with trades_csv.open("w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=list(all_trades[0].keys()))
                w.writeheader()
                w.writerows(all_trades)

        total_trades = len(all_trades)
        total_wins = sum(1 for t in all_trades if float(t.get("net_pnl_inr", 0.0)) > 0)
        total_losses = total_trades - total_wins
        gross_sum = round(sum(float(t.get("gross_pnl_inr", 0.0)) for t in all_trades), 2)
        fees_sum = round(sum(float(t.get("est_fees_inr", 0.0)) for t in all_trades), 2)
        win_rate = round((total_wins / total_trades) * 100.0, 2) if total_trades else 0.0
        target_hits = sum(1 for t in all_trades if t.get("exit_reason") == "TARGET")
        trail_hits = sum(1 for t in all_trades if t.get("exit_reason") == "TRAIL")
        stop_hits = sum(1 for t in all_trades if t.get("exit_reason") == "STOP")
        sq_hits = sum(1 for t in all_trades if t.get("exit_reason") == "SQUAREOFF")

        print(
            f"[1Y {tag.upper()}] Trades={total_trades} | Wins={total_wins} ({win_rate}%) | "
            f"TARGET={target_hits} TRAIL={trail_hits} STOP={stop_hits} SQ={sq_hits} | "
            f"Gross=INR {gross_sum:,.2f} Fees=INR {fees_sum:,.2f} Net=INR {cum_pnl:,.2f}"
        )
        return {
            "target_pts": target_pts,
            "days": len(daily_rows),
            "trades": total_trades,
            "wins": total_wins,
            "losses": total_losses,
            "win_rate_pct": win_rate,
            "target_hits": target_hits,
            "trail_hits": trail_hits,
            "stop_hits": stop_hits,
            "squareoff_hits": sq_hits,
            "gross_pnl_inr": gross_sum,
            "est_fees_inr": fees_sum,
            "net_pnl_inr": cum_pnl,
            "daily_csv": str(daily_csv),
            "trades_csv": str(trades_csv),
        }

    for tp in targets:
        summary_rows.append(_run_for_target(tp))

    comp_csv = out_dir / "target_comparison_1y.csv"
    with comp_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(summary_rows[0].keys()))
        w.writeheader()
        w.writerows(summary_rows)
    print(f"Comparison CSV: {comp_csv}")


if __name__ == "__main__":
    main()
