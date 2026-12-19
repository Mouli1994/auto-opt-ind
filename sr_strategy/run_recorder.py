from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .models import Candle, OptionSide, SRLevel, Timeframe

RUNS_DIR = Path(__file__).resolve().parent / "runs"

ClusteredLevel = Tuple[Timeframe, float, str, int, str, float, float]


class RunRecorder:
    """
    Records candles, per-session S/R levels (clipped to each session's drawn_from/drawn_to),
    per-session no-trade ranges, and entry/cooldown events to sr_strategy/runs/<run_id>.json.
    """

    def __init__(
        self,
        run_id: Optional[str] = None,
        mode: str = "dryrun",
        runs_dir: Path = RUNS_DIR,
        cluster_pct: float = 0.002,
        top_n_per_side: int = 4,
    ) -> None:
        self.runs_dir = Path(runs_dir)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.run_id = run_id or f"{mode}-{stamp}"
        self.mode = mode
        self.cluster_pct = cluster_pct
        self.top_n_per_side = top_n_per_side

        self.candles: List[dict] = []
        self.events: List[dict] = []
        self.sessions: Dict[str, dict] = {}
        self._active_session_key: Optional[str] = None
        self._session_last_ts: Dict[str, str] = {}

    def record_candle(self, c: Candle) -> None:
        day_key = c.timestamp.date().isoformat()
        ts_iso = c.timestamp.isoformat()
        self.candles.append(
            {
                "ts": ts_iso,
                "o": round(c.open, 2),
                "h": round(c.high, 2),
                "l": round(c.low, 2),
                "c": round(c.close, 2),
                "v": round(c.volume, 2),
            }
        )
        self._session_last_ts[day_key] = ts_iso
        if day_key in self.sessions:
            self.sessions[day_key]["drawn_to"] = ts_iso
            for lvl in self.sessions[day_key]["sr_levels"]:
                lvl["drawn_to"] = ts_iso
            ntr = self.sessions[day_key].get("no_trade_range")
            if ntr is not None:
                ntr["drawn_to"] = ts_iso

    def _cluster_and_cap(
        self, levels: List[SRLevel], anchor_price: Optional[float]
    ) -> List[ClusteredLevel]:
        filtered = [lvl for lvl in levels if lvl.timeframe.value in {"1d", "1w"}]
        if not filtered:
            return []

        by_side: Dict[str, List[SRLevel]] = {"SUPPORT": [], "RESISTANCE": []}
        for lvl in filtered:
            by_side[lvl.side.value].append(lvl)

        selected: List[ClusteredLevel] = []
        for _, items in by_side.items():
            ordered = sorted(items, key=lambda x: x.price)
            clusters: List[List[SRLevel]] = []
            for lvl in ordered:
                if not clusters:
                    clusters.append([lvl])
                    continue
                cluster_price = sum(x.price for x in clusters[-1]) / len(clusters[-1])
                tol = max(cluster_price * self.cluster_pct, 1.0)
                if abs(lvl.price - cluster_price) <= tol:
                    clusters[-1].append(lvl)
                else:
                    clusters.append([lvl])

            merged: List[ClusteredLevel] = []
            for grp in clusters:
                best = max(grp, key=lambda x: (x.touches, x.timeframe.value == "1w"))
                avg_price = sum(x.price for x in grp) / len(grp)
                raw_lows = [getattr(x, "zone_low", None) for x in grp if getattr(x, "zone_low", None) is not None]
                raw_highs = [getattr(x, "zone_high", None) for x in grp if getattr(x, "zone_high", None) is not None]
                zone_low = min(min(raw_lows) if raw_lows else avg_price, avg_price)
                zone_high = max(max(raw_highs) if raw_highs else avg_price, avg_price)
                total_touches = sum(int(x.touches) for x in grp)
                merged.append(
                    (
                        best.timeframe,
                        avg_price,
                        best.side.value,
                        total_touches,
                        best.source_tag,
                        zone_low,
                        zone_high,
                    )
                )

            if anchor_price is not None:
                merged.sort(key=lambda item: (abs(item[1] - anchor_price), -item[3]))
            else:
                merged.sort(key=lambda item: -item[3])
            selected.extend(merged[: self.top_n_per_side])

        return selected

    def begin_session(
        self,
        session_date_str: str,
        drawn_from_iso: str,
        drawn_to_iso: str,
        levels: List[SRLevel],
        spot_price: Optional[float] = None,
    ) -> None:
        self._active_session_key = session_date_str
        capped = self._cluster_and_cap(levels, spot_price)

        supports = sorted([item for item in capped if item[2] == "SUPPORT"], key=lambda item: item[1])
        resistances = sorted([item for item in capped if item[2] == "RESISTANCE"], key=lambda item: item[1])

        sup_below = [item for item in supports if spot_price is None or item[1] <= spot_price]
        res_above = [item for item in resistances if spot_price is None or item[1] >= spot_price]
        nearest_sup_price = sup_below[-1][1] if sup_below else (supports[0][1] if supports else None)
        nearest_res_price = res_above[0][1] if res_above else (resistances[-1][1] if resistances else None)

        serialized_levels = []
        for side_list in (supports, resistances):
            for idx, (tf, price, side, touches, source_tag, z_low, z_high) in enumerate(side_list, start=1):
                serialized_levels.append(
                    {
                        "id": f"{session_date_str}-{tf.value}-{side}-{round(price, 2)}",
                        "tf": tf.value,
                        "side": side,
                        "price": round(price, 2),
                        "zone_low": round(z_low, 2),
                        "zone_high": round(z_high, 2),
                        "touches": touches,
                        "source_tag": source_tag,
                        "rank_side": idx,
                        "drawn_from": drawn_from_iso,
                        "drawn_to": drawn_to_iso,
                    }
                )

        no_trade_range = None
        if (
            nearest_sup_price is not None
            and nearest_res_price is not None
            and nearest_res_price > nearest_sup_price
        ):
            no_trade_range = {
                "sup_price": round(nearest_sup_price, 2),
                "res_price": round(nearest_res_price, 2),
                "width_pts": round(nearest_res_price - nearest_sup_price, 2),
                "drawn_from": drawn_from_iso,
                "drawn_to": drawn_to_iso,
            }

        self.sessions[session_date_str] = {
            "session_date": session_date_str,
            "drawn_from": drawn_from_iso,
            "drawn_to": drawn_to_iso,
            "sr_levels": serialized_levels,
            "no_trade_range": no_trade_range,
        }

    def set_sr_levels(self, levels: List[SRLevel]) -> None:
        key = self._active_session_key or datetime.now().date().isoformat()
        start_ts = self._session_last_ts.get(key, f"{key}T09:15:00+05:30")
        end_ts = self._session_last_ts.get(key, f"{key}T15:30:00+05:30")
        self.begin_session(key, start_ts, end_ts, levels)

    def record_event(
        self,
        ts: datetime,
        direction: OptionSide,
        spot_price: float,
        trigger_source: str,
        status: str,
        reasons: List[str],
    ) -> None:
        self.events.append(
            {
                "ts": ts.isoformat(),
                "session_date": ts.date().isoformat(),
                "direction": direction.value,
                "spot": round(spot_price, 2),
                "src": trigger_source,
                "status": status,
                "reasons": list(reasons),
            }
        )

    def save(self) -> Path:
        out_path = self.runs_dir / f"{self.run_id}.json"
        flat_summary: List[dict] = []
        for s_key in sorted(self.sessions.keys()):
            for lvl in self.sessions[s_key]["sr_levels"]:
                flat_summary.append(
                    {
                        "session_date": s_key,
                        "tf": lvl["tf"],
                        "price": lvl["price"],
                        "zone_low": lvl["zone_low"],
                        "zone_high": lvl["zone_high"],
                        "side": lvl["side"],
                        "touches": lvl["touches"],
                        "source_tag": lvl["source_tag"],
                        "drawn_from": lvl["drawn_from"],
                        "drawn_to": lvl["drawn_to"],
                    }
                )

        payload = {
            "run_id": self.run_id,
            "mode": self.mode,
            "updated_at": datetime.now().isoformat(),
            "session_sr_policy": {
                "timeframes": ["1d", "1w"],
                "recompute_each_session": True,
                "cluster_pct": self.cluster_pct,
                "top_n_per_side": self.top_n_per_side,
                "clip_to_session": True,
            },
            "sessions": self.sessions,
            "sr_levels": flat_summary,
            "candles": self.candles,
            "events": self.events,
        }
        out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return out_path