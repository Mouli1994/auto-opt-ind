from __future__ import annotations

from collections import Counter
from typing import Any, Dict, Iterable, Optional, Tuple


def resolve_bar_rvol(
    bar: Dict[str, Any],
    fut_rvol: Optional[float],
    allow_spot_fallback: bool = False,
) -> Tuple[float, str]:
    """Resolve bar RVOL with explicit provenance tracking."""
    if fut_rvol is not None and fut_rvol > 0:
        return float(fut_rvol), "futures"

    spot_rvol = bar.get("spot_rvol")
    if allow_spot_fallback and spot_rvol is not None and float(spot_rvol) > 0:
        return float(spot_rvol), "spot_proxy"

    return 1.0, "missing"


def summarize_rvol_sources(sources: Iterable[str]) -> Dict[str, int]:
    counts = Counter(sources)
    return {
        "futures": counts.get("futures", 0),
        "spot_proxy": counts.get("spot_proxy", 0),
        "missing": counts.get("missing", 0),
    }