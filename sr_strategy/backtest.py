from __future__ import annotations

import argparse
import json
import os
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests

from sr_strategy.futures_rvol_gate import (
    add_futures_rvol_args,
    attach_rvol_to_bars,
    evaluate_rvol_gate,
)

Side = Literal["SUPPORT", "RESISTANCE"]

IST = ZoneInfo("Asia/Kolkata")
UTC = ZoneInfo("UTC")


def _to_ist(ts_value: str | datetime, assume_utc_if_naive: bool = False) -> datetime:
    dt = ts_value if isinstance(ts_value, datetime) else datetime.fromisoformat(str(ts_value))
    if dt.tzinfo is None:
        base_tz = UTC if assume_utc_if_naive else IST
        return dt.replace(tzinfo=base_tz)
    return dt.astimezone(IST)


@dataclass(frozen=True)
class VolumeBar:
    ts: datetime
    volume: float
    oi: float


@dataclass
class SRZone:
    id: str
    tf: str
    side: Side
    anchor_close: float
    zone_low: float
    zone_high: float
    touches: int
    strength_score: float
    weakening: bool
    avg_rvol: float
    departure_pts: float
    source_tag: str
    drawn_from: str
    drawn_to: str
    rank_side: int = 0


def fetch_upstox_futures_candles_v3(
    instrument_key: str,
    access_token: str,
    unit: str = "minutes",
    interval: int = 5,
    from_date: str = "2026-11-19",
    to_date: str = "2026-12-19",
) -> List[VolumeBar]:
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
        for c in reversed(candles)
    ]


def fetch_upstox_expired_futures_candles_v2(
    expired_instrument_key: str,
    access_token: str,
    interval: str = "5minute",
    from_date: str = "2026-11-19",
    to_date: str = "2026-12-19",
) -> List[VolumeBar]:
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


def build_futures_rvol_map(
    fut_bars: List[VolumeBar],
    rvol_window: int = 20,
    assume_utc_if_naive: bool = False,
) -> Dict[str, float]:
    ordered = sorted(
        fut_bars,
        key=lambda b: _to_ist(b.ts, assume_utc_if_naive=assume_utc_if_naive),
    )
    rolling_vols: List[float] = []
    rvol_by_ts: Dict[str, float] = {}

    for fb in ordered:
        ts_ist = _to_ist(fb.ts, assume_utc_if_naive=assume_utc_if_naive)
        ts_iso = ts_ist.isoformat()
        ts_raw = fb.ts.isoformat()

        if len(rolling_vols) >= rvol_window:
            avg_vol = sum(rolling_vols[-rvol_window:]) / rvol_window
            rvol = round(fb.volume / avg_vol, 3) if avg_vol > 0 else 1.0
        else:
            rvol = 1.0

        rvol_by_ts[ts_iso] = rvol
        rvol_by_ts[ts_raw] = rvol
        if fb.volume > 0:
            rolling_vols.append(fb.volume)

    return rvol_by_ts


def attach_futures_volume_and_rvol(
    spot_candles: List[Dict[str, Any]],
    fut_bars: List[VolumeBar],
    rvol_window: int = 20,
    allow_spot_fallback: bool = False,
    assume_utc_if_naive: bool = False,
) -> tuple[List[Dict[str, Any]], Dict[str, int]]:
    vol_map: Dict[str, VolumeBar] = {}
    for b in fut_bars:
        ts_ist = _to_ist(b.ts, assume_utc_if_naive=assume_utc_if_naive)
        vol_map[ts_ist.isoformat()] = b
        vol_map[b.ts.isoformat()] = b

    rvol_by_ts = build_futures_rvol_map(
        fut_bars,
        rvol_window=rvol_window,
        assume_utc_if_naive=assume_utc_if_naive,
    )

    merged_bars: List[Dict[str, Any]] = []
    for c in spot_candles:
        row = dict(c)
        raw_ts = row["timestamp"]
        ts_key = raw_ts if isinstance(raw_ts, str) else raw_ts.isoformat()
        ts_ist_key = _to_ist(ts_key, assume_utc_if_naive=assume_utc_if_naive).isoformat()
        fb = vol_map.get(ts_ist_key) or vol_map.get(ts_key)

        if fb is not None:
            row["v"] = fb.volume
            row["oi"] = fb.oi
        else:
            row["v"] = float(row.get("v", 0.0) or 0.0)
            row["oi"] = float(row.get("oi", 0.0) or 0.0)
            if allow_spot_fallback and row.get("spot_rvol") is None and row.get("rvol") is not None:
                row["spot_rvol"] = row["rvol"]

        merged_bars.append(row)

    enriched, rvol_sources = attach_rvol_to_bars(
        bars=merged_bars,
        fut_rvol_by_ts=rvol_by_ts,
        allow_spot_fallback=allow_spot_fallback,
    )
    return enriched, rvol_sources


def _is_pivot_high(closes: List[float], idx: int, lb: int) -> bool:
    val = closes[idx]
    return all(val >= closes[j] for j in range(idx - lb, idx + lb + 1) if j != idx)


def _is_pivot_low(closes: List[float], idx: int, lb: int) -> bool:
    val = closes[idx]
    return all(val <= closes[j] for j in range(idx - lb, idx + lb + 1) if j != idx)


def _zone_strength(
    tf: str,
    touches: int,
    avg_rvol: float,
    departure_pts: float,
    ref_price: float,
    age_days: float = 0.0,
    decay_per_day: float = 0.96,
    min_decay: float = 0.55,
) -> float:
    tf_weight = {"1w": 1.45, "1d": 1.25, "1h": 1.0, "15m": 0.8}.get(tf, 1.0)
    if touches <= 2:
        freshness = 1.25
    elif touches == 3:
        freshness = 1.0
    else:
        freshness = max(0.55, 1.0 - 0.12 * (touches - 3))

    dep_bps = (departure_pts / ref_price) * 10000.0 if ref_price > 0 else 0.0
    dep_factor = min(1.5, 0.8 + (dep_bps / 80.0))
    vol_factor = min(1.4, max(0.85, 0.75 + 0.35 * avg_rvol))
    age_factor = max(min_decay, decay_per_day ** max(0.0, age_days))
    return round(100.0 * tf_weight * freshness * dep_factor * vol_factor * age_factor, 2)


def build_session_sr_zones(
    candles: List[Dict[str, Any]],
    tf: str,
    session_date: str,
    drawn_from: str,
    drawn_to: str,
    pivot_lookback: int = 2,
    cluster_pct: float = 0.002,
    departure_bars: int = 3,
    min_zone_bps: float = 4.0,
    assume_utc_if_naive: bool = False,
    decay_per_day: float = 0.96,
    min_decay: float = 0.55,
) -> List[SRZone]:
    n = len(candles)
    if n < (2 * pivot_lookback + 1):
        return []

    closes = [float(c["c"]) for c in candles]
    raw_candidates: List[Dict[str, Any]] = []

    for i in range(pivot_lookback, n - pivot_lookback):
        c = candles[i]
        o, h, l, cl = float(c["o"]), float(c["h"]), float(c["l"]), float(c["c"])
        rvol = float(c.get("rvol", 1.0))
        ts_str = str(c["timestamp"])

        end_j = min(n, i + 1 + departure_bars)
        future_high = max(float(candles[j]["h"]) for j in range(i + 1, end_j)) if end_j > i + 1 else h
        future_low = min(float(candles[j]["l"]) for j in range(i + 1, end_j)) if end_j > i + 1 else l

        if _is_pivot_high(closes, i, pivot_lookback):
            min_pad = cl * (min_zone_bps / 10000.0)
            z_low = min(cl, max(o, cl))
            z_high = max(h, z_low + min_pad)
            raw_candidates.append({
                "side": "RESISTANCE",
                "anchor": cl,
                "zone_low": z_low,
                "zone_high": z_high,
                "rvol": rvol,
                "dep": max(0.0, cl - future_low),
                "last_timestamp": ts_str,
            })

        if _is_pivot_low(closes, i, pivot_lookback):
            min_pad = cl * (min_zone_bps / 10000.0)
            z_high = max(cl, min(o, cl))
            z_low = min(l, z_high - min_pad)
            raw_candidates.append({
                "side": "SUPPORT",
                "anchor": cl,
                "zone_low": z_low,
                "zone_high": z_high,
                "rvol": rvol,
                "dep": max(0.0, future_high - cl),
                "last_timestamp": ts_str,
            })

    clusters: List[Dict[str, Any]] = []
    for cand in sorted(raw_candidates, key=lambda x: (x["side"], x["anchor"])):
        merged = False
        for clu in clusters:
            if clu["side"] != cand["side"]:
                continue
            if abs(cand["anchor"] - clu["anchor"]) / clu["anchor"] <= cluster_pct:
                t = clu["touches"] + 1
                clu["anchor"] = (clu["anchor"] * clu["touches"] + cand["anchor"]) / t
                clu["zone_low"] = min(clu["zone_low"], cand["zone_low"])
                clu["zone_high"] = max(clu["zone_high"], cand["zone_high"])
                clu["avg_rvol"] = (clu["avg_rvol"] * clu["touches"] + cand["rvol"]) / t
                clu["dep"] = max(clu["dep"], cand["dep"])
                clu["touches"] = t
                if _to_ist(cand["last_timestamp"], assume_utc_if_naive=assume_utc_if_naive) > _to_ist(
                    clu["last_timestamp"], assume_utc_if_naive=assume_utc_if_naive
                ):
                    clu["last_timestamp"] = cand["last_timestamp"]
                merged = True
                break
        if not merged:
            clusters.append({
                "side": cand["side"],
                "anchor": cand["anchor"],
                "zone_low": cand["zone_low"],
                "zone_high": cand["zone_high"],
                "avg_rvol": cand["rvol"],
                "dep": cand["dep"],
                "touches": 1,
                "last_timestamp": cand["last_timestamp"],
            })

    session_dt = datetime.fromisoformat(session_date).date()
    zones: List[SRZone] = []
    for clu in clusters:
        last_dt = _to_ist(clu["last_timestamp"], assume_utc_if_naive=assume_utc_if_naive).date()
        age_days = max(0.0, float((session_dt - last_dt).days))
        score = _zone_strength(
            tf=tf,
            touches=clu["touches"],
            avg_rvol=clu["avg_rvol"],
            departure_pts=clu["dep"],
            ref_price=clu["anchor"],
            age_days=age_days,
            decay_per_day=decay_per_day,
            min_decay=min_decay,
        )
        anchor = round(clu["anchor"], 2)
        zones.append(
            SRZone(
                id=f"{session_date}-{tf}-{clu['side']}-{anchor}",
                tf=tf,
                side=clu["side"],
                anchor_close=anchor,
                zone_low=round(clu["zone_low"], 2),
                zone_high=round(clu["zone_high"], 2),
                touches=clu["touches"],
                strength_score=score,
                weakening=clu["touches"] >= 4,
                avg_rvol=round(clu["avg_rvol"], 2),
                departure_pts=round(clu["dep"], 2),
                source_tag="LINE_PIVOT_ZONE",
                drawn_from=drawn_from,
                drawn_to=drawn_to,
            )
        )
    return zones


def select_session_sr_balanced(
    daily_candles: List[Dict[str, Any]],
    weekly_candles: List[Dict[str, Any]],
    session_date: str,
    drawn_from: str,
    drawn_to: str,
    spot_open: float,
    top_n_per_side: int = 4,
    assume_utc_if_naive: bool = False,
    flip_buffer_pct: float = 0.0015,
    decay_per_day: float = 0.96,
    min_decay: float = 0.55,
) -> Dict[str, Any]:
    d_zones = build_session_sr_zones(
        daily_candles,
        "1d",
        session_date,
        drawn_from,
        drawn_to,
        assume_utc_if_naive=assume_utc_if_naive,
        decay_per_day=decay_per_day,
        min_decay=min_decay,
    )
    w_zones = build_session_sr_zones(
        weekly_candles,
        "1w",
        session_date,
        drawn_from,
        drawn_to,
        assume_utc_if_naive=assume_utc_if_naive,
        decay_per_day=decay_per_day,
        min_decay=min_decay,
    )
    all_zones = d_zones + w_zones

    for z in all_zones:
        if spot_open > z.zone_high * (1.0 + flip_buffer_pct):
            z.side = "SUPPORT"
        elif spot_open < z.zone_low * (1.0 - flip_buffer_pct):
            z.side = "RESISTANCE"

    def _pick_side(side: Side) -> List[SRZone]:
        cands = [z for z in all_zones if z.side == side]
        key_fn = lambda z: (-z.strength_score, abs(z.anchor_close - spot_open))
        d_pick = sorted([z for z in cands if z.tf == "1d"], key=key_fn)[: top_n_per_side // 2]
        w_pick = sorted([z for z in cands if z.tf == "1w"], key=key_fn)[: top_n_per_side // 2]
        chosen = d_pick + w_pick
        chosen_ids = {z.id for z in chosen}
        if len(chosen) < top_n_per_side:
            rem = [z for z in sorted(cands, key=key_fn) if z.id not in chosen_ids]
            chosen.extend(rem[: top_n_per_side - len(chosen)])
        for idx, z in enumerate(sorted(chosen, key=key_fn), start=1):
            z.rank_side = idx
        return sorted(chosen, key=lambda z: z.rank_side)

    selected = _pick_side("SUPPORT") + _pick_side("RESISTANCE")

    sup_nearest = max((z for z in selected if z.side == "SUPPORT"), key=lambda z: z.zone_high, default=None)
    res_nearest = min((z for z in selected if z.side == "RESISTANCE"), key=lambda z: z.zone_low, default=None)

    ntr = None
    if sup_nearest and res_nearest and res_nearest.zone_low > sup_nearest.zone_high:
        ntr = {
            "sup_price": sup_nearest.zone_high,
            "res_price": res_nearest.zone_low,
            "width_pts": round(res_nearest.zone_low - sup_nearest.zone_high, 2),
            "drawn_from": drawn_from,
            "drawn_to": drawn_to,
        }

    return {
        "session_date": session_date,
        "drawn_from": drawn_from,
        "drawn_to": drawn_to,
        "sr_levels": [asdict(z) for z in selected],
        "no_trade_range": ntr,
    }


def is_valid_zone_break(
    candle: Dict[str, Any],
    zone: Dict[str, Any],
    buffer_bps: float = 8.0,
    min_rvol: float = 1.2,
    require_futures_rvol: bool = True,
) -> Optional[str]:
    rvol = float(candle.get("rvol", 1.0))
    rvol_source = str(candle.get("rvol_source", "missing"))
    gate_ok, _ = evaluate_rvol_gate(
        rvol=rvol,
        rvol_source=rvol_source,
        min_rvol=min_rvol,
        require_futures_rvol=require_futures_rvol,
    )
    if not gate_ok:
        return None

    close = float(candle["c"])
    z_low = float(zone["zone_low"])
    z_high = float(zone["zone_high"])
    buf = close * (buffer_bps / 10000.0)

    if zone["side"] == "RESISTANCE" and close > (z_high + buf):
        return "CE_BREAKOUT"
    if zone["side"] == "SUPPORT" and close < (z_low - buf):
        return "PE_BREAKDOWN"
    return None


def _detect_raw_zone_break(
    candle: Dict[str, Any],
    zone: Dict[str, Any],
    buffer_bps: float = 8.0,
) -> Optional[str]:
    close = float(candle["c"])
    z_low = float(zone["zone_low"])
    z_high = float(zone["zone_high"])
    buf = close * (buffer_bps / 10000.0)

    if zone["side"] == "RESISTANCE" and close > (z_high + buf):
        return "CE_BREAKOUT"
    if zone["side"] == "SUPPORT" and close < (z_low - buf):
        return "PE_BREAKDOWN"
    return None


def _in_no_trade_range(
    spot: float,
    ntr: Optional[Dict[str, Any]],
    min_width_pts: float = 0.0,
) -> bool:
    if not ntr:
        return False
    width = float(ntr.get("width_pts", 0.0))
    if min_width_pts > 0 and width < min_width_pts:
        return False
    return float(ntr["sup_price"]) < spot < float(ntr["res_price"])


def _aggregate_htf_candles(
    candles_5m: List[Dict[str, Any]],
    bucket: str,
    assume_utc_if_naive: bool = False,
) -> List[Dict[str, Any]]:
    buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for c in candles_5m:
        ts = _to_ist(c["timestamp"], assume_utc_if_naive=assume_utc_if_naive)
        if bucket == "1d":
            key = ts.strftime("%Y-%m-%d")
        elif bucket == "1w":
            yr, wk, _ = ts.isocalendar()
            key = f"{yr}-W{wk:02d}"
        else:
            raise ValueError(f"Unsupported HTF bucket: {bucket}")
        buckets[key].append(c)

    out: List[Dict[str, Any]] = []
    for key in sorted(buckets.keys()):
        grp = buckets[key]
        out.append({
            "timestamp": grp[-1]["timestamp"],
            "o": float(grp[0]["o"]),
            "h": max(float(x["h"]) for x in grp),
            "l": min(float(x["l"]) for x in grp),
            "c": float(grp[-1]["c"]),
            "v": sum(float(x.get("v", 0.0)) for x in grp),
            "rvol": round(sum(float(x.get("rvol", 1.0)) for x in grp) / len(grp), 3),
        })
    return out


def _normalize_candle(b: Dict[str, Any]) -> Dict[str, Any]:
    ts = b.get("timestamp") or b.get("ts") or b.get("time")
    return {
        "timestamp": str(ts),
        "o": float(b.get("o", b.get("open", 0.0))),
        "h": float(b.get("h", b.get("high", 0.0))),
        "l": float(b.get("l", b.get("low", 0.0))),
        "c": float(b.get("c", b.get("close", 0.0))),
        "v": float(b.get("v", b.get("volume", 0.0)) or 0.0),
        "rvol": float(b.get("rvol", 1.0) or 1.0),
        "spot_rvol": b.get("spot_rvol"),
    }


def _resolve_candle_source(
    input_path: Optional[Path],
    runs_dir: Path,
    exclude_run_id: str,
) -> Path:
    if input_path is not None:
        if not input_path.exists():
            raise FileNotFoundError(f"Specified --input-candles file not found: {input_path}")
        return input_path

    default_file = runs_dir / "spot_5m_candles.json"
    if default_file.exists():
        return default_file

    candidates = sorted(
        (p for p in runs_dir.glob("*.json") if p.stem != exclude_run_id),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for p in candidates:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            bars = data.get("candles", data) if isinstance(data, dict) else data
            if isinstance(bars, list) and len(bars) > 0:
                print(f"[INFO] spot_5m_candles.json not found; using candles from {p}")
                return p
        except Exception:
            continue

    raise FileNotFoundError(
        f"No candle file found. Pass --input-candles <path> or place spot_5m_candles.json in {runs_dir}"
    )


def _load_spot_candles(input_path: Path, from_date: str, to_date: str) -> List[Dict[str, Any]]:
    raw = json.loads(input_path.read_text(encoding="utf-8"))
    bars = raw.get("candles", raw) if isinstance(raw, dict) else raw
    norm = [_normalize_candle(b) for b in bars if (b.get("timestamp") or b.get("ts") or b.get("time"))]
    filtered = [b for b in norm if from_date <= b["timestamp"][:10] <= to_date]
    filtered.sort(key=lambda x: x["timestamp"])
    return filtered


def run_backtest(
    from_date: str,
    to_date: str,
    run_id: str,
    mode: str = "backtest-1m",
    input_candles_path: Optional[Path] = None,
    runs_dir: Path = Path("sr_strategy/runs"),
    buffer_bps: float = 8.0,
    min_rvol: float = 1.2,
    min_ntr_width_pts: float = 0.0,
    entry_cooldown_bars: int = 3,
    max_daily_trades: int = 5,
    top_n_per_side: int = 4,
    fut_instrument_key: Optional[str] = None,
    fut_expired_key: Optional[str] = None,
    allow_spot_rvol_fallback: bool = False,
    upstox_token: Optional[str] = None,
    assume_utc_if_naive: bool = False,
    daily_lookback_sessions: int = 15,
    weekly_lookback_weeks: int = 6,
    flip_buffer_pct: float = 0.0015,
    decay_per_day: float = 0.96,
    min_decay: float = 0.55,
) -> Path:
    candle_source = _resolve_candle_source(input_candles_path, runs_dir, exclude_run_id=run_id)
    spot_5m = _load_spot_candles(candle_source, from_date, to_date)

    fut_bars: List[VolumeBar] = []
    token = upstox_token or os.getenv("UPSTOX_ACCESS_TOKEN") or os.getenv("UPSTOX_LIVE_ACCESS_TOKEN")
    if token and (fut_instrument_key or fut_expired_key):
        if fut_expired_key:
            fut_bars = fetch_upstox_expired_futures_candles_v2(
                expired_instrument_key=fut_expired_key,
                access_token=token,
                interval="5minute",
                from_date=from_date,
                to_date=to_date,
            )
        else:
            fut_bars = fetch_upstox_futures_candles_v3(
                instrument_key=fut_instrument_key,  # type: ignore[arg-type]
                access_token=token,
                unit="minutes",
                interval=5,
                from_date=from_date,
                to_date=to_date,
            )

    spot_5m, rvol_sources = attach_futures_volume_and_rvol(
        spot_candles=spot_5m,
        fut_bars=fut_bars,
        rvol_window=20,
        allow_spot_fallback=allow_spot_rvol_fallback,
        assume_utc_if_naive=assume_utc_if_naive,
    )

    require_futures_rvol = not allow_spot_rvol_fallback

    by_day: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for c in spot_5m:
        day_key = _to_ist(c["timestamp"], assume_utc_if_naive=assume_utc_if_naive).strftime("%Y-%m-%d")
        by_day[day_key].append(c)

    sessions_out: Dict[str, Any] = {}
    events_out: List[Dict[str, Any]] = []
    prior_5m: List[Dict[str, Any]] = []

    spot_signals = 0
    eligible_entries = 0
    range_blocked = 0
    logged_blocked = 0

    for day in sorted(by_day.keys()):
        day_bars = sorted(
            by_day[day],
            key=lambda x: _to_ist(x["timestamp"], assume_utc_if_naive=assume_utc_if_naive),
        )
        drawn_from = day_bars[0]["timestamp"]
        drawn_to = day_bars[-1]["timestamp"]
        spot_open = float(day_bars[0]["o"])

        daily_hist = (
            _aggregate_htf_candles(prior_5m, "1d", assume_utc_if_naive=assume_utc_if_naive)[
                -daily_lookback_sessions:
            ]
            if prior_5m and daily_lookback_sessions > 0
            else []
        )
        weekly_hist = (
            _aggregate_htf_candles(prior_5m, "1w", assume_utc_if_naive=assume_utc_if_naive)[
                -weekly_lookback_weeks:
            ]
            if prior_5m and weekly_lookback_weeks > 0
            else []
        )

        session_obj = select_session_sr_balanced(
            daily_candles=daily_hist,
            weekly_candles=weekly_hist,
            session_date=day,
            drawn_from=drawn_from,
            drawn_to=drawn_to,
            spot_open=spot_open,
            top_n_per_side=top_n_per_side,
            assume_utc_if_naive=assume_utc_if_naive,
            flip_buffer_pct=flip_buffer_pct,
            decay_per_day=decay_per_day,
            min_decay=min_decay,
        )
        sessions_out[day] = session_obj

        zones = session_obj["sr_levels"]
        ntr = session_obj["no_trade_range"]

        daily_trades = 0
        last_entry_idx: Optional[int] = None

        for idx, bar in enumerate(day_bars):
            ts_str = bar["timestamp"]
            bar_ts_ist = _to_ist(ts_str, assume_utc_if_naive=assume_utc_if_naive)
            if (bar_ts_ist.hour, bar_ts_ist.minute) >= (15, 25):
                continue

            spot = float(bar["c"])
            rvol = float(bar.get("rvol", 1.0))
            rvol_source = str(bar.get("rvol_source", "missing"))

            matched_dir: Optional[str] = None
            matched_zone: Optional[Dict[str, Any]] = None

            for z in zones:
                raw_dir = _detect_raw_zone_break(bar, z, buffer_bps=buffer_bps)
                if raw_dir:
                    matched_dir = raw_dir
                    matched_zone = z
                    break

            if not matched_dir or not matched_zone:
                continue

            spot_signals += 1
            side_opt = "CE" if matched_dir == "CE_BREAKOUT" else "PE"

            gate_ok, gate_reason = evaluate_rvol_gate(
                rvol=rvol,
                rvol_source=rvol_source,
                min_rvol=min_rvol,
                require_futures_rvol=require_futures_rvol,
            )

            if not gate_ok:
                logged_blocked += 1
                status = "LOGGED_BLOCKED"
                reason = f"RVOL gate failed ({gate_reason}: rvol={rvol}, src={rvol_source})"
            elif _in_no_trade_range(spot, ntr, min_width_pts=min_ntr_width_pts):
                range_blocked += 1
                status = "RANGE_BLOCKED"
                reason = f"Inside NTR [{ntr['sup_price']}, {ntr['res_price']}]"
            elif daily_trades >= max_daily_trades:
                logged_blocked += 1
                status = "LOGGED_BLOCKED"
                reason = f"Max daily trades reached ({daily_trades}/{max_daily_trades})"
            elif last_entry_idx is not None and (idx - last_entry_idx) < entry_cooldown_bars:
                logged_blocked += 1
                status = "LOGGED_COOLDOWN"
                reason = "Entry cooldown active"
            else:
                eligible_entries += 1
                daily_trades += 1
                last_entry_idx = idx
                status = "ELIGIBLE_ENTRY"
                reason = (
                    f"{matched_zone['tf']} {matched_zone['side']}"
                    f"@[{matched_zone['zone_low']},{matched_zone['zone_high']}] "
                    f"rvol={rvol} ({rvol_source})"
                )

            events_out.append({
                "timestamp": ts_str,
                "session_date": day,
                "option_type": side_opt,
                "spot_price": spot,
                "rvol": rvol,
                "rvol_source": rvol_source,
                "status": status,
                "reason": reason,
                "zone_id": matched_zone["id"],
            })

        prior_5m.extend(day_bars)

    runs_dir.mkdir(parents=True, exist_ok=True)
    out_path = runs_dir / f"{run_id}.json"
    payload = {
        "run_id": run_id,
        "mode": mode,
        "updated_at": datetime.now().isoformat(),
        "session_sr_policy": {
            "timeframes": ["1d", "1w"],
            "recompute_each_session": True,
            "top_n_per_side": top_n_per_side,
            "clip_to_session": True,
            "buffer_bps": buffer_bps,
            "min_rvol": min_rvol,
            "allow_spot_rvol_fallback": allow_spot_rvol_fallback,
            "min_ntr_width_pts": min_ntr_width_pts,
            "daily_lookback_sessions": daily_lookback_sessions,
            "weekly_lookback_weeks": weekly_lookback_weeks,
            "flip_buffer_pct": flip_buffer_pct,
            "decay_per_day": decay_per_day,
            "min_decay": min_decay,
        },
        "sessions": sessions_out,
        "candles": spot_5m,
        "events": events_out,
        "summary": {
            "sessions": len(sessions_out),
            "bars_5m": len(spot_5m),
            "spot_signals": spot_signals,
            "eligible_entries": eligible_entries,
            "range_blocked": range_blocked,
            "logged_blocked": logged_blocked,
            "rvol_sources": rvol_sources,
        },
    }
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return out_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Run session-SR + Futures RVOL backtest.")
    parser.add_argument("--from-date", required=True)
    parser.add_argument("--to-date", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--mode", default="backtest-1m")
    parser.add_argument("--input-candles", type=Path, default=None)
    parser.add_argument("--buffer-bps", type=float, default=8.0)
    parser.add_argument("--min-rvol", type=float, default=1.2)
    parser.add_argument("--min-ntr-width", type=float, default=0.0)
    add_futures_rvol_args(parser)
    parser.add_argument(
        "--assume-utc-if-naive",
        action="store_true",
        help="Treat timezone-naive candle timestamps as UTC before converting to IST.",
    )
    parser.add_argument("--daily-lookback", type=int, default=15)
    parser.add_argument("--weekly-lookback", type=int, default=6)
    parser.add_argument("--flip-buffer-pct", type=float, default=0.0015)
    parser.add_argument("--decay-per-day", type=float, default=0.96)
    parser.add_argument("--min-decay", type=float, default=0.55)
    args = parser.parse_args()

    out = run_backtest(
        from_date=args.from_date,
        to_date=args.to_date,
        run_id=args.run_id,
        mode=args.mode,
        input_candles_path=args.input_candles,
        buffer_bps=args.buffer_bps,
        min_rvol=args.min_rvol,
        min_ntr_width_pts=args.min_ntr_width,
        fut_instrument_key=args.fut_key,
        fut_expired_key=args.fut_expired_key,
        allow_spot_rvol_fallback=args.allow_spot_rvol_fallback,
        assume_utc_if_naive=args.assume_utc_if_naive,
        daily_lookback_sessions=args.daily_lookback,
        weekly_lookback_weeks=args.weekly_lookback,
        flip_buffer_pct=args.flip_buffer_pct,
        decay_per_day=args.decay_per_day,
        min_decay=args.min_decay,
    )
    print(f"Saved backtest run: {out}")


if __name__ == "__main__":
    main()