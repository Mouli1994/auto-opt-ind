from __future__ import annotations

import argparse
import csv
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent


def run_validation(
    fut_key: str = "",
    fut_expired_key: str = "",
    fut_csv: str = "",
    input_candles: str = "",
    from_date: str = "2026-11-19",
    to_date: str = "2026-12-19",
    min_rvols: tuple[float, ...] = (1.0, 1.1, 1.2),
    buffer_bps: float = 8.0,
    allow_spot_rvol_fallback: bool = False,
    qty: int = 75,
    stop_pts: float = 25.0,
    target_pts: float = 70.0,
    trail_activation_pts: float = 40.0,
    trail_offset_pts: float = 15.0,
) -> Path:
    runs_dir = REPO_ROOT / "sr_strategy" / "runs"
    out_dir = runs_dir / "fut_validation"
    out_dir.mkdir(parents=True, exist_ok=True)
    rows: List[Dict[str, Any]] = []

    for mr in min_rvols:
        mr_tag = str(mr).replace(".", "")
        suffix = "csv" if fut_csv else ("spotdiag" if allow_spot_rvol_fallback else "fut")
        run_id = f"{suffix}-rvol{mr_tag}-buf{int(buffer_bps)}"
        bt_json = runs_dir / f"{run_id}.json"
        exec_json = out_dir / f"{run_id}_s{int(stop_pts)}_t{int(trail_offset_pts)}_lock_both.json"

        if fut_csv:
            bt_cmd = [
                sys.executable,
                str(REPO_ROOT / "run_backtest_with_csv.py"),
                "--fut-csv",
                fut_csv,
                "--from-date",
                from_date,
                "--to-date",
                to_date,
                "--run-id",
                run_id,
                "--min-rvol",
                str(mr),
                "--buffer-bps",
                str(buffer_bps),
            ]
        else:
            bt_cmd = [
                sys.executable,
                "-m",
                "sr_strategy.backtest",
                "--from-date",
                from_date,
                "--to-date",
                to_date,
                "--run-id",
                run_id,
                "--min-rvol",
                str(mr),
                "--buffer-bps",
                str(buffer_bps),
            ]

        if input_candles:
            bt_cmd.extend(["--input-candles", input_candles])
        if fut_key and not fut_csv:
            bt_cmd.extend(["--fut-key", fut_key])
        if fut_expired_key and not fut_csv:
            bt_cmd.extend(["--fut-expired-key", fut_expired_key])
        if allow_spot_rvol_fallback:
            bt_cmd.append("--allow-spot-rvol-fallback")

        bt_proc = subprocess.run(bt_cmd, cwd=REPO_ROOT, check=False)
        if bt_proc.returncode != 0:
            print(f"[WARN] backtest failed for {run_id} (rc={bt_proc.returncode}); recording zeroed row.")
            rows.append(
                {
                    "run_id": run_id,
                    "min_rvol": mr,
                    "status": f"BT_FAILED_{bt_proc.returncode}",
                    "rvol_futures": 0,
                    "rvol_spot_proxy": 0,
                    "rvol_missing": 0,
                    "eligible_events": 0,
                    "closed_trades": 0,
                    "wins": 0,
                    "losses": 0,
                    "win_rate_pct": 0.0,
                    "total_net_pnl": 0.0,
                    "exits": "{}",
                }
            )
            continue

        ex_cmd = [
            sys.executable,
            str(REPO_ROOT / "execution.py"),
            "--backtest-json",
            str(bt_json),
            "--out",
            str(exec_json),
            "--qty",
            str(qty),
            "--stop-pts",
            str(stop_pts),
            "--target-pts",
            str(target_pts),
            "--trail-activation-pts",
            str(trail_activation_pts),
            "--trail-offset-pts",
            str(trail_offset_pts),
            "--square-off",
            "15:20",
            "--entry-cutoff",
            "15:25",
            "--max-trades-per-zone",
            "2",
            "--lockout-zone-after-trail",
        ]
        subprocess.run(ex_cmd, cwd=REPO_ROOT, check=True)

        bt_data = json.loads(bt_json.read_text(encoding="utf-8"))
        ex_data = json.loads(exec_json.read_text(encoding="utf-8"))
        summary = ex_data["summary"]
        rvol_sources = bt_data.get("summary", {}).get("rvol_sources", {})

        exits: Dict[str, int] = {}
        for t in ex_data.get("trades", []):
            reason = t["exit_reason"]
            exits[reason] = exits.get(reason, 0) + 1

        rows.append(
            {
                "run_id": run_id,
                "min_rvol": mr,
                "status": "OK",
                "rvol_futures": rvol_sources.get("futures", 0),
                "rvol_spot_proxy": rvol_sources.get("spot_proxy", 0),
                "rvol_missing": rvol_sources.get("missing", 0),
                "eligible_events": summary["eligible_entry_events"],
                "closed_trades": summary["closed_trades"],
                "wins": summary["wins"],
                "losses": summary["losses"],
                "win_rate_pct": summary["win_rate_pct"],
                "total_net_pnl": summary["total_net_pnl"],
                "exits": json.dumps(exits),
            }
        )

    csv_path = out_dir / "fut_lock_both_summary.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    for r in rows:
        print(
            f"{r['run_id']:24s} | {r['status']:12s} | "
            f"src(fut/spot/miss)={r['rvol_futures']}/{r['rvol_spot_proxy']}/{r['rvol_missing']} | "
            f"trades={r['closed_trades']:2d} wr={r['win_rate_pct']:5.2f}% "
            f"pnl={r['total_net_pnl']:9.2f} | exits={r['exits']}"
        )
    print(f"Saved validation summary: {csv_path}")
    return csv_path


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--fut-key", default="")
    p.add_argument("--fut-expired-key", default="")
    p.add_argument("--fut-csv", default="")
    p.add_argument("--input-candles", default="")
    p.add_argument("--from-date", default="2026-11-19")
    p.add_argument("--to-date", default="2026-12-19")
    p.add_argument("--buffer-bps", type=float, default=8.0)
    p.add_argument("--stop-pts", type=float, default=25.0)
    p.add_argument("--target-pts", type=float, default=70.0)
    p.add_argument("--trail-activation-pts", type=float, default=40.0)
    p.add_argument("--trail-offset-pts", type=float, default=15.0)
    p.add_argument("--allow-spot-rvol-fallback", action="store_true")
    args = p.parse_args()
    run_validation(
        fut_key=args.fut_key,
        fut_expired_key=args.fut_expired_key,
        fut_csv=args.fut_csv,
        input_candles=args.input_candles,
        from_date=args.from_date,
        to_date=args.to_date,
        buffer_bps=args.buffer_bps,
        stop_pts=args.stop_pts,
        target_pts=args.target_pts,
        trail_activation_pts=args.trail_activation_pts,
        trail_offset_pts=args.trail_offset_pts,
        allow_spot_rvol_fallback=args.allow_spot_rvol_fallback,
    )