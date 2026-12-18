from __future__ import annotations

from datetime import date
import os

import nifty_upstox_standalone_backtest as bt

DEFAULT_ENV_PATH = r"C:\Users\sanja\.gemini\antigravity\scratch\auto-opt-ind\.env"


def main() -> None:
    env_path = os.environ.get("ENV_FILE", DEFAULT_ENV_PATH).strip()
    bt.load_env_file(env_path)

    token = os.environ.get("UPSTOX_ACCESS_TOKEN", "").strip()
    spot_key = os.environ.get("NIFTY_SPOT_KEY", bt.DEFAULT_SPOT_KEY).strip()
    ce_key = os.environ.get("NIFTY_CE_KEY", "").strip()
    pe_key = os.environ.get("NIFTY_PE_KEY", "").strip()

    if not (token and ce_key and pe_key):
        missing = [
            name
            for name, val in [
                ("UPSTOX_ACCESS_TOKEN", token),
                ("NIFTY_CE_KEY", ce_key),
                ("NIFTY_PE_KEY", pe_key),
            ]
            if not val
        ]
        raise SystemExit(
            f"Missing required environment variables ({', '.join(missing)}) after loading '{env_path}'."
        )

    from_d = date.fromisoformat(os.environ.get("FROM_DATE", "2026-12-07"))
    to_d = date.fromisoformat(os.environ.get("TO_DATE", "2026-12-16"))
    interval = int(os.environ.get("BAR_INTERVAL", "5"))

    spot_candles = bt.fetch_upstox_v3_candles(
        instrument_key=spot_key,
        from_date=from_d,
        to_date=to_d,
        access_token=token,
        unit="minutes",
        interval=interval,
    )
    ce_candles = bt.fetch_upstox_v3_candles(
        instrument_key=ce_key,
        from_date=from_d,
        to_date=to_d,
        access_token=token,
        unit="minutes",
        interval=interval,
    )
    pe_candles = bt.fetch_upstox_v3_candles(
        instrument_key=pe_key,
        from_date=from_d,
        to_date=to_d,
        access_token=token,
        unit="minutes",
        interval=interval,
    )
    aligned = bt.build_aligned_bars_from_upstox(
        spot_key=spot_key,
        ce_key=ce_key,
        pe_key=pe_key,
        from_date=from_d,
        to_date=to_d,
        access_token=token,
        interval=interval,
        require_all_legs=True,
    )

    print(f"Spot {interval}m candles:    {len(spot_candles)}")
    print(f"CE {interval}m candles:      {len(ce_candles)}")
    print(f"PE {interval}m candles:      {len(pe_candles)}")
    print(f"Aligned {interval}m bars:    {len(aligned)}")
    if aligned:
        print(f"Range:              {aligned[0].timestamp} -> {aligned[-1].timestamp}")


if __name__ == "__main__":
    main()