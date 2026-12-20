from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def archive_baseline(tag: str = "proxy_parity") -> Path:
    runs_dir = REPO_ROOT / "sr_strategy" / "runs"
    val_dir = runs_dir / "fut_validation"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = val_dir / "archive" / f"{tag}_{stamp}"
    dest.mkdir(parents=True, exist_ok=True)

    candidates: List[Path] = [
        val_dir / "fut_lock_both_summary.csv",
        val_dir / "csv-rvol10-buf8_s25_t15_lock_both.json",
        val_dir / "csv-rvol11-buf8_s25_t15_lock_both.json",
        val_dir / "csv-rvol12-buf8_s25_t15_lock_both.json",
        runs_dir / "csv-rvol10-buf8.json",
        runs_dir / "csv-rvol11-buf8.json",
        runs_dir / "csv-rvol12-buf8.json",
        REPO_ROOT / "data" / "nifty_fut_proxy_5m.csv",
        REPO_ROOT / "data" / "nifty_fut_proxy_5m.meta.json",
    ]

    copied: List[Dict[str, Any]] = []
    for src in candidates:
        if not src.exists():
            continue
        target = dest / src.name
        shutil.copy2(src, target)
        copied.append(
            {
                "source": str(src.relative_to(REPO_ROOT)),
                "archived_as": target.name,
                "size_bytes": target.stat().st_size,
                "sha256": _sha256(target),
            }
        )

    manifest = {
        "tag": tag,
        "archived_utc": stamp,
        "is_real_futures_data": False,
        "notes": "Parity/wiring snapshot generated from spot-derived proxy CSV; not live NSE_FO sign-off.",
        "files": copied,
    }
    manifest_path = dest / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    print(f"Archived {len(copied)} artifacts -> {dest}")
    return dest


def main() -> None:
    parser = argparse.ArgumentParser(description="Archive proxy parity validation artifacts with SHA-256 manifest.")
    parser.add_argument("--tag", default="proxy_parity")
    args = parser.parse_args()
    archive_baseline(tag=args.tag)


if __name__ == "__main__":
    main()