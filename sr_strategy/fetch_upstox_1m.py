from __future__ import annotations

import argparse
import csv
import gzip
import json
import os
import sys
import urllib.parse
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

IST = ZoneInfo("Asia/Kolkata")
BASE_URL = "https://api.upstox.com/v3/historical-candle"
SEARCH_URL = "https://api.upstox.com/v2/instruments/search"
NSE_BOD_JSON_URLS = [
    "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz",
    "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json",
]


def load_env_file(env_path: Path) -> None:
    if not env_path.exists():
        return
    try:
        from dotenv import load_dotenv  # type: ignore

        load_dotenv(env_path, override=False)
        return
    except Exception:
        pass

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def parse_date(s: str) -> date:
    return datetime.strptime(s, "%Y-%m-%d").date()


def _get_json(url: str, token: str, params: dict | None = None, timeout: float = 30.0) -> dict:
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {token}",
    }
    resp = requests.get(url, headers=headers, params=params, timeout=timeout)
    if resp.status_code >= 400:
        raise RuntimeError(f"HTTP {resp.status_code} for {resp.url}: {resp.text}")
    return resp.json()


def _parse_expiry_date(val: object) -> date | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        # Upstox BOD JSON expiry is epoch ms (or sec if small)
        ts = float(val)
        if ts > 1e12:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=IST).date()
    s = str(val).strip()
    if not s:
        return None
    try:
        return datetime.strptime(s[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def resolve_monthly_fut_key_search(
    symbol: str,
    token: str,
    ref_date: date,
    month_filter: str = "",
) -> tuple[str, str] | None:
    params = {
        "query": symbol,
        "exchanges": "NSE",
        "segments": "NSE_FO",
        "instrument_types": "FUT",
        "expiry": month_filter or "current_month",
        "page_number": 1,
        "records": 50,
    }
    payload = _get_json(SEARCH_URL, token, params=params)
    items = payload.get("data") or []
    candidates: list[tuple[date, str, str]] = []
    for item in items:
        if str(item.get("instrument_type", "")).upper() != "FUT":
            continue
        if bool(item.get("weekly", False)):
            continue
        underlying = str(item.get("underlying_symbol") or item.get("name") or "").upper()
        trading_symbol = str(item.get("trading_symbol") or "").upper()
        if symbol.upper() not in (underlying, trading_symbol) and not trading_symbol.startswith(symbol.upper() + " "):
            continue
        exp = _parse_expiry_date(item.get("expiry"))
        key = str(item.get("instrument_key") or "").strip()
        if not key or exp is None:
            continue
        if month_filter and len(month_filter) == 7:  # YYYY-MM
            if exp.strftime("%Y-%m") != month_filter:
                continue
        candidates.append((exp, key, trading_symbol or key))

    if not candidates and month_filter:
        # Retry with current_month if a specific YYYY-MM wasn't matched by API
        return resolve_monthly_fut_key_search(symbol, token, ref_date, month_filter="")

    active = [c for c in candidates if c[0] >= ref_date]
    pool = active or candidates
    if not pool:
        return None
    pool.sort(key=lambda x: x[0])
    exp, key, label = pool[0]
    return key, f"{label} (expiry={exp.isoformat()})"


def resolve_monthly_fut_key_bod(
    symbol: str,
    ref_date: date,
    month_filter: str = "",
    cache_path: Path = Path("sr_strategy/runs/.cache/nse_instruments.json"),
) -> tuple[str, str] | None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    raw_bytes: bytes | None = None
    for url in NSE_BOD_JSON_URLS:
        try:
            r = requests.get(url, timeout=60.0)
            if r.status_code == 200 and r.content:
                raw_bytes = r.content
                if url.endswith(".gz"):
                    raw_bytes = gzip.decompress(raw_bytes)
                cache_path.write_bytes(raw_bytes)
                break
        except Exception:
            continue

    if raw_bytes is None and cache_path.exists():
        raw_bytes = cache_path.read_bytes()
    if not raw_bytes:
        return None

    records = json.loads(raw_bytes.decode("utf-8"))
    candidates: list[tuple[date, str, str]] = []
    sym_u = symbol.upper()
    for item in records:
        if item.get("segment") != "NSE_FO" or item.get("instrument_type") != "FUT":
            continue
        underlying = str(item.get("underlying_symbol") or item.get("name") or "").upper()
        trading_symbol = str(item.get("trading_symbol") or "").upper()
        if underlying != sym_u and not trading_symbol.startswith(sym_u + " "):
            continue
        if bool(item.get("weekly", False)):
            continue
        exp = _parse_expiry_date(item.get("expiry"))
        key = str(item.get("instrument_key") or "").strip()
        if not key or exp is None:
            continue
        if month_filter and len(month_filter) == 7 and exp.strftime("%Y-%m") != month_filter:
            continue
        candidates.append((exp, key, trading_symbol or key))

    active = [c for c in candidates if c[0] >= ref_date]
    pool = active or candidates
    if not pool:
        return None
    pool.sort(key=lambda x: x[0])
    exp, key, label = pool[0]
    return key, f"{label} (expiry={exp.isoformat()}, source=BOD)"


def resolve_monthly_fut_key(
    symbol: str,
    token: str,
    ref_date: date,
    month_filter: str = "",
) -> tuple[str, str]:
    try:
        hit = resolve_monthly_fut_key_search(symbol, token, ref_date, month_filter=month_filter)
        if hit:
            return hit
    except Exception as exc:
        print(f"Search API lookup failed ({exc}); falling back to BOD JSON...", file=sys.stderr)

    hit = resolve_monthly_fut_key_bod(symbol, ref_date, month_filter=month_filter)
    if hit:
        return hit
    raise RuntimeError(f"Could not auto-resolve monthly FUT instrument_key for {symbol}.")


def fetch_historical_1m(
    instrument_key: str,
    from_date: date,
    to_date: date,
    token: str,
    timeout: float = 30.0,
) -> list[list]:
    encoded_key = urllib.parse.quote(instrument_key, safe="")
    url = f"{BASE_URL}/{encoded_key}/minutes/1/{to_date.isoformat()}/{from_date.isoformat()}"
    payload = _get_json(url, token, timeout=timeout)
    if payload.get("status") != "success":
        raise RuntimeError(f"Upstox API error for {from_date}..{to_date}: {payload}")
    return payload.get("data", {}).get("candles", [])


def fetch_intraday_1m(
    instrument_key: str,
    token: str,
    timeout: float = 30.0,
) -> list[list]:
    encoded_key = urllib.parse.quote(instrument_key, safe="")
    url = f"{BASE_URL}/intraday/{encoded_key}/minutes/1"
    payload = _get_json(url, token, timeout=timeout)
    if payload.get("status") != "success":
        raise RuntimeError(f"Upstox intraday API error: {payload}")
    return payload.get("data", {}).get("candles", [])


def normalize_candles(candles: list[list]) -> dict[str, list[dict[str, object]]]:
    by_day: dict[str, dict[str, dict[str, object]]] = defaultdict(dict)
    for row in candles:
        if len(row) < 6:
            continue
        ts_raw = str(row[0])
        dt = datetime.fromisoformat(ts_raw).astimezone(IST)
        day_str = dt.strftime("%Y-%m-%d")
        ts_iso = dt.isoformat()
        by_day[day_str][ts_iso] = {
            "timestamp": ts_iso,
            "open": float(row[1]),
            "high": float(row[2]),
            "low": float(row[3]),
            "close": float(row[4]),
            "volume": int(float(row[5])),
        }
    return {
        day: [rows[k] for k in sorted(rows.keys())]
        for day, rows in sorted(by_day.items())
    }


def write_day_csv(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f, fieldnames=["timestamp", "open", "high", "low", "close", "volume"]
        )
        writer.writeheader()
        writer.writerows(rows)


def main() -> int:
    ap = argparse.ArgumentParser(description="Fetch 1m futures candles from Upstox V3.")
    ap.add_argument("--env-file", default=".env", help="Path to .env file")
    ap.add_argument("--symbol", default="NIFTY", help="Underlying symbol for auto-resolution")
    ap.add_argument(
        "--month",
        default="",
        help="Optional target expiry month YYYY-MM (defaults to nearest active monthly FUT)",
    )
    ap.add_argument(
        "--instrument-key",
        default="",
        help="Optional explicit NSE_FO|... key (overrides auto-resolve and env)",
    )
    ap.add_argument("--from-date", required=True, help="YYYY-MM-DD")
    ap.add_argument("--to-date", required=True, help="YYYY-MM-DD")
    ap.add_argument(
        "--out-root",
        default="sr_strategy/runs/capture_1s",
        help="Writes <out-root>/YYYY-MM-DD/fut_1m_YYYY-MM-DD.csv",
    )
    ap.add_argument(
        "--chunk-days",
        type=int,
        default=25,
        help="Keep <= 30 to respect V3 1-month minute window",
    )
    ap.add_argument("--include-intraday", action="store_true")
    ap.add_argument("--resolve-only", action="store_true", help="Print resolved key and exit")
    ap.add_argument("--token-env", default="UPSTOX_ACCESS_TOKEN")
    args = ap.parse_args()

    load_env_file(Path(args.env_file))

    token = os.environ.get(args.token_env, "").strip()
    if not token:
        print(f"Missing {args.token_env} in environment or {args.env_file}.", file=sys.stderr)
        return 2

    start_d = parse_date(args.from_date)
    end_d = parse_date(args.to_date)

    instrument_key = (
        args.instrument_key.strip()
        or os.environ.get("UPSTOX_FUT_INSTRUMENT_KEY", "").strip()
        or os.environ.get("UPSTOX_INSTRUMENT_KEY", "").strip()
    )
    if instrument_key:
        desc = "explicit/env"
    else:
        instrument_key, desc = resolve_monthly_fut_key(
            symbol=args.symbol,
            token=token,
            ref_date=end_d,
            month_filter=args.month.strip(),
        )

    print(f"Resolved FUT key: {instrument_key} ({desc})")
    if args.resolve_only:
        return 0

    out_root = Path(args.out_root)
    all_candles: list[list] = []
    cur = start_d
    while cur <= end_d:
        chunk_end = min(end_d, cur + timedelta(days=max(args.chunk_days - 1, 0)))
        print(f"Fetching historical 1m ({instrument_key}): {cur} -> {chunk_end}")
        all_candles.extend(fetch_historical_1m(instrument_key, cur, chunk_end, token))
        cur = chunk_end + timedelta(days=1)

    if args.include_intraday:
        print(f"Fetching intraday 1m ({instrument_key})")
        all_candles.extend(fetch_intraday_1m(instrument_key, token))

    grouped = normalize_candles(all_candles)
    for day_str, rows in grouped.items():
        out_csv = out_root / day_str / f"fut_1m_{day_str}.csv"
        write_day_csv(out_csv, rows)
        print(f"Wrote {len(rows):3d} bars -> {out_csv}")

    print(f"Total session files written: {len(grouped)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
