from __future__ import annotations

import os
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests

from .config import DEFAULT_ENV_PATH, StrategyConfig, load_env_file
from .models import Candle, OptionContract, OptionSide, Timeframe, to_decimal

IST = ZoneInfo("Asia/Kolkata")
NIFTY_SPOT_INSTRUMENT_KEY = "NSE_INDEX|Nifty 50"
UPSTOX_V3_BASE = "https://api.upstox.com/v3"
UPSTOX_V2_BASE = "https://api.upstox.com/v2"

_TF_TO_V3_UNIT_INTERVAL: Dict[Timeframe, tuple[str, str]] = {
    Timeframe.M1: ("minutes", "1"),
    Timeframe.M5: ("minutes", "5"),
    Timeframe.M15: ("minutes", "15"),
    Timeframe.H1: ("hours", "1"),
    Timeframe.D1: ("days", "1"),
    Timeframe.W1: ("weeks", "1"),
}

_CHUNK_DAYS_BY_TF: Dict[Timeframe, int] = {
    Timeframe.M1: 5,
    Timeframe.M5: 15,
    Timeframe.M15: 20,
    Timeframe.H1: 25,
    Timeframe.D1: 365,
    Timeframe.W1: 730,
}


def get_market_data_token(env_path=DEFAULT_ENV_PATH) -> str:
    """Loads UPSTOX_LIVE_ACCESS_TOKEN for read-only market & option-chain data."""
    load_env_file(env_path)
    token = os.getenv("UPSTOX_LIVE_ACCESS_TOKEN", "").strip()
    if not token:
        raise ValueError(
            "UPSTOX_LIVE_ACCESS_TOKEN is required in .env to fetch NIFTY spot candles and option chain data."
        )
    return token


def _parse_candle_timestamp(raw_ts: Any) -> datetime:
    if isinstance(raw_ts, (int, float)):
        sec = float(raw_ts) / 1000.0 if float(raw_ts) > 1e11 else float(raw_ts)
        return datetime.fromtimestamp(sec, tz=timezone.utc).astimezone(IST)
    text = str(raw_ts).strip()
    dt = datetime.fromisoformat(text)
    return dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)


def _parse_date(raw_date: Any) -> Optional[date]:
    if raw_date is None:
        return None
    if isinstance(raw_date, date) and not isinstance(raw_date, datetime):
        return raw_date
    if isinstance(raw_date, datetime):
        return raw_date.date()
    text = str(raw_date).strip()
    if not text:
        return None
    if "T" in text:
        return datetime.fromisoformat(text).date()
    return date.fromisoformat(text[:10])


class UpstoxMarketDataClient:
    """Fetches historical NIFTY 50 spot candles and option chain snapshots."""

    def __init__(self, access_token: str, timeout_sec: float = 20.0) -> None:
        self.access_token = access_token
        self.timeout_sec = timeout_sec
        self._headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self.access_token}",
        }

    def _get(self, url: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        resp = requests.get(url, headers=self._headers, params=params, timeout=self.timeout_sec)
        if not resp.ok:
            raise requests.HTTPError(
                f"{resp.status_code} {resp.reason} for {url} | body={resp.text[:500]}",
                response=resp,
            )
        payload = resp.json()
        if isinstance(payload, dict) and payload.get("status") == "error":
            raise RuntimeError(f"Upstox API returned error: {payload}")
        return payload

    def _fetch_single_range(
        self,
        timeframe: Timeframe,
        from_date: date,
        to_date: date,
        instrument_key: str,
        symbol_label: str,
    ) -> List[Candle]:
        unit, interval = _TF_TO_V3_UNIT_INTERVAL[timeframe]
        encoded_key = quote(instrument_key, safe="")
        url = (
            f"{UPSTOX_V3_BASE}/historical-candle/{encoded_key}/"
            f"{unit}/{interval}/{to_date.isoformat()}/{from_date.isoformat()}"
        )
        payload = self._get(url)
        raw_candles = (payload.get("data") or {}).get("candles") or []

        candles: List[Candle] = []
        for row in raw_candles:
            if not isinstance(row, (list, tuple)) or len(row) < 5:
                continue
            ts = _parse_candle_timestamp(row[0])
            o = float(row[1])
            h = float(row[2])
            l = float(row[3])
            c = float(row[4])
            vol = float(row[5]) if len(row) > 5 and row[5] is not None else 0.0
            candles.append(
                Candle(
                    symbol=symbol_label,
                    timeframe=timeframe,
                    open=o,
                    high=h,
                    low=l,
                    close=c,
                    volume=vol,
                    timestamp=ts,
                )
            )
        return candles

    def fetch_historical_candles(
        self,
        timeframe: Timeframe,
        from_date: date,
        to_date: date,
        instrument_key: str = NIFTY_SPOT_INSTRUMENT_KEY,
        symbol_label: str = "NIFTY50_SPOT",
    ) -> List[Candle]:
        """Fetches candles via Upstox Historical Candle Data V3, chunking long ranges."""
        if to_date < from_date:
            raise ValueError(f"to_date ({to_date}) must be >= from_date ({from_date}).")

        chunk_days = _CHUNK_DAYS_BY_TF.get(timeframe, 15)
        merged: Dict[datetime, Candle] = {}

        cur_start = from_date
        while cur_start <= to_date:
            cur_end = min(to_date, cur_start + timedelta(days=chunk_days - 1))
            try:
                batch = self._fetch_single_range(timeframe, cur_start, cur_end, instrument_key, symbol_label)
                for c in batch:
                    merged[c.timestamp] = c
            except requests.HTTPError as exc:
                if timeframe == Timeframe.M1 and exc.response is not None and exc.response.status_code == 400:
                    raise RuntimeError(
                        f"Upstox V3 rejected 1m range {cur_start}..{cur_end}. "
                        f"1m historical lookback may be shorter on your plan; details: {exc}"
                    ) from exc
                raise
            cur_start = cur_end + timedelta(days=1)

        candles = list(merged.values())
        candles.sort(key=lambda item: item.timestamp)
        return candles

    def fetch_option_contracts(
        self,
        underlying_key: str = NIFTY_SPOT_INSTRUMENT_KEY,
        expiry_date: Optional[date] = None,
    ) -> List[Dict[str, Any]]:
        """Fetches option contract metadata from /v2/option/contract."""
        params: Dict[str, Any] = {"instrument_key": underlying_key}
        if expiry_date is not None:
            params["expiry_date"] = expiry_date.isoformat()
        payload = self._get(f"{UPSTOX_V2_BASE}/option/contract", params=params)
        data = payload.get("data")
        return data if isinstance(data, list) else []

    def fetch_option_chain(
        self,
        expiry_date: date,
        cfg: StrategyConfig,
        underlying_key: str = NIFTY_SPOT_INSTRUMENT_KEY,
    ) -> List[OptionContract]:
        """Fetches put/call option chain for an expiry and normalizes to OptionContract."""
        payload = self._get(
            f"{UPSTOX_V2_BASE}/option/chain",
            params={
                "instrument_key": underlying_key,
                "expiry_date": expiry_date.isoformat(),
            },
        )
        rows = payload.get("data") or []
        contracts: List[OptionContract] = []

        for strike_entry in rows:
            if not isinstance(strike_entry, dict):
                continue
            strike_raw = strike_entry.get("strike_price")
            if strike_raw is None:
                continue
            strike_int = int(round(float(strike_raw)))
            exp = _parse_date(strike_entry.get("expiry")) or expiry_date

            for side_key, opt_side in (("call_options", OptionSide.CE), ("put_options", OptionSide.PE)):
                leg = strike_entry.get(side_key)
                if not isinstance(leg, dict):
                    continue
                market_data = leg.get("market_data") if isinstance(leg.get("market_data"), dict) else {}
                ltp_val = market_data.get("ltp", leg.get("ltp"))
                if ltp_val is None:
                    continue
                inst_key = str(leg.get("instrument_key") or leg.get("instrument_token") or "")
                trading_sym = str(leg.get("trading_symbol") or f"NIFTY_{strike_int}_{opt_side.value}")
                lot = int(market_data.get("lot_size") or leg.get("lot_size") or cfg.lot_size)
                if not inst_key:
                    continue
                contracts.append(
                    OptionContract(
                        instrument_key=inst_key,
                        trading_symbol=trading_sym,
                        expiry=exp,
                        strike=strike_int,
                        option_side=opt_side,
                        ltp=to_decimal(ltp_val),
                        lot_size=lot,
                    )
                )

        return contracts