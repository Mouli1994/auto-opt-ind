from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent


def _find_existing_csvs() -> List[Path]:
    candidates: List[Path] = []
    for pattern in ("*fut*.csv", "*nifty*.csv", "*volume*.csv", "*ohlc*.csv"):
        candidates.extend(REPO_ROOT.rglob(pattern))
    return [
        p
        for p in sorted(set(candidates))
        if "summary" not in p.name.lower() and "sweep" not in p.name.lower()
    ]


def _records_from_items(items: List[Any]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for item in items:
        if isinstance(item, dict):
            ts = (
                item.get("timestamp")
                or item.get("ts")
                or item.get("datetime")
                or item.get("time")
                or item.get("date")
            )
            if not ts:
                continue
            vol = (
                item.get("fut_volume")
                or item.get("futures_volume")
                or item.get("volume")
                or item.get("v")
                or 0.0
            )
            oi = item.get("oi") or item.get("open_interest") or 0.0
            rows.append(
                {
                    "timestamp": ts,
                    "volume": float(vol or 0.0),
                    "oi": float(oi or 0.0),
                }
            )
        elif isinstance(item, (list, tuple)) and len(item) >= 6:
            ts = item[0]
            vol = item[5] if item[5] is not None else 0.0
            oi = item[6] if len(item) > 6 and item[6] is not None else 0.0
            rows.append(
                {
                    "timestamp": ts,
                    "volume": float(vol or 0.0),
                    "oi": float(oi or 0.0),
                }
            )
    return rows


def _extract_records_from_json(path: Path) -> List[Dict[str, Any]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []

    if isinstance(raw, list):
        return _records_from_items(raw)

    if not isinstance(raw, dict):
        return []

    for key in ("candles", "spot_candles", "bars_5m", "input_candles", "bars"):
        val = raw.get(key)
        if isinstance(val, list) and val:
            rows = _records_from_items(val)
            if rows:
                return rows

    nested = raw.get("data")
    if isinstance(nested, dict):
        for key in ("candles", "bars_5m"):
            val = nested.get(key)
            if isinstance(val, list) and val:
                rows = _records_from_items(val)
                if rows:
                    return rows

    return []


def _extract_records_from_csv(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            ts = (
                row.get("timestamp")
                or row.get("ts")
                or row.get("datetime")
                or row.get("time")
                or row.get("date")
            )
            if not ts:
                continue
            raw_vol = row.get("volume") or row.get("v") or row.get("vol") or "0"
            raw_oi = row.get("oi") or row.get("open_interest") or "0"
            try:
                vol = float(str(raw_vol).strip() or 0.0)
            except ValueError:
                vol = 0.0
            try:
                oi = float(str(raw_oi).strip() or 0.0)
            except ValueError:
                oi = 0.0
            rows.append({"timestamp": ts, "volume": vol, "oi": oi})
    return rows


def _find_candidate_jsons() -> List[Path]:
    search_roots = [
        REPO_ROOT / "sr_strategy" / "runs",
        REPO_ROOT / "data",
        REPO_ROOT,
    ]
    found: List[Path] = []
    for root in search_roots:
        if not root.exists():
            continue
        for p in root.rglob("*.json"):
            if p.name.startswith("fut_lock_both") or p.name.endswith("_lock_both.json"):
                continue
            found.append(p)
    return sorted(set(found))


def build_proxy_csv(
    out_path: Path,
    source_json: Optional[Path] = None,
    fallback_csv: Optional[Path] = None,
) -> Path:
    rows: List[Dict[str, Any]] = []
    used_source: Optional[Path] = None

    if source_json is not None:
        rows = _extract_records_from_json(source_json)
        used_source = source_json
    else:
        for p in _find_candidate_jsons():
            recs = _extract_records_from_json(p)
            if recs:
                rows = recs
                used_source = p
                break

    if not rows and fallback_csv is not None and fallback_csv.exists():
        rows = _extract_records_from_csv(fallback_csv)
        used_source = fallback_csv

    if not rows or used_source is None:
        raise RuntimeError("No candle JSON or CSV records found to build a proxy CSV.")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["timestamp", "volume", "oi"])
        writer.writeheader()
        writer.writerows(rows)

    print(
        f"Built proxy CSV from {used_source.relative_to(REPO_ROOT)} "
        f"-> {out_path} ({len(rows)} rows)"
    )
    return out_path


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Locate existing futures CSVs or build a local proxy CSV."
    )
    parser.add_argument(
        "--out",
        default=str(REPO_ROOT / "data" / "nifty_fut_proxy_5m.csv"),
    )
    parser.add_argument("--source-json", default="")
    parser.add_argument(
        "--fallback-csv",
        default=str(
            REPO_ROOT
            / ".candle_cache"
            / "NSE_INDEX_Nifty_50_minutes_15_2025-06-15_2026-12-15.csv"
        ),
    )
    args = parser.parse_args()

    existing = _find_existing_csvs()
    if existing:
        print("Existing CSV candidates:")
        for p in existing:
            print(" -", p.relative_to(REPO_ROOT))
    else:
        print("No existing futures/volume CSV files found in repo.")

    src = Path(args.source_json) if args.source_json else None
    fb = Path(args.fallback_csv) if args.fallback_csv else None
    build_proxy_csv(Path(args.out), src, fb)


if __name__ == "__main__":
    main()