from __future__ import annotations

import argparse
import csv
import gzip
import io
import json
import os
import random
import signal
import threading
import time
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

IST = ZoneInfo("Asia/Kolkata")
DEFAULT_SPOT_KEY = "NSE_INDEX|Nifty 50"
QUOTE_URL = "https://api.upstox.com/v2/market-quote/quotes"
SEARCH_URL = "https://api.upstox.com/v2/instruments/search"
NSE_BOD_JSON_GZ_URL = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"

HEADERS_BASE = {
    "Accept": "application/json",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
}

CSV_COLUMNS = [
    "ts_ist",
    "ts_epoch_ms",
    "symbol_role",
    "instrument_key",
    "instrument_token",
    "trading_symbol",
    "expiry",
    "last_price",
    "volume_cum",
    "volume_delta",
    "oi",
    "average_price",
    "net_change",
    "bid_px",
    "bid_qty",
    "ask_px",
    "ask_qty",
    "spread",
    "ohlc_open",
    "ohlc_high",
    "ohlc_low",
    "ohlc_close",
    "quote_timestamp",
]


def load_dotenv_if_present(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def extract_item(data: dict[str, Any], key: str) -> dict[str, Any]:
    if key in data and isinstance(data[key], dict):
        return data[key]
    encoded = key.replace("|", ":")
    if encoded in data and isinstance(data[encoded], dict):
        return data[encoded]
    for v in data.values():
        if isinstance(v, dict) and v.get("instrument_token") == key:
            return v
    return {}


def _parse_expiry_date(raw: Any) -> datetime | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if s.isdigit() and len(s) >= 10:
        val = int(s)
        if val > 10_000_000_000:
            val /= 1000.0
        return datetime.fromtimestamp(val, tz=IST)
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%d-%b-%Y"):
        try:
            return datetime.strptime(s[:10], fmt).replace(tzinfo=IST)
        except ValueError:
            continue
    return None


def _parse_retry_after(resp: requests.Response | None) -> float | None:
    if resp is None:
        return None
    raw = (resp.headers.get("Retry-After") or "").strip()
    if not raw:
        return None
    try:
        return max(0.5, float(raw))
    except ValueError:
        try:
            dt = parsedate_to_datetime(raw)
            now = datetime.now(dt.tzinfo or IST)
            return max(0.5, (dt - now).total_seconds())
        except Exception:
            return None


def _normalize_row(raw: dict[str, Any]) -> dict[str, Any]:
    def f(k: str) -> float:
        v = raw.get(k)
        if v is None or v == "":
            return 0.0
        try:
            return float(v)
        except (ValueError, TypeError):
            return 0.0

    def i(k: str) -> int:
        v = raw.get(k)
        if v is None or v == "":
            return 0
        try:
            return int(float(v))
        except (ValueError, TypeError):
            return 0

    ts_ist = str(raw.get("ts_ist") or "")
    date_part = ts_ist[:10] if len(ts_ist) >= 10 else datetime.now(IST).strftime("%Y-%m-%d")
    role = str(raw.get("symbol_role") or "unknown").strip().lower() or "unknown"

    return {
        "date": date_part,
        "role": role,
        "ts_ist": ts_ist,
        "ts_epoch_ms": i("ts_epoch_ms"),
        "symbol_role": role,
        "instrument_key": str(raw.get("instrument_key") or ""),
        "instrument_token": str(raw.get("instrument_token") or ""),
        "trading_symbol": str(raw.get("trading_symbol") or ""),
        "expiry": str(raw.get("expiry") or ""),
        "last_price": f("last_price"),
        "volume_cum": f("volume_cum"),
        "volume_delta": f("volume_delta"),
        "oi": f("oi"),
        "average_price": f("average_price"),
        "net_change": f("net_change"),
        "bid_px": f("bid_px"),
        "bid_qty": i("bid_qty"),
        "ask_px": f("ask_px"),
        "ask_qty": i("ask_qty"),
        "spread": f("spread"),
        "ohlc_open": f("ohlc_open"),
        "ohlc_high": f("ohlc_high"),
        "ohlc_low": f("ohlc_low"),
        "ohlc_close": f("ohlc_close"),
        "quote_timestamp": str(raw.get("quote_timestamp") or ""),
    }


def compact_jsonl_to_parquet(
    jsonl_path: Path,
    parquet_root: Path,
    checkpoint_path: Path,
    compression: str = "zstd",
) -> int:
    """Incrementally compacts JSONL lines into Hive-partitioned Parquet files."""
    if not jsonl_path.exists():
        return 0
    try:
        import pyarrow as pa  # type: ignore
        import pyarrow.parquet as pq  # type: ignore
    except Exception:
        print("[COMPACT] pyarrow not installed; skipping Parquet compaction.")
        return 0

    offset = 0
    if checkpoint_path.exists():
        try:
            ckpt = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            offset = int(ckpt.get("byte_offset") or 0)
        except Exception:
            offset = 0

    file_size = jsonl_path.stat().st_size
    if offset > file_size:
        offset = 0
    if offset == file_size:
        return 0

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    new_offset = offset
    rows_read = 0

    with jsonl_path.open("rb") as f:
        f.seek(offset)
        while True:
            line = f.readline()
            if not line:
                break
            if not line.endswith(b"\n"):
                break
            new_offset = f.tell()
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                continue
            row = _normalize_row(obj)
            grouped.setdefault((row["date"], row["role"]), []).append(row)
            rows_read += 1

    if not grouped:
        return 0

    schema = pa.schema([
        ("date", pa.string()),
        ("role", pa.string()),
        ("ts_ist", pa.string()),
        ("ts_epoch_ms", pa.int64()),
        ("symbol_role", pa.string()),
        ("instrument_key", pa.string()),
        ("instrument_token", pa.string()),
        ("trading_symbol", pa.string()),
        ("expiry", pa.string()),
        ("last_price", pa.float64()),
        ("volume_cum", pa.float64()),
        ("volume_delta", pa.float64()),
        ("oi", pa.float64()),
        ("average_price", pa.float64()),
        ("net_change", pa.float64()),
        ("bid_px", pa.float64()),
        ("bid_qty", pa.int64()),
        ("ask_px", pa.float64()),
        ("ask_qty", pa.int64()),
        ("spread", pa.float64()),
        ("ohlc_open", pa.float64()),
        ("ohlc_high", pa.float64()),
        ("ohlc_low", pa.float64()),
        ("ohlc_close", pa.float64()),
        ("quote_timestamp", pa.string()),
    ])

    stamp = datetime.now(IST).strftime("%Y%m%dT%H%M%S")
    for (date_str, role), rows in grouped.items():
        part_dir = parquet_root / f"date={date_str}" / f"role={role}"
        part_dir.mkdir(parents=True, exist_ok=True)
        out_file = part_dir / f"part-{stamp}-{os.getpid()}.parquet"
        table = pa.Table.from_pylist(rows, schema=schema)
        pq.write_table(table, out_file, compression=compression)

    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = checkpoint_path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps({"byte_offset": new_offset, "updated_at_ist": datetime.now(IST).isoformat()}),
        encoding="utf-8",
    )
    os.replace(tmp, checkpoint_path)
    print(f"[COMPACT] Wrote {rows_read} rows -> {parquet_root} ({compression})")
    return rows_read


class FuturesContractResolver:
    """Dynamically resolves and rotates the active Nifty futures instrument_key."""

    def __init__(
        self,
        session: requests.Session,
        token: str,
        cache_path: Path,
        underlying: str = "NIFTY",
        roll_days: int = 0,
        expiry_mode: str = "current_month",
    ) -> None:
        self.session = session
        self.token = token
        self.cache_path = cache_path
        self.underlying = underlying.upper()
        self.roll_days = max(0, int(roll_days))
        self.expiry_mode = expiry_mode
        self.current_key: str | None = None
        self.current_meta: dict[str, str] = {}
        self._last_resolved_date: str | None = None

    def _load_cache(self) -> dict[str, Any] | None:
        if not self.cache_path.exists():
            return None
        try:
            return json.loads(self.cache_path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _save_cache(self, key: str, meta: dict[str, str], source: str) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "resolved_at_ist": datetime.now(IST).isoformat(),
            "source": source,
            "underlying": self.underlying,
            "instrument_key": key,
            "meta": meta,
        }
        tmp = self.cache_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, self.cache_path)

    def _resolve_via_search_api(self, cutoff_dt: datetime) -> tuple[str, dict[str, str]] | None:
        headers = {**HEADERS_BASE, "Authorization": f"Bearer {self.token}"}
        params = {
            "query": self.underlying,
            "exchanges": "NSE",
            "segments": "FO",
            "instrument_types": "FUT",
            "expiry": self.expiry_mode,
            "records": "30",
        }
        resp = self.session.get(SEARCH_URL, params=params, headers=headers, timeout=10)
        resp.raise_for_status()
        items = (resp.json() or {}).get("data") or []
        candidates: list[tuple[datetime, str, dict[str, str]]] = []
        for row in items:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("name") or row.get("underlying_symbol") or row.get("symbol") or "").upper()
            if self.underlying not in sym:
                continue
            key = str(row.get("instrument_key") or "").strip()
            if not key:
                continue
            exp_dt = _parse_expiry_date(row.get("expiry"))
            if exp_dt is None or exp_dt < cutoff_dt:
                continue
            meta = {
                "trading_symbol": str(row.get("trading_symbol") or row.get("symbol") or ""),
                "expiry": exp_dt.strftime("%Y-%m-%d"),
            }
            candidates.append((exp_dt, key, meta))
        if not candidates:
            return None
        candidates.sort(key=lambda x: x[0])
        _, best_key, best_meta = candidates[0]
        return best_key, best_meta

    def _resolve_via_bod_master(self, cutoff_dt: datetime) -> tuple[str, dict[str, str]] | None:
        resp = self.session.get(NSE_BOD_JSON_GZ_URL, headers=HEADERS_BASE, timeout=25)
        resp.raise_for_status()
        raw = resp.content
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
        rows = json.loads(raw.decode("utf-8"))
        if not isinstance(rows, list):
            return None

        candidates: list[tuple[datetime, str, dict[str, str]]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("segment") or "") != "NSE_FO":
                continue
            if str(row.get("instrument_type") or "") != "FUT":
                continue
            if str(row.get("name") or "").upper() != self.underlying:
                continue
            key = str(row.get("instrument_key") or "").strip()
            if not key:
                continue
            exp_dt = _parse_expiry_date(row.get("expiry") or row.get("expiry_date"))
            if exp_dt is None or exp_dt < cutoff_dt:
                continue
            meta = {
                "trading_symbol": str(row.get("trading_symbol") or row.get("symbol") or ""),
                "expiry": exp_dt.strftime("%Y-%m-%d"),
            }
            candidates.append((exp_dt, key, meta))

        if not candidates:
            return None
        candidates.sort(key=lambda x: x[0])
        _, best_key, best_meta = candidates[0]
        return best_key, best_meta

    def resolve(self, force: bool = False) -> str:
        now_ist = datetime.now(IST)
        today_str = now_ist.strftime("%Y-%m-%d")
        if not force and self.current_key and self._last_resolved_date == today_str:
            return self.current_key

        cutoff_dt = (now_ist + timedelta(days=self.roll_days)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )

        for source, fn in (
            ("search_api", self._resolve_via_search_api),
            ("bod_master", self._resolve_via_bod_master),
        ):
            try:
                found = fn(cutoff_dt)
                if found:
                    key, meta = found
                    changed = key != self.current_key
                    self.current_key = key
                    self.current_meta = meta
                    self._last_resolved_date = today_str
                    self._save_cache(key, meta, source)
                    if changed:
                        print(
                            f"[ROTATE] Active {self.underlying} FUT -> {key} "
                            f"({meta.get('trading_symbol', '')} exp={meta.get('expiry', '')}, via {source})"
                        )
                    return key
            except Exception as exc:
                print(f"[ROTATE] {source} lookup failed: {str(exc)[:140]}")

        cached = self._load_cache()
        if cached and cached.get("instrument_key"):
            key = str(cached["instrument_key"])
            self.current_key = key
            self.current_meta = dict(cached.get("meta") or {})
            self._last_resolved_date = today_str
            print(f"[ROTATE] Using cached FUT key -> {key}")
            return key

        raise RuntimeError(f"Unable to dynamically resolve active {self.underlying} futures instrument_key")


def main() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    load_dotenv_if_present(repo_root / ".env")

    ap = argparse.ArgumentParser(description="Capture Nifty 50 spot and auto-rotated Nifty futures.")
    ap.add_argument("--spot-key", default=os.getenv("UPSTOX_SPOT_KEY") or DEFAULT_SPOT_KEY)
    ap.add_argument("--fut-key", default="", help="Optional override; leave empty for automatic rotation.")
    ap.add_argument("--underlying", default="NIFTY")
    ap.add_argument("--roll-days", type=int, default=0)
    ap.add_argument("--expiry-mode", default="current_month", choices=["current_month", "next_month"])
    ap.add_argument("--interval", type=float, default=1.5)
    ap.add_argument("--max-backoff-sec", type=float, default=30.0)
    ap.add_argument("--flush-every", type=int, default=10)
    ap.add_argument("--live-formats", default="jsonl", help="Live append formats: jsonl,csv")
    ap.add_argument("--parquet-compression", default="zstd", choices=["zstd", "snappy", "gzip"])
    ap.add_argument("--compact-every-sec", type=float, default=3600.0, help="0 = only on exit.")
    ap.add_argument("--compact-only", action="store_true", help="Compact existing JSONL to Parquet and exit.")
    ap.add_argument("--date", default="", help="Target YYYY-MM-DD for --compact-only.")
    ap.add_argument("--out-dir", type=Path, default=Path("sr_strategy/runs/capture_1s"))
    ap.add_argument("--duration-sec", type=float, default=0.0)
    args = ap.parse_args()

    session_date = args.date.strip() or datetime.now(IST).strftime("%Y-%m-%d")
    day_dir = args.out_dir / session_date
    day_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = day_dir / f"nifty_1s_{session_date}.jsonl"
    csv_path = day_dir / f"nifty_1s_{session_date}.csv"
    parquet_root = args.out_dir / "parquet"
    ckpt_path = day_dir / ".compact_ckpt.json"

    if args.compact_only:
        compact_jsonl_to_parquet(jsonl_path, parquet_root, ckpt_path, compression=args.parquet_compression)
        return

    token = (
        os.getenv("UPSTOX_PAPER_TOKEN")
        or os.getenv("UPSTOX_LIVE_ACCESS_TOKEN")
        or os.getenv("UPSTOX_ACCESS_TOKEN")
        or ""
    ).strip()
    if not token:
        raise SystemExit("Missing Upstox token in environment/.env")

    live_formats = {x.strip().lower() for x in args.live_formats.split(",") if x.strip()}
    if "jsonl" not in live_formats:
        live_formats.add("jsonl")

    csv_file = None
    csv_writer = None
    if "csv" in live_formats:
        new_file = not csv_path.exists()
        csv_file = csv_path.open("a", newline="", encoding="utf-8")
        csv_writer = csv.DictWriter(csv_file, fieldnames=CSV_COLUMNS)
        if new_file:
            csv_writer.writeheader()

    jsonl_file = jsonl_path.open("a", encoding="utf-8")

    stop_event = threading.Event()

    def _handle_stop(_sig: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_stop)

    session = requests.Session()
    headers = {**HEADERS_BASE, "Authorization": f"Bearer {token}"}

    resolver = FuturesContractResolver(
        session=session,
        token=token,
        cache_path=args.out_dir / "active_fut_key.json",
        underlying=args.underlying,
        roll_days=args.roll_days,
        expiry_mode=args.expiry_mode,
    )

    if args.fut_key.strip():
        fut_key = args.fut_key.strip()
        fut_meta: dict[str, str] = {}
        print(f"[CAPTURE_1S] Using explicit --fut-key={fut_key}")
    else:
        fut_key = resolver.resolve(force=True)
        fut_meta = resolver.current_meta

    prev_vol: dict[str, float] = {}
    buffer: list[dict[str, Any]] = []
    polls = 0
    errors = 0
    rate_limits = 0
    backoff_streak = 0
    empty_fut_streak = 0
    start_mono = time.monotonic()
    last_compact_mono = start_mono

    def flush() -> None:
        nonlocal buffer
        if not buffer:
            return
        for r in buffer:
            jsonl_file.write(json.dumps(r, ensure_ascii=False) + "\n")
        jsonl_file.flush()
        if csv_writer is not None:
            csv_writer.writerows(buffer)
            csv_file.flush()  # type: ignore[union-attr]
        buffer = []

    print(
        f"[CAPTURE_1S] Live WAL={jsonl_path} | formats={sorted(live_formats)} | "
        f"parquet_root={parquet_root} ({args.parquet_compression}) | interval={args.interval}s"
    )

    try:
        while not stop_event.is_set():
            if args.duration_sec > 0 and (time.monotonic() - start_mono) >= args.duration_sec:
                break

            t0 = time.monotonic()
            now_ist = datetime.now(IST)
            epoch_ms = int(now_ist.timestamp() * 1000)
            sleep_override: float | None = None

            if not args.fut_key.strip():
                new_key = resolver.resolve(force=False)
                if new_key != fut_key:
                    fut_key = new_key
                    fut_meta = resolver.current_meta
                    prev_vol.pop("fut", None)
                    empty_fut_streak = 0

            try:
                keys_param = f"{args.spot_key},{fut_key}"
                resp = session.get(QUOTE_URL, params={"instrument_key": keys_param}, headers=headers, timeout=5)
                if resp.status_code == 429:
                    rate_limits += 1
                    errors += 1
                    backoff_streak += 1
                    retry_after = _parse_retry_after(resp)
                    exp_wait = min(args.max_backoff_sec, 2.0 * (2 ** (backoff_streak - 1)))
                    wait_sec = max(exp_wait, retry_after or 0.0) + random.uniform(0.1, 0.75)
                    sleep_override = wait_sec
                    print(f"[CAPTURE_1S] 429 rate-limit #{rate_limits} (err#{errors}); backing off {wait_sec:.1f}s")
                else:
                    resp.raise_for_status()
                    backoff_streak = 0
                    data = (resp.json() or {}).get("data") or {}

                    fut_item = extract_item(data, fut_key)
                    if not fut_item and not args.fut_key.strip():
                        empty_fut_streak += 1
                        if empty_fut_streak >= 5:
                            refreshed = resolver.resolve(force=True)
                            if refreshed != fut_key:
                                fut_key = refreshed
                                fut_meta = resolver.current_meta
                                prev_vol.pop("fut", None)
                            empty_fut_streak = 0
                    else:
                        empty_fut_streak = 0

                    for role, key, meta in (
                        ("spot", args.spot_key, {}),
                        ("fut", fut_key, fut_meta),
                    ):
                        item = extract_item(data, key)
                        if not item:
                            continue

                        vol_cum = float(item.get("volume") or 0.0)
                        if role in prev_vol:
                            vol_delta = max(0.0, vol_cum - prev_vol[role]) if vol_cum > 0 else 0.0
                        else:
                            vol_delta = 0.0
                        if vol_cum > 0:
                            prev_vol[role] = vol_cum

                        depth = item.get("depth") or {}
                        buys = depth.get("buy") or []
                        sells = depth.get("sell") or []
                        bid_px = float(buys[0].get("price") or 0.0) if buys else 0.0
                        bid_qty = int(buys[0].get("quantity") or 0) if buys else 0
                        ask_px = float(sells[0].get("price") or 0.0) if sells else 0.0
                        ask_qty = int(sells[0].get("quantity") or 0) if sells else 0
                        spread = round(ask_px - bid_px, 2) if (bid_px > 0 and ask_px >= bid_px) else 0.0

                        ohlc = item.get("ohlc") or {}
                        buffer.append({
                            "ts_ist": now_ist.isoformat(),
                            "ts_epoch_ms": epoch_ms,
                            "symbol_role": role,
                            "instrument_key": key,
                            "instrument_token": str(item.get("instrument_token") or ""),
                            "trading_symbol": str(item.get("symbol") or meta.get("trading_symbol") or ""),
                            "expiry": meta.get("expiry", ""),
                            "last_price": float(item.get("last_price") or 0.0),
                            "volume_cum": vol_cum,
                            "volume_delta": vol_delta,
                            "oi": float(item.get("oi") or 0.0),
                            "average_price": float(item.get("average_price") or 0.0),
                            "net_change": float(item.get("net_change") or 0.0),
                            "bid_px": bid_px,
                            "bid_qty": bid_qty,
                            "ask_px": ask_px,
                            "ask_qty": ask_qty,
                            "spread": spread,
                            "ohlc_open": float(ohlc.get("open") or 0.0),
                            "ohlc_high": float(ohlc.get("high") or 0.0),
                            "ohlc_low": float(ohlc.get("low") or 0.0),
                            "ohlc_close": float(ohlc.get("close") or 0.0),
                            "quote_timestamp": str(item.get("timestamp") or ""),
                        })

                    polls += 1
                    if polls % max(1, args.flush_every) == 0:
                        flush()
                    if args.compact_every_sec > 0 and (time.monotonic() - last_compact_mono) >= args.compact_every_sec:
                        flush()
                        compact_jsonl_to_parquet(jsonl_path, parquet_root, ckpt_path, compression=args.parquet_compression)
                        last_compact_mono = time.monotonic()
                    if polls % 30 == 0:
                        print(f"[CAPTURE_1S] polls={polls} errors={errors} 429s={rate_limits} fut={fut_key}")
            except Exception as exc:
                errors += 1
                backoff_streak += 1
                sleep_override = min(args.max_backoff_sec, 1.5 * (2 ** (backoff_streak - 1)))
                print(f"[CAPTURE_1S] err#{errors}: {str(exc)[:160]}")

            elapsed = time.monotonic() - t0
            wait_for = sleep_override if sleep_override is not None else max(0.05, args.interval - elapsed)
            stop_event.wait(wait_for)
    finally:
        flush()
        jsonl_file.close()
        if csv_file is not None:
            csv_file.close()
        compact_jsonl_to_parquet(jsonl_path, parquet_root, ckpt_path, compression=args.parquet_compression)
        session.close()
        print(f"[CAPTURE_1S] Done. polls={polls} errors={errors} 429s={rate_limits}")


if __name__ == "__main__":
    main()