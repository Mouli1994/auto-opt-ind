from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Dict, List, Literal, Optional


Side = Literal["SUPPORT", "RESISTANCE"]


@dataclass
class SRZone:
    id: str
    tf: str                  # "1d", "1w", "1h", "15m"
    side: Side
    anchor_close: float      # Step 1: line-chart close pivot
    zone_low: float          # Step 2: candlestick zone lower bound
    zone_high: float         # Step 2: candlestick zone upper bound
    touches: int
    strength_score: float    # Combined HTF + freshness + departure + RVOL score
    weakening: bool          # True when touches >= 4 (per video rule)
    avg_rvol: float
    departure_pts: float
    source_tag: str
    drawn_from: str
    drawn_to: str
    rank_side: int = 0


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
) -> float:
    tf_weight = {"1w": 1.45, "1d": 1.25, "1h": 1.0, "15m": 0.8}.get(tf, 1.0)

    # Freshness decay: 1-2 touches strongest, 3 neutral, 4+ weakening
    if touches <= 2:
        freshness = 1.25
    elif touches == 3:
        freshness = 1.0
    else:
        freshness = max(0.55, 1.0 - 0.12 * (touches - 3))

    # Departure speed normalized to bps
    dep_bps = (departure_pts / ref_price) * 10000.0 if ref_price > 0 else 0.0
    dep_factor = min(1.5, 0.8 + (dep_bps / 80.0))

    # Volume confirmation (RVOL >= 1.5 gets full boost)
    vol_factor = min(1.4, max(0.85, 0.75 + 0.35 * avg_rvol))

    return round(100.0 * tf_weight * freshness * dep_factor * vol_factor, 2)


def build_session_sr_zones(
    candles: List[dict],
    tf: str,
    session_date: str,
    drawn_from: str,
    drawn_to: str,
    pivot_lookback: int = 2,
    cluster_pct: float = 0.002,
    departure_bars: int = 3,
    min_zone_bps: float = 4.0,
) -> List[SRZone]:
    """
    Build S/R zones strictly from candles BEFORE session_date (no look-ahead):
      1. Detect close-price swing pivots (line chart anchor).
      2. Expand each pivot to the candle's wick (high for RES, low for SUP).
      3. Cluster nearby anchors into merged zones with touch count, avg RVOL, and departure.
    """
    n = len(candles)
    if n < (2 * pivot_lookback + 1):
        return []

    closes = [float(c["c"]) for c in candles]
    raw_candidates: List[dict] = []

    for i in range(pivot_lookback, n - pivot_lookback):
        c = candles[i]
        o, h, l, cl = float(c["o"]), float(c["h"]), float(c["l"]), float(c["c"])
        rvol = float(c.get("rvol", 1.0))

        # Departure distance over the next few bars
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
            })

    # Cluster nearby pivots on the same side
    clusters: List[dict] = []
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
            })

    zones: List[SRZone] = []
    for clu in clusters:
        score = _zone_strength(
            tf=tf,
            touches=clu["touches"],
            avg_rvol=clu["avg_rvol"],
            departure_pts=clu["dep"],
            ref_price=clu["anchor"],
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
    daily_candles: List[dict],
    weekly_candles: List[dict],
    session_date: str,
    drawn_from: str,
    drawn_to: str,
    spot_open: float,
    top_n_per_side: int = 4,
) -> Dict:
    """
    Recomputes balanced 1d + 1w zones per session (so 1d isn't crowded out by 1w)
    and outputs the exact session dictionary for RunRecorder.
    """
    d_zones = build_session_sr_zones(daily_candles, "1d", session_date, drawn_from, drawn_to)
    w_zones = build_session_sr_zones(weekly_candles, "1w", session_date, drawn_from, drawn_to)

    all_zones = d_zones + w_zones

    # Assign role flip dynamically relative to session open
    for z in all_zones:
        if z.zone_high < spot_open:
            z.side = "SUPPORT"
        elif z.zone_low > spot_open:
            z.side = "RESISTANCE"

    def _pick_side(side: Side) -> List[SRZone]:
        cands = [z for z in all_zones if z.side == side]
        # Reserve up to half the quota for 1d and half for 1w, sorted by strength then proximity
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