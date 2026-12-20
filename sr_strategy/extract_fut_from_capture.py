from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent


def _iter_records(obj: Any) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    if isinstance(obj, dict):
        ts = (
            obj.get("timestamp")
            or obj.get("ts")
            or obj.get("datetime")
            or obj.get("last_trade_time")
        )
        vol = obj.get("fut_volume") or obj.get("futures_volume") or obj.get("volume") or obj.get("v")
        oi = obj.get("oi") or obj.get("open_interest") or 0.0
        inst = str(obj.get("instrument_key") or obj.get("symbol") or obj.get("trading_symbol") or "")
        if ts is not None and vol is not None and ("FUT" in inst.upper() or "fut_volume" in obj or "futures_volume" in obj):
            found.append({"timestamp": str(ts), "volume": float(vol or 0.0), "oi": float(oi or 0.0)})
        for v in obj.values():
            found.extend(_iter_records(v))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_iter_records(item))
    return found


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect options_capture and data JSONs for futures volume rows.")
    parser.add_argument("--capture-dir", default=str(REPO_ROOT / "data" / "options_capture"))
    parser.add_argument("--out", default=str(REPO_ROOT / "data" / "nifty_fut_5m.csv"))
    args = parser.parse_args()

    capture_dir = Path(args.capture_dir)
    files: List[Path] = []
    if capture_dir.exists():
        files.extend(sorted(capture_dir.rglob("*")))
    for extra in ("intraday_underlying.json", "session_reference.json", "live_trades.json", "daily_trades.json"):
        p = REPO_ROOT / "data" / extra
        if p.exists():
            files.append(p)

    rows_by_ts: Dict[str, Dict[str, str]] = {}
    inspected = 0
    for p in files:
        if not p.is_file():
            continue
        inspected += 1
        if p.suffix.lower() == ".json":
            try:
                payload = json.loads(p.read_text(encoding="utf-8"))
            except Exception as exc:
                print(f"[WARN] Skip {p.name}: {exc}")
                continue
            for rec in _iter_records(payload):
                rows_by_ts[rec["timestamp"]] = {
                    "timestamp": rec["timestamp"],
                    "volume": str(rec["volume"]),
                    "oi": str(rec["oi"]),
                }
        elif p.suffix.lower() == ".csv":
            with p.open("r", encoding="utf-8", newline="") as f:
                reader = csv.DictReader(f)
                cols = [c.lower() for c in (reader.fieldnames or [])]
                if "fut" in " ".join(cols) or "volume" in cols:
                    for r in reader:
                        ts = (r.get("timestamp") or r.get("ts") or "").strip()
                        if not ts:
                            continue
                        rows_by_ts[ts] = {
                            "timestamp": ts,
                            "volume": str(r.get("volume") or r.get("vol") or "0.0"),
                            "oi": str(r.get("oi") or "0.0"),
                        }

    print(f"Inspected {inspected} files; extracted {len(rows_by_ts)} futures rows.")
    if not rows_by_ts:
        print("No real futures volume rows found in local captures.")
        return

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ordered = [rows_by_ts[k] for k in sorted(rows_by_ts.keys())]
    with out_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["timestamp", "volume", "oi"])
        writer.writeheader()
        writer.writerows(ordered)
    print(f"Wrote {len(ordered)} rows -> {out_path}")


if __name__ == "__main__":
    main()