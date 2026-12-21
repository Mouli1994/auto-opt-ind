from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from paper_runner import EngineConfig, PaperEngine

IST = ZoneInfo("Asia/Kolkata")


def load_fut_rows(input_path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if input_path.is_dir():
        files = sorted(input_path.rglob("*.parquet"))
        if files:
            import pyarrow.parquet as pq  # type: ignore

            table = pq.read_table([str(p) for p in files])
            for r in table.to_pylist():
                if str(r.get("symbol_role") or r.get("role") or "") == "fut":
                    rows.append(r)
            return rows
        jsonl_files = sorted(input_path.rglob("*.jsonl"))
        for jf in jsonl_files:
            rows.extend(load_fut_rows(jf))
        return rows

    with input_path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            if str(r.get("symbol_role") or r.get("role") or "") == "fut":
                rows.append(r)
    return rows


def replay(
    input_path: Path,
    fut_csv: Path,
    out_dir: Path,
    cooldown_minutes: int = 10,
    max_spread_pts: float = 3.0,
    min_sr_band_pts: float = 20.0,
) -> dict[str, Any]:
    rows = load_fut_rows(input_path)
    rows.sort(key=lambda r: int(r.get("ts_epoch_ms") or 0))

    cfg = EngineConfig(
        fut_csv=fut_csv,
        out_dir=out_dir,
        cooldown_minutes=cooldown_minutes,
        max_spread_pts=max_spread_pts,
        min_sr_band_pts=min_sr_band_pts,
    )
    engine = PaperEngine(cfg)

    buckets: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    for r in rows:
        px = float(r.get("last_price") or 0.0)
        if px <= 0:
            continue
        ts_raw = str(r.get("ts_ist") or "")
        if not ts_raw:
            continue
        dt = datetime.fromisoformat(ts_raw).astimezone(IST)
        bar_dt = dt.replace(second=0, microsecond=0)
        key = bar_dt.isoformat()
        vol_delta = max(0.0, float(r.get("volume_delta") or 0.0))
        spread = float(r.get("spread") or 0.5)

        if key not in buckets:
            buckets[key] = {
                "dt": bar_dt,
                "o": px,
                "h": px,
                "l": px,
                "c": px,
                "v": vol_delta,
                "spreads": [spread],
            }
            order.append(key)
        else:
            b = buckets[key]
            b["h"] = max(b["h"], px)
            b["l"] = min(b["l"], px)
            b["c"] = px
            b["v"] += vol_delta
            b["spreads"].append(spread)

    for key in order:
        b = buckets[key]
        avg_spread = sum(b["spreads"]) / len(b["spreads"])
        engine.on_bar(b["dt"], b["o"], b["h"], b["l"], b["c"], b["v"], spread=avg_spread)

    return {
        "bars_replayed": len(order),
        "mode": engine.mode,
        "realized_pnl_inr": engine.realized_pnl_inr,
        "trades_closed": len(engine.closed_trades),
        "closed_trades": engine.closed_trades,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Replay 1s Nifty futures capture through PaperEngine.")
    ap.add_argument("--input", type=Path, required=True, help="JSONL file or Parquet partition dir.")
    ap.add_argument("--fut-csv", type=Path, required=True)
    ap.add_argument("--out-dir", type=Path, default=Path("sr_strategy/runs/replay_check"))
    ap.add_argument("--cooldown-minutes", type=int, default=10)
    ap.add_argument("--max-spread-pts", type=float, default=3.0)
    ap.add_argument("--min-sr-band-pts", type=float, default=20.0)
    args = ap.parse_args()

    summary = replay(
        input_path=args.input,
        fut_csv=args.fut_csv,
        out_dir=args.out_dir,
        cooldown_minutes=args.cooldown_minutes,
        max_spread_pts=args.max_spread_pts,
        min_sr_band_pts=args.min_sr_band_pts,
    )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()