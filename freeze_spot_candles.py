from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent


def _extract_candles(payload: Dict[str, Any]) -> List[Any]:
    for key in ("candles", "spot_candles", "bars_5m", "input_candles"):
        val = payload.get(key)
        if isinstance(val, list) and val:
            return val
    nested = payload.get("data")
    if isinstance(nested, dict):
        for key in ("candles", "bars_5m"):
            val = nested.get(key)
            if isinstance(val, list) and val:
                return val
    raise ValueError("Could not locate a non-empty candle list in source JSON.")


def freeze_spot_candles(
    source_json: Path,
    out_path: Path,
    from_date: str,
    to_date: str,
) -> Path:
    raw = json.loads(source_json.read_text(encoding="utf-8"))
    candles = _extract_candles(raw)

    cleaned: List[Dict[str, Any]] = []
    for item in candles:
        if isinstance(item, dict):
            row = dict(item)
            row.pop("rvol_futures", None)
            row.pop("rvol_spot_proxy", None)
            row.pop("rvol_source", None)
            cleaned.append(row)
        else:
            cleaned.append(item)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "source_run": source_json.name,
        "from_date": from_date,
        "to_date": to_date,
        "count": len(cleaned),
        "candles": cleaned,
    }
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"Froze {len(cleaned)} spot candles -> {out_path}")
    return out_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Freeze a clean spot 5m candle snapshot without stale RVOL fields.")
    parser.add_argument(
        "--source-json",
        default=str(REPO_ROOT / "sr_strategy" / "runs" / "spotdiag-rvol10-buf8.json"),
    )
    parser.add_argument(
        "--out",
        default=str(REPO_ROOT / "sr_strategy" / "runs" / "spot_5m_candles.json"),
    )
    parser.add_argument("--from-date", default="2026-11-19")
    parser.add_argument("--to-date", default="2026-12-19")
    args = parser.parse_args()
    freeze_spot_candles(Path(args.source_json), Path(args.out), args.from_date, args.to_date)


if __name__ == "__main__":
    main()