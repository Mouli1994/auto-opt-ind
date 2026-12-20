from __future__ import annotations

import csv
import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List


def run_sweep(
    base_json: Path = Path(r"sr_strategy\runs\diag-rvol0-buf8.json"),
    out_dir: Path = Path(r"sr_strategy\runs\sweep"),
    qty: int = 75,
    target_pts: float = 70.0,
    trail_activation_pts: float = 40.0,
    square_off: str = "15:20",
    entry_cutoff: str = "15:25",
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    rows: List[Dict[str, Any]] = []

    configs = [
        (cap, stop_pts, trail_off, lock_trail, cooldown)
        for cap in (1, 2)
        for stop_pts in (25, 30, 35)
        for trail_off in (15, 20)
        for lock_trail, cooldown in ((False, 0.0), (True, 0.0), (False, 45.0))
    ]

    for cap, stop_pts, trail_off, lock_trail, cooldown in configs:
        tag = f"cap{cap}_s{stop_pts}_t{trail_off}_lt{int(lock_trail)}_cd{int(cooldown)}"
        out_path = out_dir / f"{tag}.json"
        cmd = [
            "python",
            r".\execution.py",
            "--backtest-json",
            str(base_json),
            "--out",
            str(out_path),
            "--qty",
            str(qty),
            "--stop-pts",
            str(stop_pts),
            "--target-pts",
            str(target_pts),
            "--trail-activation-pts",
            str(trail_activation_pts),
            "--trail-offset-pts",
            str(trail_off),
            "--square-off",
            square_off,
            "--entry-cutoff",
            entry_cutoff,
            "--max-trades-per-zone",
            str(cap),
            "--zone-cooldown-minutes",
            str(cooldown),
        ]
        if lock_trail:
            cmd.append("--lockout-zone-after-trail")

        subprocess.run(cmd, check=True)
        payload = json.loads(out_path.read_text(encoding="utf-8"))
        summary = payload["summary"]
        exits: Dict[str, int] = {}
        for trade in payload["trades"]:
            reason = trade["exit_reason"]
            exits[reason] = exits.get(reason, 0) + 1

        rows.append(
            {
                "tag": tag,
                "cap": cap,
                "stop_pts": stop_pts,
                "trail_offset_pts": trail_off,
                "lock_trail": lock_trail,
                "cooldown_min": cooldown,
                "closed_trades": summary["closed_trades"],
                "wins": summary["wins"],
                "losses": summary["losses"],
                "win_rate_pct": summary["win_rate_pct"],
                "total_net_pnl": summary["total_net_pnl"],
                "exits": json.dumps(exits),
            }
        )

    rows.sort(key=lambda r: r["total_net_pnl"], reverse=True)
    csv_path = out_dir / "sweep_summary.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    for r in rows[:12]:
        print(
            f"{r['tag']:28s} | trades={r['closed_trades']:2d} "
            f"wr={r['win_rate_pct']:5.2f}% pnl={r['total_net_pnl']:9.2f} | exits={r['exits']}"
        )
    print(f"Saved sweep summary: {csv_path}")
    return csv_path


if __name__ == "__main__":
    run_sweep()