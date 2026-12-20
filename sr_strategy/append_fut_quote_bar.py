from __future__ import annotations

import argparse
import csv
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List
from zoneinfo import ZoneInfo

import requests

REPO_ROOT = Path(__file__).resolve().parent
IST = ZoneInfo("Asia/Kolkata")


def _extract_quote_record(payload: Dict[str, Any], instrument_key: str) -> Dict[str, Any] | None:
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict):
        return None

    entry = data.get(instrument_key)
    if entry is None and len(data) == 1:
        entry = next(iter(data.values()))
    if not isinstance(entry, dict):
        return None

    ts_raw = (
        entry.get("timestamp")
        or entry.get("last_trade_time")
        or datetime.now(IST).isoformat()
    )
    try:
        dt = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
        dt_ist = dt.astimezone(IST) if dt.tzinfo else dt.replace(tzinfo=IST)
    except ValueError:
        dt_ist = datetime.now(IST)

    # Floor to 5-minute bucket for 5m bar alignment
    floored_min = (dt_ist.minute // 5) * 5
    bucket_ts = dt_ist.replace(minute=floored_min, second=0, microsecond=0).isoformat()

    vol = entry.get("volume") if entry.get("volume") is not None else entry.get("v", 0.0)
    oi = entry.get("oi") if entry.get("oi") is not None else entry.get("open_interest", 0.0)
    return {
        "timestamp": bucket_ts,
        "volume": float(vol or 0.0),
        "oi": float(oi or 0.0),
    }


def _load_existing_rows(csv_path: Path) -> Dict[str, Dict[str, str]]:
    if not csv_path.exists():
        return {}
    by_ts: Dict[str, Dict[str, str]] = {}
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            ts = (row.get("timestamp") or "").strip()
            if ts:
                by_ts[ts] = {
                    "timestamp": ts,
                    "volume": str(row.get("volume") or "0.0"),
                    "oi": str(row.get("oi") or "0.0"),
                }
    return by_ts


def main() -> None:
    parser = argparse.ArgumentParser(description="Append a futures 5m bar from Upstox quote API into data/nifty_fut_5m.csv.")
    parser.add_argument("--instrument-key", default=os.getenv("NIFTY_FUT_KEY", ""))
    parser.add_argument("--out", default=str(REPO_ROOT / "data" / "nifty_fut_5m.csv"))
    parser.add_argument("--quote-json", default="", help="Optional local quote JSON file instead of live HTTP.")
    args = parser.parse_args()

    if args.quote_json:
        payload = json.loads(Path(args.quote_json).read_text(encoding="utf-8"))
    else:
        token = os.getenv("UPSTOX_LIVE_ACCESS_TOKEN") or os.getenv("UPSTOX_ACCESS_TOKEN") or ""
        if not token or not args.instrument_key:
            raise RuntimeError("Set UPSTOX_ACCESS_TOKEN (or UPSTOX_LIVE_ACCESS_TOKEN) and --instrument-key, or pass --quote-json.")
        resp = requests.get(
            "https://api.upstox.com/v2/market-quote/quotes",
            params={"instrument_key": args.instrument_key},
            headers={
                "Accept": "application/json",
                "User-Agent": "Mozilla/5.0",
                "Authorization": f"Bearer {token}",
            },
            timeout=15,
        )
        resp.raise_for_status()
        payload = resp.json()

    rec = _extract_quote_record(payload, args.instrument_key)
    if rec is None:
        raise RuntimeError("Could not parse futures quote record from payload.")

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    existing = _load_existing_rows(out_path)
    existing[rec["timestamp"]] = {
        "timestamp": rec["timestamp"],
        "volume": str(rec["volume"]),
        "oi": str(rec["oi"]),
    }

    ordered = [existing[k] for k in sorted(existing.keys())]
    with out_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["timestamp", "volume", "oi"])
        writer.writeheader()
        writer.writerows(ordered)

    print(f"Wrote {rec['timestamp']} (vol={rec['volume']}, oi={rec['oi']}) -> {out_path} ({len(ordered)} total rows)")


if __name__ == "__main__":
    main()