from __future__ import annotations

import argparse
import csv
import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent


def run_cliff_diag(
    input_candles: str,
    from_date: str = "2026-11-19",
    to_date: str = "2026-12-19",
    thresholds: tuple[float, ...] = (1.0, 1.01, 1.02, 1.03, 1.04, 1.05),
    buffer_bps: float = 8.0,
    qty: int = 75,
    stop_pts: float = 25.0,
    target_pts: float = 70.0,
    trail_activation_pts: float = 40.0,
    trail_offset_pts: float = 15.0,
) -> Path:
    runs_dir = REPO_ROOT / "sr_strategy" / "runs"
    out_dir = runs_dir / "fut_validation" / "spot_cliff_diag"
    out_dir.mkdir(parents=True, exist_ok=True)
    rows: List[Dict[str, Any]] = []

    for mr in thresholds:
        tag = f"spotcliff-rvol{str(mr).replace('.', '')}-buf{int(buffer_bps)}"
        bt_json = out_dir / f"{tag}.json"
        exec_json = out_dir / f"{tag}_s{int(stop_pts)}_t{int(trail_offset_pts)}_lock_both.json"

        bt_cmd = [
            "python",
            "-m",
            "sr_strategy.backtest",
            "--from-date",
            from_date,
            "--to-date",
            to_date,
            "--run-id",
            tag,
            "--min-rvol",
            str(mr),
            "--buffer-bps",
            str(buffer_bps),
            "--allow-spot-rvol-fallback",
        ]
        if input_candles and Path(input_candles).exists():
            bt_cmd.extend(["--input-candles", input_candles])

        subprocess.run(bt_cmd, cwd=REPO_ROOT, check=True)

        # Support both runs_dir and out_dir placement depending on backtest.py output convention
        candidate_bt = runs_dir / f"{tag}.json"
        actual_bt = candidate_bt if candidate_bt.exists() else bt_json

        ex_cmd = [
            "python",
            str(REPO_ROOT / "execution.py"),
            "--backtest-json",
            str(actual_bt),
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

        bt_data = json.loads(actual_bt.read_text(encoding="utf-8"))
        ex_data = json.loads(exec_json.read_text(encoding="utf-8"))
        summary = ex_data["summary"]
        rvol_sources = bt_data.get("summary", {}).get("rvol_sources", {})

        exits: Dict[str, int] = {}
        for t in ex_data.get("trades", []):
            reason = t["exit_reason"]
            exits[reason] = exits.get(reason, 0) + 1

        rows.append(
            {
                "run_id": tag,
                "min_rvol": mr,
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

    csv_path = out_dir / "spot_cliff_summary.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    for r in rows:
        print(
            f"{r['run_id']:28s} | elig={r['eligible_events']:2d} trades={r['closed_trades']:2d} "
            f"wr={r['win_rate_pct']:5.2f}% pnl={r['total_net_pnl']:9.2f} | exits={r['exits']}"
        )
    print(f"Saved cliff summary: {csv_path}")
    return csv_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Diagnostic sweep across fine spot-proxy RVOL thresholds (1.00-1.05).")
    parser.add_argument(
        "--input-candles",
        default=str(REPO_ROOT / "sr_strategy" / "runs" / "spot_5m_candles.json"),
    )
    parser.add_argument("--from-date", default="2026-11-19")
    parser.add_argument("--to-date", default="2026-12-19")
    parser.add_argument("--buffer-bps", type=float, default=8.0)
    args = parser.parse_args()
    run_cliff_diag(
        input_candles=args.input_candles,
        from_date=args.from_date,
        to_date=args.to_date,
        buffer_bps=args.buffer_bps,
    )


if __name__ == "__main__":
    main()