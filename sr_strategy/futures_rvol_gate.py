from __future__ import annotations

import argparse
from typing import Any, Dict, Iterable, Optional, Tuple

from sr_strategy.rvol_resolver import resolve_bar_rvol, summarize_rvol_sources


def add_futures_rvol_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--fut-key", default=None, help="Upstox active NIFTY futures instrument key")
    parser.add_argument("--fut-expired-key", default=None, help="Upstox expired NIFTY futures instrument key")
    parser.add_argument(
        "--allow-spot-rvol-fallback",
        action="store_true",
        help="Allow spot-derived RVOL only for diagnostics; never use for live/validation gates.",
    )


def attach_rvol_to_bars(
    bars: Iterable[Dict[str, Any]],
    fut_rvol_by_ts: Dict[str, float],
    allow_spot_fallback: bool = False,
) -> Tuple[list[Dict[str, Any]], Dict[str, int]]:
    enriched: list[Dict[str, Any]] = []
    sources: list[str] = []

    for bar in bars:
        ts = str(bar["timestamp"])
        fut_val: Optional[float] = fut_rvol_by_ts.get(ts)
        rvol, source = resolve_bar_rvol(bar=bar, fut_rvol=fut_val, allow_spot_fallback=allow_spot_fallback)
        updated = dict(bar)
        updated["rvol"] = rvol
        updated["rvol_source"] = source
        enriched.append(updated)
        sources.append(source)

    return enriched, summarize_rvol_sources(sources)


def evaluate_rvol_gate(rvol: float, rvol_source: str, min_rvol: float, require_futures_rvol: bool = True) -> tuple[bool, str]:
    if require_futures_rvol and rvol_source != "futures":
        return False, f"RVOL_SOURCE_{rvol_source.upper()}"
    if rvol < min_rvol:
        return False, "BELOW_MIN_RVOL"
    return True, "PASS"