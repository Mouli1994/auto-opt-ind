from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional
from urllib.parse import quote
import requests


@dataclass(frozen=True)
class VolumeBar:
    ts: datetime
    volume: float
    oi: float


def fetch_upstox_futures_candles_v3(
    instrument_key: str,
    access_token: str,
    unit: str = "minutes",
    interval: int = 5,
    from_date: str = "2026-11-19",
    to_date: str = "2026-12-19",
) -> List[VolumeBar]:
    """
    Fetch active Nifty Futures OHLCV+OI candles via Upstox Historical Candle Data V3.
    For expired contracts, use fetch_upstox_expired_futures_candles_v2().
    """
    encoded_key = quote(instrument_key, safe="")
    url = (
        f"https://api.upstox.com/v3/historical-candle/"
        f"{encoded_key}/{unit}/{interval}/{to_date}/{from_date}"
    )
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {access_token}",
    }
    resp = requests.get(url, headers=headers, timeout=30)
    resp.raise_for_status()
    candles = resp.json().get("data", {}).get("candles", [])
    return [
        VolumeBar(
            ts=datetime.fromisoformat(c[0]),
            volume=float(c[5] or 0.0),
            oi=float(c[6] or 0.0),
        )
        for c in reversed(candles)  # Upstox returns newest-first
    ]


def fetch_upstox_expired_futures_candles_v2(
    expired_instrument_key: str,
    access_token: str,
    interval: str = "1minute",
    from_date: str = "2026-11-19",
    to_date: str = "2026-11-30",
) -> List[VolumeBar]:
    """
    Fetch expired Nifty Futures candles (Upstox Plus required).
    Format for expired_instrument_key: e.g. 'NSE_FO|54452|24-04-2025'
    """
    encoded_key = quote(expired_instrument_key, safe="")
    url = (
        f"https://api.upstox.com/v2/expired-instruments/historical-candle/"
        f"{encoded_key}/{interval}/{to_date}/{from_date}"
    )
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {access_token}",
    }
    resp = requests.get(url, headers=headers, timeout=30)
    resp.raise_for_status()
    candles = resp.json().get("data", {}).get("candles", [])
    return [
        VolumeBar(
            ts=datetime.fromisoformat(c[0]),
            volume=float(c[5] or 0.0),
            oi=float(c[6] or 0.0),
        )
        for c in reversed(candles)
    ]


def attach_futures_volume_and_rvol(
    spot_candles: List[dict],
    fut_bars: List[VolumeBar],
    rvol_window: int = 20,
) -> List[dict]:
    """
    Aligns Nifty Futures volume onto Nifty 50 spot candles by timestamp
    and computes Relative Volume (RVOL = vol / SMA(vol, rvol_window)).
    """
    vol_map: Dict[str, VolumeBar] = {
        b.ts.isoformat(): b for b in fut_bars
    }
    rolling_vols: List[float] = []

    for c in spot_candles:
        ts_key = c["timestamp"] if isinstance(c["timestamp"], str) else c["timestamp"].isoformat()
        fb = vol_map.get(ts_key)
        vol = fb.volume if fb else 0.0
        oi = fb.oi if fb else 0.0

        c["v"] = vol
        c["oi"] = oi

        if len(rolling_vols) >= rvol_window:
            avg_vol = sum(rolling_vols[-rvol_window:]) / rvol_window
            c["rvol"] = round(vol / avg_vol, 3) if avg_vol > 0 else 1.0
        else:
            c["rvol"] = 1.0

        if vol > 0:
            rolling_vols.append(vol)

    return spot_candles