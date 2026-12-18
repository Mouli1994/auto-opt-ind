from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from http.client import IncompleteRead
import json
import math
import os
from pathlib import Path
import time as pytime
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

DEFAULT_ENV_PATH = ".env"
DEFAULT_SPOT_KEY = "NSE_INDEX|Nifty 50"
DEFAULT_CACHE_DIR = r".\upstox_12m_cache"
DEFAULT_USER_AGENT = "NiftyOptionBacktest/2026.1"

UPSTOX_BASE_V2 = "https://api.upstox.com/v2"
UPSTOX_BASE_V3 = "https://api.upstox.com/v3"

_LAST_UPSTOX_REQ_TS: float = 0.0


def load_env_file(env_path: str = DEFAULT_ENV_PATH) -> Dict[str, str]:
    """Load KEY=VALUE pairs from a .env file into os.environ if not already set."""
    loaded: Dict[str, str] = {}
    p = Path(env_path)
    if not p.exists() or not p.is_file():
        return loaded

    for raw_line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
            val = val[1:-1]
        if key and key not in os.environ:
            os.environ[key] = val
        if key:
            loaded[key] = val
    return loaded


def resolve_upstox_token(env_path: str = DEFAULT_ENV_PATH) -> str:
    """Resolve Upstox token with explicit priority for Plus / Live tokens."""
    load_env_file(env_path)
    for var_name in (
        "UPSTOX_PLUS_ACCESS_TOKEN",
        "UPSTOX_LIVE_ACCESS_TOKEN",
        "UPSTOX_ACCESS_TOKEN",
    ):
        token = os.environ.get(var_name, "").strip()
        if token:
            return token
    raise RuntimeError(
        "No Upstox token found. Set UPSTOX_PLUS_ACCESS_TOKEN or UPSTOX_LIVE_ACCESS_TOKEN in .env or environment."
    )


@dataclass
class CostModel2026:
    """
    2026 Indian exchange-traded equity option buying friction model.
    - STT on sell side: 0.15% (0.0015)
    - Brokerage: flat Rs 20 per order (Rs 40 round-trip) or configurable
    - Exchange transaction charges, SEBI turnover fee, stamp duty, and GST on eligible components
    - Slippage: modeled in bps or per-unit points
    """

    lot_size: int = 65
    brokerage_per_order_rs: float = 20.0
    stt_sell_rate: float = 0.0015
    exchange_txn_rate: float = 0.0003503
    sebi_rate_per_crore: float = 10.0
    stamp_duty_buy_rate: float = 0.00003
    gst_rate: float = 0.18
    default_slippage_bps: float = 15.0

    def slippage_points(self, price: float, bps: Optional[float] = None) -> float:
        eff_bps = self.default_slippage_bps if bps is None else bps
        return max(0.05, round(price * (eff_bps / 10_000.0), 2)) if price > 0 else 0.0

    def compute_leg_charges(
        self,
        price: float,
        lots: int,
        side: str,
    ) -> float:
        side_u = side.strip().upper()
        qty = max(1, lots) * self.lot_size
        turnover = max(0.0, price) * qty
        if turnover <= 0:
            return 0.0

        stt = (turnover * self.stt_sell_rate) if side_u == "SELL" else 0.0
        stamp = (turnover * self.stamp_duty_buy_rate) if side_u == "BUY" else 0.0
        txn = turnover * self.exchange_txn_rate
        sebi = (turnover / 10_000_000.0) * self.sebi_rate_per_crore
        gst = (self.brokerage_per_order_rs + txn + sebi) * self.gst_rate
        return round(self.brokerage_per_order_rs + stt + stamp + txn + sebi + gst, 4)

    def compute_round_trip_breakdown(
        self,
        raw_buy: float,
        fill_buy: float,
        entry_slip_unit: float,
        raw_sell: float,
        fill_sell: float,
        exit_slip_unit: float,
        lots: int = 1,
    ) -> Tuple[float, float, float, float, Dict[str, float]]:
        qty = max(1, lots) * self.lot_size
        slip_cost_rs = (max(0.0, entry_slip_unit) + max(0.0, exit_slip_unit)) * qty
        buy_charges = self.compute_leg_charges(fill_buy, lots=lots, side="BUY")
        sell_charges = self.compute_leg_charges(fill_sell, lots=lots, side="SELL")
        taxes_and_fees_rs = round(buy_charges + sell_charges, 4)
        total_friction_rs = round(slip_cost_rs + taxes_and_fees_rs, 4)
        gross_pnl_rs = round((fill_sell - fill_buy) * qty, 4)
        net_pnl_rs = round(gross_pnl_rs - total_friction_rs, 4)

        breakdown = {
            "qty": float(qty),
            "gross_pnl_rs": gross_pnl_rs,
            "slippage_cost_rs": round(slip_cost_rs, 4),
            "taxes_and_fees_rs": taxes_and_fees_rs,
            "total_friction_rs": total_friction_rs,
            "net_pnl_rs": net_pnl_rs,
        }
        return gross_pnl_rs, slip_cost_rs, taxes_and_fees_rs, total_friction_rs, breakdown


@dataclass
class DrawdownCircuitBreaker:
    """Tracks equity curve peak-to-trough drawdown and halts trading if threshold is breached."""

    initial_capital: float = 100_000.0
    max_drawdown_pct: float = 15.0
    peak_equity: float = field(init=False)
    current_equity: float = field(init=False)
    halted: bool = False
    halt_reason: str = ""

    def __post_init__(self) -> None:
        self.peak_equity = float(self.initial_capital)
        self.current_equity = float(self.initial_capital)

    def update(self, pnl_rs: float, bar_time: Optional[datetime] = None) -> bool:
        self.current_equity += float(pnl_rs)
        if self.current_equity > self.peak_equity:
            self.peak_equity = self.current_equity

        if self.peak_equity > 0:
            dd_pct = ((self.peak_equity - self.current_equity) / self.peak_equity) * 100.0
            if dd_pct >= self.max_drawdown_pct and not self.halted:
                self.halted = True
                ts_str = f" at {bar_time}" if bar_time else ""
                self.halt_reason = (
                    f"Max drawdown {dd_pct:.2f}% >= {self.max_drawdown_pct:.2f}%{ts_str} "
                    f"(equity={self.current_equity:.2f}, peak={self.peak_equity:.2f})"
                )
        return not self.halted


def _upstox_get_json(
    url: str,
    access_token: str,
    context: str,
    timeout: int = 60,
    max_retries: int = 8,
    min_request_interval: float = 0.55,
) -> Dict[str, Any]:
    """Perform a paced, retrying GET request against Upstox REST APIs and return a validated dict."""
    global _LAST_UPSTOX_REQ_TS
    if min_request_interval > 0:
        now = pytime.monotonic()
        elapsed = now - _LAST_UPSTOX_REQ_TS
        if elapsed < min_request_interval:
            pytime.sleep(min_request_interval - elapsed)
    _LAST_UPSTOX_REQ_TS = pytime.monotonic()

    req = Request(
        url,
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {access_token}",
            "User-Agent": DEFAULT_USER_AGENT,
        },
    )

    raw_body = ""
    last_err: Optional[BaseException] = None

    for attempt in range(max_retries + 1):
        try:
            with urlopen(req, timeout=timeout) as resp:
                raw_body = resp.read().decode("utf-8", errors="replace")
            break
        except HTTPError as exc:
            last_err = exc
            err_body = exc.read().decode("utf-8", errors="replace")
            if exc.code == 429 and attempt < max_retries:            
                wait_s = min(180.0, 30.0 * (2 ** min(attempt, 3)))            
                print(f"  [429 rate limit] Sleeping {wait_s:.0f}s (retry {attempt + 1}/{max_retries}) during {context}..."            )
                pytime.sleep(wait_s)
                _LAST_UPSTOX_REQ_TS = pytime.monotonic()
                continue
            if exc.code in (500, 502, 503, 504) and attempt < max_retries:
                pytime.sleep(1.5 * (2**attempt))
                _LAST_UPSTOX_REQ_TS = pytime.monotonic()
                continue
            try:
                parsed_err = json.loads(err_body)
                formatted_err = json.dumps(parsed_err, indent=2)
            except ValueError:
                formatted_err = err_body
            raise RuntimeError(
                f"Upstox HTTP {exc.code} ({exc.reason}) during {context}:\n{formatted_err}"
            ) from exc
        except (TimeoutError, URLError, IncompleteRead, ConnectionResetError, OSError) as exc:
            last_err = exc
            if attempt < max_retries:
                pytime.sleep(2.0 * (2**attempt))
                _LAST_UPSTOX_REQ_TS = pytime.monotonic()
                continue
            raise RuntimeError(
                f"Network/timeout error during {context} after {max_retries + 1} attempts: {exc}"
            ) from exc
    else:
        raise RuntimeError(f"Exhausted retries during {context}: {last_err}")

    if not raw_body.strip():
        raise RuntimeError(f"Empty response body from Upstox during {context}.")

    try:
        payload = json.loads(raw_body)
    except ValueError as exc:
        raise RuntimeError(
            f"Invalid JSON from Upstox during {context}: {raw_body[:500]}"
        ) from exc

    if not isinstance(payload, dict):
        raise RuntimeError(
            f"Unexpected non-dict JSON from Upstox during {context}: {type(payload).__name__}"
        )

    if payload.get("status") != "success":
        raise RuntimeError(
            f"Upstox API error during {context}:\n{json.dumps(payload, indent=2)}"
        )

    return payload


def _safe_filename_part(text: str) -> str:
    return "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "_" for ch in text)


def fetch_contracts(
    token: str,
    underlying_key: str = DEFAULT_SPOT_KEY,
    expiry_date: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Fetch active option contracts for an underlying (optionally filtered by expiry_date YYYY-MM-DD)."""
    params: Dict[str, str] = {"instrument_key": underlying_key}
    if expiry_date:
        params["expiry_date"] = expiry_date
    url = f"{UPSTOX_BASE_V2}/option/contract?{urlencode(params)}"
    payload = _upstox_get_json(
        url,
        access_token=token,
        context=f"active option contracts for {underlying_key} (expiry={expiry_date or 'ALL'})",
    )
    raw_data = payload.get("data")
    if not isinstance(raw_data, list):
        return []
    return [item for item in raw_data if isinstance(item, dict)]


def fetch_historical_expiries(
    token: str,
    underlying_key: str = DEFAULT_SPOT_KEY,
) -> List[str]:
    """Fetch historical expiry dates from Upstox expired-instruments endpoint (requires Plus)."""
    url = f"{UPSTOX_BASE_V2}/expired-instruments/expiries?{urlencode({'instrument_key': underlying_key})}"
    payload = _upstox_get_json(
        url,
        access_token=token,
        context=f"historical expiries for {underlying_key}",
    )
    raw_data = payload.get("data")
    if not isinstance(raw_data, list):
        return []

    expiries: List[str] = []
    for entry in raw_data:
        if isinstance(entry, str) and entry.strip():
            expiries.append(entry.strip()[:10])
        elif isinstance(entry, dict):
            val = entry.get("expiry") or entry.get("expiry_date") or entry.get("expiryDate")
            if val:
                expiries.append(str(val).strip()[:10])
    return sorted(set(expiries))


def fetch_contracts_for_expiry(
    token: str,
    expiry_iso: str,
    underlying_key: str = DEFAULT_SPOT_KEY,
    is_expired: bool = False,
) -> List[Dict[str, Any]]:
    """Fetch option contracts for a single expiry using V2 expired-instruments or active option contracts."""
    exp_clean = expiry_iso.strip()[:10]
    if is_expired:
        url = (
            f"{UPSTOX_BASE_V2}/expired-instruments/option/contract?"
            f"{urlencode({'instrument_key': underlying_key, 'expiry_date': exp_clean})}"
        )
        payload = _upstox_get_json(
            url,
            access_token=token,
            context=f"expired option contracts {underlying_key} expiry={exp_clean}",
        )
        raw_data = payload.get("data")
        if not isinstance(raw_data, list):
            return []
        return [item for item in raw_data if isinstance(item, dict)]

    return fetch_contracts(token=token, underlying_key=underlying_key, expiry_date=exp_clean)


def _parse_upstox_timestamp(raw_ts: Any) -> Optional[datetime]:
    if raw_ts is None:
        return None
    if isinstance(raw_ts, (int, float)):
        ts_val = float(raw_ts)
        if ts_val > 1e11:
            ts_val /= 1000.0
        return datetime.fromtimestamp(ts_val).replace(tzinfo=None)
    s = str(raw_ts).strip()
    if not s:
        return None
    # Strip timezone offset like +05:30 or Z so naive local timestamps align cleanly
    if len(s) >= 6 and (s[-6] in ("+", "-") and s[-3] == ":"):
        s = s[:-6]
    elif s.endswith("Z"):
        s = s[:-1]
    try:
        return datetime.fromisoformat(s).replace(tzinfo=None)
    except ValueError:
        return None


def _parse_candles_list(raw_candles: Any) -> Dict[datetime, Dict[str, float]]:
    """
    Parse Upstox candle rows:
    Typically [timestamp, open, high, low, close, volume, oi]
    """
    out: Dict[datetime, Dict[str, float]] = {}
    if not isinstance(raw_candles, list):
        return out

    for row in raw_candles:
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            continue
        dt = _parse_upstox_timestamp(row[0])
        if dt is None:
            continue
        try:
            o = float(row[1])
            h = float(row[2])
            l = float(row[3])
            c = float(row[4])
            v = float(row[5]) if len(row) > 5 and row[5] is not None else 0.0
            oi = float(row[6]) if len(row) > 6 and row[6] is not None else 0.0
        except (TypeError, ValueError):
            continue
        out[dt] = {
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "volume": v,
            "oi": oi,
        }
    return out


def _resample_1m_to_5m(candles_1m: Dict[datetime, Dict[str, float]]) -> Dict[datetime, Dict[str, float]]:
    """Resample 1-minute candles into 5-minute OHLCV buckets aligned to :00, :05, :10, ..."""
    buckets: Dict[datetime, List[Tuple[datetime, Dict[str, float]]]] = defaultdict(list)
    for dt in sorted(candles_1m.keys()):
        bucket_min = (dt.minute // 5) * 5
        bucket_ts = dt.replace(minute=bucket_min, second=0, microsecond=0)
        buckets[bucket_ts].append((dt, candles_1m[dt]))

    out: Dict[datetime, Dict[str, float]] = {}
    for bucket_ts in sorted(buckets.keys()):
        items = buckets[bucket_ts]
        first_c = items[0][1]
        last_c = items[-1][1]
        out[bucket_ts] = {
            "open": float(first_c["open"]),
            "high": max(float(x[1]["high"]) for x in items),
            "low": min(float(x[1]["low"]) for x in items),
            "close": float(last_c["close"]),
            "volume": sum(float(x[1].get("volume", 0.0)) for x in items),
            "oi": float(last_c.get("oi", 0.0)),
        }
    return out


def _iter_date_chunks(from_date: date, to_date: date, max_days: int = 15) -> Iterable[Tuple[date, date]]:
    cur = from_date
    span = timedelta(days=max(1, max_days) - 1)
    while cur <= to_date:
        chunk_end = min(to_date, cur + span)
        yield cur, chunk_end
        cur = chunk_end + timedelta(days=1)

def _fetch_v3_range(
    instrument_key: str,
    unit: str,
    interval: int,
    from_date: date,
    to_date: date,
    access_token: str,
) -> Dict[datetime, Dict[str, float]]:
    merged: Dict[datetime, Dict[str, float]] = {}
    encoded_key = quote(instrument_key, safe="")
    for start_d, end_d in _iter_date_chunks(from_date, to_date, max_days=15):
        url = (
            f"{UPSTOX_BASE_V3}/historical-candle/{encoded_key}/"
            f"{unit}/{interval}/{end_d.isoformat()}/{start_d.isoformat()}"
        )
        payload = _upstox_get_json(
            url,
            access_token=access_token,
            context=f"v3 historical candles {instrument_key} ({start_d}..{end_d}) [{unit} {interval}]",
        )
        data = payload.get("data") or {}
        candles_raw = data.get("candles") if isinstance(data, dict) else []
        merged.update(_parse_candles_list(candles_raw))
    return merged


def _fetch_expired_v2_range(
    instrument_key: str,
    interval_str: str,
    from_date: date,
    to_date: date,
    access_token: str,
) -> Dict[datetime, Dict[str, float]]:
    merged: Dict[datetime, Dict[str, float]] = {}
    encoded_key = quote(instrument_key, safe="")
    for start_d, end_d in _iter_date_chunks(from_date, to_date, max_days=15):
        url = (
            f"{UPSTOX_BASE_V2}/expired-instruments/historical-candle/"
            f"{encoded_key}/{interval_str}/{end_d.isoformat()}/{start_d.isoformat()}"
        )
        payload = _upstox_get_json(
            url,
            access_token=access_token,
            context=f"expired v2 historical candles {instrument_key} ({start_d}..{end_d}) [{interval_str}]",
        )
        data = payload.get("data") or {}
        candles_raw = data.get("candles") if isinstance(data, dict) else []
        merged.update(_parse_candles_list(candles_raw))
    return merged


def _is_expired_instrument_key(instrument_key: str, ref_date: Optional[date] = None) -> bool:
    """
    Expired Upstox FO keys typically include trailing expiry date like NSE_FO|48222|16-12-2025.
    """
    parts = instrument_key.split("|")
    if len(parts) < 3:
        return False
    exp_str = parts[-1].strip()
    today_ref = ref_date or date.today()
    for fmt in ("%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            exp_d = datetime.strptime(exp_str, fmt).date()
            return exp_d < today_ref
        except ValueError:
            continue
    return False


def _load_candle_cache(cache_path: Path) -> Optional[Dict[datetime, Dict[str, float]]]:
    if not cache_path.exists() or not cache_path.is_file():
        return None
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    out: Dict[datetime, Dict[str, float]] = {}
    for k, v in raw.items():
        if not isinstance(v, dict):
            continue
        try:
            dt = datetime.fromisoformat(str(k))
            out[dt] = {
                "open": float(v["open"]),
                "high": float(v["high"]),
                "low": float(v["low"]),
                "close": float(v["close"]),
                "volume": float(v.get("volume", 0.0)),
                "oi": float(v.get("oi", 0.0)),
            }
        except (ValueError, KeyError, TypeError):
            continue
    return out


def _save_candle_cache(cache_path: Path, candles: Dict[datetime, Dict[str, float]]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    serializable = {
        dt.isoformat(): vals for dt, vals in sorted(candles.items(), key=lambda x: x[0])
    }
    cache_path.write_text(json.dumps(serializable), encoding="utf-8")


def fetch_upstox_v3_candles(
    instrument_key: str,
    from_date: date,
    to_date: date,
    access_token: str,
    unit: str = "minutes",
    interval: int = 5,
    cache_dir: Optional[str] = DEFAULT_CACHE_DIR,
) -> Dict[datetime, Dict[str, float]]:
    """
    Fetch candles using V3 for active instruments or V2 expired-instruments for expired FO keys,
    with 1-minute to 5-minute resampling fallback and disk JSON caching.
    """
    expired_mode = _is_expired_instrument_key(instrument_key)
    route_tag = "exp_v2" if expired_mode else "v3"
    safe_key = _safe_filename_part(instrument_key)
    cache_file: Optional[Path] = None
    if cache_dir:
        cache_file = Path(cache_dir) / (
            f"{safe_key}_{route_tag}_{unit}_{interval}_{from_date.isoformat()}_{to_date.isoformat()}.json"
        )
        cached = _load_candle_cache(cache_file)
        if cached is not None:
            return cached

    if expired_mode:
        interval_str = f"{interval}minute" if unit.startswith("min") else f"{interval}day"
        candles = _fetch_expired_v2_range(
            instrument_key=instrument_key,
            interval_str=interval_str,
            from_date=from_date,
            to_date=to_date,
            access_token=access_token,
        )
        if not candles and unit.startswith("min") and interval == 5:
            candles_1m = _fetch_expired_v2_range(
                instrument_key=instrument_key,
                interval_str="1minute",
                from_date=from_date,
                to_date=to_date,
                access_token=access_token,
            )
            candles = _resample_1m_to_5m(candles_1m)
    else:
        candles = _fetch_v3_range(
            instrument_key=instrument_key,
            unit=unit,
            interval=interval,
            from_date=from_date,
            to_date=to_date,
            access_token=access_token,
        )

    if cache_file is not None:
        _save_candle_cache(cache_file, candles)
    return candles


def load_multi_strike_option_candles(
    contracts: List[Tuple[str, int, str, str]],
    from_date: date,
    to_date: date,
    access_token: str,
    interval: int = 5,
    cache_dir: Optional[str] = DEFAULT_CACHE_DIR,
    lookback_days_before_expiry: int = 45,
) -> Tuple[Dict[Tuple[str, int, str], str], Dict[Tuple[str, int, str], Dict[datetime, Dict[str, float]]]]:
    """
    Given [(expiry_iso, strike, leg, instrument_key), ...], build lookup map and load 5m candles
    scoped to each expiry's active trading window so we don't fire thousands of wasted requests.
    """
    contract_lookup: Dict[Tuple[str, int, str], str] = {}
    candles_map: Dict[Tuple[str, int, str], Dict[datetime, Dict[str, float]]] = {}

    total = len(contracts)
    for idx, (exp_iso, strike, leg, inst_key) in enumerate(contracts, start=1):
        leg_u = leg.strip().upper()
        key_tuple = (exp_iso, int(strike), leg_u)
        contract_lookup[key_tuple] = inst_key

        try:
            exp_d = date.fromisoformat(exp_iso[:10])
            c_from = max(from_date, exp_d - timedelta(days=lookback_days_before_expiry))
            c_to = min(to_date, exp_d + timedelta(days=1))
        except ValueError:
            c_from, c_to = from_date, to_date

        if c_from > c_to:
            candles_map[key_tuple] = {}
            continue

        if idx == 1 or idx % 100 == 0 or idx == total:
            print(f"  Loading option candles: {idx}/{total} ({exp_iso} {strike}{leg_u})...")

        candles_map[key_tuple] = fetch_upstox_v3_candles(
            instrument_key=inst_key,
            from_date=c_from,
            to_date=c_to,
            access_token=access_token,
            unit="minutes",
            interval=interval,
            cache_dir=cache_dir,
        )

    return contract_lookup, candles_map