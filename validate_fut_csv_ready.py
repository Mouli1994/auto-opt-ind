from __future__ import annotations

import argparse
import csv
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

REPO_ROOT = Path(__file__).resolve().parent

PROXY_NAME_MARKERS = ("proxy", "spotdiag", "spot_5m", "fallback", "synthetic")


def _detect_provenance(csv_path: Path) -> Tuple[str, bool, List[str]]:
    reasons: List[str] = []
    name_lower = csv_path.name.lower()
    if any(m in name_lower for m in PROXY_NAME_MARKERS):
        reasons.append(f"filename matches proxy marker ({csv_path.name})")

    sidecar_meta = csv_path.with_suffix(".meta.json")
    if sidecar_meta.exists():
        try:
            meta: Dict[str, Any] = json.loads(sidecar_meta.read_text(encoding="utf-8"))
            if meta.get("is_proxy") is True or str(meta.get("source_type", "")).lower().startswith("proxy"):
                reasons.append(f"sidecar metadata marks proxy ({sidecar_meta.name})")
        except Exception as exc:
            reasons.append(f"unreadable sidecar metadata ({exc})")

    if reasons:
        return "proxy", True, reasons
    return "external_csv", False, []


def check_csv(csv_path: Path, allow_proxy_csv: bool) -> str:
    if not csv_path.exists():
        raise FileNotFoundError(f"Missing futures CSV: {csv_path}")

    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or []
        rows = list(reader)

    if not rows:
        raise ValueError(f"Futures CSV has no data rows: {csv_path}")

    lower_cols = {c.lower().strip() for c in fieldnames}
    ts_cols = {"timestamp", "ts", "datetime", "date"}
    vol_cols = {"volume", "v", "vol"}
    if not (lower_cols & ts_cols):
        raise ValueError(f"CSV missing timestamp column. Found: {fieldnames}")
    if not (lower_cols & vol_cols):
        raise ValueError(f"CSV missing volume column. Found: {fieldnames}")

    provenance, is_proxy, reasons = _detect_provenance(csv_path)
    print(
        f"CSV preflight OK: {len(rows)} rows, columns={fieldnames}, "
        f"provenance={provenance}"
    )

    if is_proxy and not allow_proxy_csv:
        raise RuntimeError(
            "Refusing to run futures validation on a proxy CSV without --allow-proxy-csv: "
            + "; ".join(reasons)
        )

    if is_proxy:
        print("[WARN] Running with --allow-proxy-csv; results are parity-only, NOT real NSE_FO validation.")

    return provenance


def _stamp_summary_provenance(summary_csv: Path, csv_path: Path, provenance: str) -> None:
    if not summary_csv.exists():
        return
    with summary_csv.open("r", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        return

    fieldnames = list(rows[0].keys())
    for col in ("csv_provenance", "fut_csv_path"):
        if col not in fieldnames:
            fieldnames.append(col)
    for r in rows:
        r["csv_provenance"] = provenance
        r["fut_csv_path"] = str(csv_path)

    with summary_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Validate a local NIFTY futures 5m CSV (with provenance guard) and run batch gate check."
    )
    parser.add_argument("--fut-csv", required=True, help="Path to futures 5m CSV (timestamp,volume[,oi]).")
    parser.add_argument(
        "--input-candles",
        default=str(REPO_ROOT / "sr_strategy" / "runs" / "spot_5m_candles.json"),
    )
    parser.add_argument("--from-date", default="2026-11-19")
    parser.add_argument("--to-date", default="2026-12-19")
    parser.add_argument("--buffer-bps", type=float, default=8.0)
    parser.add_argument(
        "--allow-proxy-csv",
        action="store_true",
        help="Explicitly allow proxy/spot-derived CSVs for pipeline-parity checks.",
    )
    args = parser.parse_args()

    csv_path = Path(args.fut_csv)
    provenance = check_csv(csv_path, allow_proxy_csv=args.allow_proxy_csv)

    cmd = [
        sys.executable,
        str(REPO_ROOT / "run_fut_validation.py"),
        "--fut-csv",
        str(csv_path),
        "--from-date",
        args.from_date,
        "--to-date",
        args.to_date,
        "--buffer-bps",
        str(args.buffer_bps),
    ]
    if Path(args.input_candles).exists():
        cmd.extend(["--input-candles", args.input_candles])

    subprocess.run(cmd, cwd=REPO_ROOT, check=True)

    summary_csv = REPO_ROOT / "sr_strategy" / "runs" / "fut_validation" / "fut_lock_both_summary.csv"
    _stamp_summary_provenance(summary_csv, csv_path, provenance)


if __name__ == "__main__":
    main()