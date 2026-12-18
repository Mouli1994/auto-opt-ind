from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlencode

import requests

ENV_PATH = Path(r"C:\Users\sanja\.gemini\antigravity\scratch\auto-opt-ind\.env")
CONTRACTS_URL = "https://api.upstox.com/v2/option/contract"


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def fetch_contracts(token: str, underlying_key: str = "NSE_INDEX|Nifty 50") -> List[Dict[str, Any]]:
    resp = requests.get(
        CONTRACTS_URL,
        params={"instrument_key": underlying_key},
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
        },
        timeout=20,
    )
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("status") != "success":
        raise RuntimeError(f"Upstox contract lookup failed: {payload}")
    data = payload.get("data", [])
    return data if isinstance(data, list) else []


def main() -> None:
    load_env(ENV_PATH)
    token = os.environ.get("UPSTOX_ACCESS_TOKEN", "").strip()
    if not token:
        raise SystemExit("UPSTOX_ACCESS_TOKEN not found in .env or environment.")

    target_strike = float(os.environ.get("STRIKE_PRICE", "25650"))
    contracts = fetch_contracts(token)

    expiries = sorted({str(c.get("expiry", "")) for c in contracts if c.get("expiry")})
    print("Available NIFTY option expiries:")
    for exp in expiries:
        print(f"  - {exp}")

    print(f"\nMatching CE / PE instrument_key values for strike {target_strike:g}:")
    matches = [
        c for c in contracts
        if c.get("strike_price") is not None and float(c["strike_price"]) == target_strike
    ]
    for m in sorted(matches, key=lambda x: (str(x.get("expiry", "")), str(x.get("instrument_type", "")))):
        print(
            f"  Expiry: {m.get('expiry')} | Type: {m.get('instrument_type')} | "
            f"Key: {m.get('instrument_key')} | Symbol: {m.get('trading_symbol')}"
        )


if __name__ == "__main__":
    main()