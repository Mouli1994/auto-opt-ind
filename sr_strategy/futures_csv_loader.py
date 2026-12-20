from __future__ import annotations

import csv
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests

IST = ZoneInfo("Asia/Kolkata")


@dataclass
class VolumeBar:
    ts: datetime
    volume: float
    oi: float = 0.0


def parse_to_ist(raw_ts: Any, assume_utc_if_naive: bool = False) -> datetime:
    if isinstance(raw_ts, datetime):
        dt = raw_ts
    else:
        s = str(raw_ts).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc if assume_utc_if_naive else IST)
    return dt.astimezone(IST)


def load_futures_csv(
    csv_path: str | Path,
    assume_utc_if_naive: bool = False,
) -> List[VolumeBar]:
    path = Path(csv_path)
    if not path.exists():
        raise FileNotFoundError(f"Futures CSV not found: {path}")

    bars_by_ts: Dict[datetime, VolumeBar] = {}
    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            raw_ts = (
                row.get("timestamp")
                or row.get("ts")
                or row.get("datetime")
                or row.get("date")
            )
            if not raw_ts:
                continue
            ts = parse_to_ist(raw_ts, assume_utc_if_naive=assume_utc_if_naive)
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
            bars_by_ts[ts] = VolumeBar(ts=ts, volume=vol, oi=oi)

    return [bars_by_ts[k] for k in sorted(bars_by_ts.keys())]


def fetch_futures_bars_safe(
    fetch_v3: Callable[..., Iterable[Any]],
    fetch_expired_v2: Callable[..., Iterable[Any]],
    from_date: str,
    to_date: str,
    fut_key: str = "",
    fut_expired_key: str = "",
    fut_csv: str | Path | None = None,
    upstox_token: Optional[str] = None,
    assume_utc_if_naive: bool = False,
) -> Tuple[List[VolumeBar], str]:
    if fut_csv:
        bars = load_futures_csv(fut_csv, assume_utc_if_naive=assume_utc_if_naive)
        return bars, f"csv:{Path(fut_csv).name}"

    token = (
        upstox_token
        or os.getenv("UPSTOX_ACCESS_TOKEN")
        or os.getenv("UPSTOX_LIVE_ACCESS_TOKEN")
        or ""
    )
    if not token:
        return [], "no_token"

    if fut_expired_key:
        try:
            raw_bars = list(
                fetch_expired_v2(
                    expired_instrument_key=fut_expired_key,
                    access_token=token,
                    interval="5minute",
                    from_date=from_date,
                    to_date=to_date,
                )
            )
            return _normalize_bars(raw_bars, assume_utc_if_naive), "upstox_v2_expired"
        except requests.HTTPError as exc:
            code = exc.response.status_code if exc.response is not None else "unknown"
            print(f"[WARN] Upstox expired futures V2 failed (HTTP {code}); continuing without expired F&O bars.")
        except Exception as exc:
            print(f"[WARN] Upstox expired futures V2 error ({exc}); continuing.")

    if fut_key:
        try:
            raw_bars = list(
                fetch_v3(
                    instrument_key=fut_key,
                    access_token=token,
                    unit="minutes",
                    interval=5,
                    from_date=from_date,
                    to_date=to_date,
                )
            )
            return _normalize_bars(raw_bars, assume_utc_if_naive), "upstox_v3_active"
        except requests.HTTPError as exc:
            code = exc.response.status_code if exc.response is not None else "unknown"
            print(f"[WARN] Upstox active futures V3 failed (HTTP {code}); continuing without active F&O bars.")
        except Exception as exc:
            print(f"[WARN] Upstox active futures V3 error ({exc}); continuing.")

    return [], "unavailable"


def _normalize_bars(raw_bars: Iterable[Any], assume_utc_if_naive: bool) -> List[VolumeBar]:
    out: List[VolumeBar] = []
    for b in raw_bars:
        if isinstance(b, VolumeBar):
            out.append(b)
        elif isinstance(b, dict):
            ts = parse_to_ist(b.get("ts") or b.get("timestamp"), assume_utc_if_naive=assume_utc_if_naive)
            out.append(VolumeBar(ts=ts, volume=float(b.get("volume", 0.0)), oi=float(b.get("oi", 0.0))))
        else:
            ts = parse_to_ist(getattr(b, "ts"), assume_utc_if_naive=assume_utc_if_naive)
            out.append(
                VolumeBar(
                    ts=ts,
                    volume=float(getattr(b, "volume", 0.0)),
                    oi=float(getattr(b, "oi", 0.0)),
                )
            )
    out.sort(key=lambda x: x.ts)
    return out