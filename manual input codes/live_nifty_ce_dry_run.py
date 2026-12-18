from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
import json
import os
from pathlib import Path
import time as pytime
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
UPSTOX_V2 = "https://api.upstox.com/v2"
SPOT_KEY_DEFAULT = "NSE_INDEX|Nifty 50"
MARKET_OPEN = time(9, 15)
AUTO_STOP_TIME = time(15, 15)
LAST_ENTRY_TIME = time(14, 45)
BAR_SECONDS = 300  # 5 minutes

_LAST_REQ_TS: float = 0.0


def load_env_file(env_path: Path) -> None:
    if not env_path.exists() or not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
            v = v[1:-1]
        if k and k not in os.environ:
            os.environ[k] = v


def resolve_token(explicit_env: Optional[str] = None) -> str:
    candidates: List[Path] = []
    if explicit_env:
        candidates.append(Path(explicit_env))
    candidates.extend([
        Path(".env"),
        Path(__file__).resolve().parent / ".env",
        Path(__file__).resolve().parent.parent / ".env",
    ])
    for p in candidates:
        load_env_file(p)

    for var_name in (
        "UPSTOX_PLUS_ACCESS_TOKEN",
        "UPSTOX_LIVE_ACCESS_TOKEN",
        "UPSTOX_ACCESS_TOKEN",
    ):
        tok = os.environ.get(var_name, "").strip()
        if tok:
            print(f"[Auth] Using token from {var_name}")
            return tok

    raise RuntimeError(
        "No Upstox token found. Set UPSTOX_LIVE_ACCESS_TOKEN or UPSTOX_PLUS_ACCESS_TOKEN in .env or environment."
    )


def upstox_get_json(
    url: str,
    token: str,
    context: str,
    timeout: int = 20,
    max_retries: int = 4,
    min_interval: float = 0.35,
) -> Dict[str, Any]:
    global _LAST_REQ_TS
    if min_interval > 0:
        elapsed = pytime.monotonic() - _LAST_REQ_TS
        if elapsed < min_interval:
            pytime.sleep(min_interval - elapsed)
    _LAST_REQ_TS = pytime.monotonic()

    req = Request(
        url,
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "NiftyDryRun/2026.1",
        },
    )

    raw_body = ""
    last_exc: Optional[BaseException] = None
    for attempt in range(max_retries + 1):
        try:
            with urlopen(req, timeout=timeout) as resp:
                raw_body = resp.read().decode("utf-8", errors="replace")
            break
        except HTTPError as exc:
            last_exc = exc
            body = exc.read().decode("utf-8", errors="replace")
            if exc.code == 429 and attempt < max_retries:
                wait_s = min(60.0, 10.0 * (2**attempt))
                print(f"  [429] Rate limited during {context}; sleeping {wait_s:.0f}s...")
                pytime.sleep(wait_s)
                _LAST_REQ_TS = pytime.monotonic()
                continue
            if exc.code in (500, 502, 503, 504) and attempt < max_retries:
                pytime.sleep(1.5 * (2**attempt))
                _LAST_REQ_TS = pytime.monotonic()
                continue
            raise RuntimeError(f"HTTP {exc.code} during {context}: {body[:400]}") from exc
        except (TimeoutError, URLError, OSError) as exc:
            last_exc = exc
            if attempt < max_retries:
                pytime.sleep(1.5 * (2**attempt))
                _LAST_REQ_TS = pytime.monotonic()
                continue
            raise RuntimeError(f"Network error during {context}: {exc}") from exc
    else:
        raise RuntimeError(f"Retries exhausted during {context}: {last_exc}")

    if not raw_body.strip():
        raise RuntimeError(f"Empty JSON response during {context}")
    payload = json.loads(raw_body)
    if not isinstance(payload, dict) or payload.get("status") != "success":
        raise RuntimeError(f"Unexpected Upstox payload during {context}: {payload}")
    return payload


def _to_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
        return num if num == num else None
    except (TypeError, ValueError):
        return None


def _match_quote_entry(data: Dict[str, Any], instrument_key: str) -> Dict[str, Any]:
    if instrument_key in data and isinstance(data[instrument_key], dict):
        return data[instrument_key]
    for v in data.values():
        if isinstance(v, dict) and v.get("instrument_token") == instrument_key:
            return v
    return {}


def parse_quote_snapshot(entry: Dict[str, Any]) -> Dict[str, Optional[float]]:
    ltp = _to_float(entry.get("last_price"))
    ohlc = entry.get("ohlc") if isinstance(entry.get("ohlc"), dict) else {}
    bar_open = _to_float(ohlc.get("open"))
    bar_high = _to_float(ohlc.get("high"))
    bar_low = _to_float(ohlc.get("low"))
    bar_close = _to_float(ohlc.get("close"))

    depth = entry.get("depth") if isinstance(entry.get("depth"), dict) else {}
    buys = depth.get("buy") if isinstance(depth.get("buy"), list) else []
    sells = depth.get("sell") if isinstance(depth.get("sell"), list) else []

    best_bid: Optional[float] = None
    best_bid_qty: Optional[float] = None
    if buys and isinstance(buys[0], dict):
        best_bid = _to_float(buys[0].get("price"))
        best_bid_qty = _to_float(buys[0].get("quantity"))

    best_ask: Optional[float] = None
    best_ask_qty: Optional[float] = None
    if sells and isinstance(sells[0], dict):
        best_ask = _to_float(sells[0].get("price"))
        best_ask_qty = _to_float(sells[0].get("quantity"))

    spread_pts: Optional[float] = None
    spread_bps: Optional[float] = None
    mid_price: Optional[float] = None
    if best_bid is not None and best_ask is not None and best_ask >= best_bid:
        spread_pts = round(best_ask - best_bid, 4)
        mid_price = round((best_ask + best_bid) / 2.0, 4)
        if mid_price > 0:
            spread_bps = round((spread_pts / mid_price) * 10_000.0, 2)

    return {
        "ltp": ltp,
        "bar_open": bar_open,
        "bar_high": bar_high,
        "bar_low": bar_low,
        "bar_close": bar_close,
        "best_bid": best_bid,
        "best_bid_qty": best_bid_qty,
        "best_ask": best_ask,
        "best_ask_qty": best_ask_qty,
        "mid_price": mid_price,
        "spread_pts": spread_pts,
        "spread_bps": spread_bps,
        "volume": _to_float(entry.get("volume")),
        "oi": _to_float(entry.get("oi")),
    }


def fetch_quotes(token: str, instrument_keys: List[str]) -> Dict[str, Dict[str, Optional[float]]]:
    joined = ",".join(instrument_keys)
    url = f"{UPSTOX_V2}/market-quote/quotes?{urlencode({'instrument_key': joined})}"
    payload = upstox_get_json(url, token=token, context=f"quotes for {joined}")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    return {k: parse_quote_snapshot(_match_quote_entry(data, k)) for k in instrument_keys}


def select_atm_ce_contract(
    token: str,
    spot_price: float,
    spot_key: str = SPOT_KEY_DEFAULT,
    today_iso: Optional[str] = None,
) -> Tuple[str, int, str, str]:
    """Return (instrument_key, strike, expiry_iso, trading_symbol) for nearest active CE contract."""
    url = f"{UPSTOX_V2}/option/contract?{urlencode({'instrument_key': spot_key})}"
    payload = upstox_get_json(url, token=token, context="active Nifty option contracts")
    rows = payload.get("data") if isinstance(payload.get("data"), list) else []

    ref_date = today_iso or datetime.now(IST).date().isoformat()
    ce_rows: List[Tuple[str, int, str, str]] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        itype = str(r.get("instrument_type") or r.get("option_type") or "").upper()
        if itype != "CE":
            continue
        inst_key = str(r.get("instrument_key") or "").strip()
        exp_raw = str(r.get("expiry") or r.get("expiry_date") or "")[:10]
        strike_val = _to_float(r.get("strike_price"))
        symbol = str(r.get("trading_symbol") or inst_key)
        if not inst_key or not exp_raw or strike_val is None:
            continue
        if exp_raw >= ref_date:
            ce_rows.append((exp_raw, int(round(strike_val)), inst_key, symbol))

    if not ce_rows:
        raise RuntimeError(f"No active CE contracts found on/after {ref_date} for {spot_key}")

    nearest_expiry = min(item[0] for item in ce_rows)
    exp_ce = [item for item in ce_rows if item[0] == nearest_expiry]
    atm_strike = round(spot_price / 50.0) * 50
    best = min(exp_ce, key=lambda item: abs(item[1] - atm_strike))
    return best[2], best[1], best[0], best[3]


def estimate_round_trip_fees(entry_price: float, exit_price: float, qty: int, brokerage_per_order: float = 20.0) -> float:
    buy_val = max(0.0, entry_price) * qty
    sell_val = max(0.0, exit_price) * qty
    turnover = buy_val + sell_val
    stt = sell_val * 0.0015
    stamp = buy_val * 0.00003
    txn = turnover * 0.0003503
    sebi = (turnover / 10_000_000.0) * 10.0
    gst = ((2.0 * brokerage_per_order) + txn + sebi) * 0.18
    return round((2.0 * brokerage_per_order) + stt + stamp + txn + sebi + gst, 2)


@dataclass
class OpenSimTrade:
    trade_id: int
    entry_bar_ist: str
    instrument_key: str
    symbol: str
    strike: int
    expiry: str
    qty: int
    entry_price: float
    entry_bid: Optional[float]
    entry_ask: Optional[float]
    entry_spread_pts: Optional[float]
    stop_price: float
    target_price: float
    bars_held: int = 0


@dataclass
class DryRunEngine:
    lots: int = 1
    lot_size: int = 65
    sl_pct: float = 12.0
    tp_pct: float = 20.0
    max_bars_hold: int = 18
    close_history: List[float] = field(default_factory=list)
    high_history: List[float] = field(default_factory=list)
    open_trade: Optional[OpenSimTrade] = None
    next_trade_id: int = 1
    cum_net_pnl_rs: float = 0.0

    @property
    def qty(self) -> int:
        return max(1, self.lots) * self.lot_size

    def _entry_fill_price(self, opt_q: Dict[str, Optional[float]]) -> Optional[float]:
        # Conservative option buyer fill: prefer live best_ask, fallback to LTP
        ask = opt_q.get("best_ask")
        ltp = opt_q.get("ltp")
        if ask is not None and ask > 0:
            return round(ask, 2)
        if ltp is not None and ltp > 0:
            return round(ltp, 2)
        return None

    def _exit_fill_price(self, opt_q: Dict[str, Optional[float]]) -> Optional[float]:
        # Conservative option seller/exit fill: prefer live best_bid, fallback to LTP
        bid = opt_q.get("best_bid")
        ltp = opt_q.get("ltp")
        if bid is not None and bid > 0:
            return round(bid, 2)
        if ltp is not None and ltp > 0:
            return round(ltp, 2)
        return None

    def _close_position(
        self,
        bar_ist_str: str,
        opt_q: Dict[str, Optional[float]],
        reason: str,
        forced_price: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        if self.open_trade is None:
            return None
        tr = self.open_trade
        exit_px = forced_price if forced_price is not None else self._exit_fill_price(opt_q)
        if exit_px is None:
            exit_px = tr.entry_price

        gross_pnl = round((exit_px - tr.entry_price) * tr.qty, 2)
        est_fees = estimate_round_trip_fees(tr.entry_price, exit_px, tr.qty)
        net_pnl = round(gross_pnl - est_fees, 2)
        self.cum_net_pnl_rs = round(self.cum_net_pnl_rs + net_pnl, 2)

        row = {
            "event": "EXIT",
            "trade_id": tr.trade_id,
            "entry_bar_ist": tr.entry_bar_ist,
            "exit_bar_ist": bar_ist_str,
            "symbol": tr.symbol,
            "instrument_key": tr.instrument_key,
            "strike": tr.strike,
            "expiry": tr.expiry,
            "qty": tr.qty,
            "entry_price": tr.entry_price,
            "exit_price": exit_px,
            "entry_bid": tr.entry_bid,
            "entry_ask": tr.entry_ask,
            "entry_spread_pts": tr.entry_spread_pts,
            "exit_bid": opt_q.get("best_bid"),
            "exit_ask": opt_q.get("best_ask"),
            "exit_spread_pts": opt_q.get("spread_pts"),
            "exit_reason": reason,
            "bars_held": tr.bars_held,
            "gross_pnl_rs": gross_pnl,
            "est_fees_rs": est_fees,
            "net_pnl_rs": net_pnl,
            "cum_net_pnl_rs": self.cum_net_pnl_rs,
        }
        self.open_trade = None
        return row

    def step_bar(
        self,
        bar_dt_ist: datetime,
        spot_q: Dict[str, Optional[float]],
        opt_q: Dict[str, Optional[float]],
        ce_meta: Tuple[str, int, str, str],
        force_flat: bool = False,
    ) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        bar_str = bar_dt_ist.strftime("%Y-%m-%d %H:%M:%S")
        ce_key, strike, expiry, symbol = ce_meta

        spot_px = spot_q.get("ltp") if spot_q.get("ltp") is not None else spot_q.get("bar_close")
        opt_px = opt_q.get("ltp") if opt_q.get("ltp") is not None else opt_q.get("bar_close")
        opt_high = opt_q.get("bar_high") if opt_q.get("bar_high") is not None else opt_px
        opt_low = opt_q.get("bar_low") if opt_q.get("bar_low") is not None else opt_px

        closed_trade_row: Optional[Dict[str, Any]] = None
        action_taken = "HOLD"

        if opt_px is not None and opt_px > 0:
            self.close_history.append(opt_px)
            self.high_history.append(opt_high if opt_high is not None else opt_px)

        # 1. Manage existing simulated position first
        if self.open_trade is not None:
            self.open_trade.bars_held += 1
            tr = self.open_trade
            if force_flat:
                closed_trade_row = self._close_position(bar_str, opt_q, "FORCE_FLAT_1515")
                action_taken = "EXIT_FORCE_FLAT_1515"
            elif opt_low is not None and opt_low <= tr.stop_price:
                closed_trade_row = self._close_position(bar_str, opt_q, "SL", forced_price=tr.stop_price)
                action_taken = "EXIT_SL"
            elif opt_high is not None and opt_high >= tr.target_price:
                closed_trade_row = self._close_position(bar_str, opt_q, "TP", forced_price=tr.target_price)
                action_taken = "EXIT_TP"
            elif tr.bars_held >= self.max_bars_hold:
                closed_trade_row = self._close_position(bar_str, opt_q, "MAX_HOLD_BARS")
                action_taken = "EXIT_MAX_HOLD"

        # 2. Check simple 5m CE momentum breakout entry if flat & before cutoff
        can_enter = (
            (not force_flat)
            and self.open_trade is None
            and bar_dt_ist.time() <= LAST_ENTRY_TIME
            and len(self.close_history) >= 5
            and len(self.high_history) >= 3
        )
        if can_enter:
            ema5 = sum(self.close_history[-5:]) / 5.0
            prior_2bar_high = max(self.high_history[-3:-1])
            cur_close = self.close_history[-1]
            fill_px = self._entry_fill_price(opt_q)
            # Filter out wide/broken spreads (> 5 pts or > 150 bps when spread is available)
            sp_pts = opt_q.get("spread_pts")
            sp_bps = opt_q.get("spread_bps")
            spread_ok = (sp_pts is None or sp_pts <= 5.0) and (sp_bps is None or sp_bps <= 150.0)

            if fill_px is not None and spread_ok and cur_close > ema5 and cur_close > prior_2bar_high:
                stop_px = round(fill_px * (1.0 - self.sl_pct / 100.0), 2)
                target_px = round(fill_px * (1.0 + self.tp_pct / 100.0), 2)
                self.open_trade = OpenSimTrade(
                    trade_id=self.next_trade_id,
                    entry_bar_ist=bar_str,
                    instrument_key=ce_key,
                    symbol=symbol,
                    strike=strike,
                    expiry=expiry,
                    qty=self.qty,
                    entry_price=fill_px,
                    entry_bid=opt_q.get("best_bid"),
                    entry_ask=opt_q.get("best_ask"),
                    entry_spread_pts=opt_q.get("spread_pts"),
                    stop_price=stop_px,
                    target_price=target_px,
                )
                self.next_trade_id += 1
                action_taken = "SIM_BUY_CE"

        unrealized_rs = 0.0
        if self.open_trade is not None and opt_px is not None:
            unrealized_rs = round((opt_px - self.open_trade.entry_price) * self.open_trade.qty, 2)

        bar_row: Dict[str, Any] = {
            "bar_ist": bar_str,
            "spot_key": SPOT_KEY_DEFAULT,
            "spot_ltp": spot_px,
            "ce_symbol": symbol,
            "ce_key": ce_key,
            "ce_strike": strike,
            "ce_expiry": expiry,
            "ce_ltp": opt_px,
            "ce_open": opt_q.get("bar_open"),
            "ce_high": opt_q.get("bar_high"),
            "ce_low": opt_q.get("bar_low"),
            "ce_close": opt_q.get("bar_close"),
            "best_bid": opt_q.get("best_bid"),
            "best_ask": opt_q.get("best_ask"),
            "best_bid_qty": opt_q.get("best_bid_qty"),
            "best_ask_qty": opt_q.get("best_ask_qty"),
            "mid_price": opt_q.get("mid_price"),
            "spread_pts": opt_q.get("spread_pts"),
            "spread_bps": opt_q.get("spread_bps"),
            "ce_volume": opt_q.get("volume"),
            "ce_oi": opt_q.get("oi"),
            "action": action_taken,
            "has_open_pos": 1 if self.open_trade is not None else 0,
            "unrealized_pnl_rs": unrealized_rs,
            "cum_net_pnl_rs": self.cum_net_pnl_rs,
        }
        return bar_row, closed_trade_row


def append_csv_row(path: Path, fieldnames: List[str], row: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    file_exists = path.exists() and path.stat().st_size > 0
    with path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        if not file_exists:
            writer.writeheader()
        writer.writerow(row)


def current_5m_bar_ist(now_ist: datetime) -> datetime:
    floored_min = (now_ist.minute // 5) * 5
    return now_ist.replace(minute=floored_min, second=0, microsecond=0)


def next_5m_bar_ist(now_ist: datetime) -> datetime:
    cur_bar = current_5m_bar_ist(now_ist)
    return cur_bar + timedelta(minutes=5)


def run_dry_run(
    bars_csv: Path,
    trades_csv: Path,
    run_once: bool = False,
    force_stop_now: bool = False,
) -> None:
    token = resolve_token(os.environ.get("ENV_FILE"))
    lots = int(os.environ.get("DRY_RUN_LOTS", "1"))
    engine = DryRunEngine(lots=lots)

    bar_fields = [
        "bar_ist", "spot_key", "spot_ltp", "ce_symbol", "ce_key", "ce_strike", "ce_expiry",
        "ce_ltp", "ce_open", "ce_high", "ce_low", "ce_close",
        "best_bid", "best_ask", "best_bid_qty", "best_ask_qty", "mid_price",
        "spread_pts", "spread_bps", "ce_volume", "ce_oi",
        "action", "has_open_pos", "unrealized_pnl_rs", "cum_net_pnl_rs",
    ]
    trade_fields = [
        "event", "trade_id", "entry_bar_ist", "exit_bar_ist", "symbol", "instrument_key",
        "strike", "expiry", "qty", "entry_price", "exit_price",
        "entry_bid", "entry_ask", "entry_spread_pts",
        "exit_bid", "exit_ask", "exit_spread_pts",
        "exit_reason", "bars_held", "gross_pnl_rs", "est_fees_rs", "net_pnl_rs", "cum_net_pnl_rs",
    ]

    ce_meta: Optional[Tuple[str, int, str, str]] = None
    last_processed_bar: Optional[datetime] = None

    print(
        f"[DryRun] Starting live 5m poller | Auto-stop at {AUTO_STOP_TIME.strftime('%H:%M')} IST | "
        f"Bars CSV: {bars_csv} | Trades CSV: {trades_csv}"
    )

    while True:
        now_ist = datetime.now(IST)
        if now_ist.time() >= AUTO_STOP_TIME and not run_once:
            print(f"[DryRun] Reached {AUTO_STOP_TIME.strftime('%H:%M')} IST cutoff. Stopping cleanly.")
            break

        if not run_once:
            target_bar = current_5m_bar_ist(now_ist)
            if target_bar.time() < MARKET_OPEN:
                sleep_to = datetime.combine(now_ist.date(), MARKET_OPEN, tzinfo=IST)
                wait_sec = max(1.0, (sleep_to - now_ist).total_seconds())
                print(f"[DryRun] Pre-market ({now_ist.strftime('%H:%M:%S')} IST). Sleeping {wait_sec:.0f}s until 09:15...")
                pytime.sleep(min(wait_sec, 30.0))
                continue

            if last_processed_bar is not None and target_bar <= last_processed_bar:
                nxt_bar = next_5m_bar_ist(now_ist)
                cutoff_dt = datetime.combine(now_ist.date(), AUTO_STOP_TIME, tzinfo=IST)
                wake_dt = min(nxt_bar, cutoff_dt)
                if wake_dt <= now_ist:
                    print(f"[DryRun] Reached {AUTO_STOP_TIME.strftime('%H:%M')} IST cutoff. Exiting loop.")
                    break
                sleep_s = max(0.5, (wake_dt - now_ist).total_seconds())
                pytime.sleep(min(sleep_s, 15.0))
                continue

            bar_dt = target_bar
        else:
            bar_dt = current_5m_bar_ist(now_ist)

        try:
            spot_snap = fetch_quotes(token, [SPOT_KEY_DEFAULT])[SPOT_KEY_DEFAULT]
            spot_ltp = spot_snap.get("ltp") if spot_snap.get("ltp") is not None else spot_snap.get("bar_close")
            if spot_ltp is None or spot_ltp <= 0:
                print(f"[DryRun] {bar_dt.strftime('%H:%M:%S')} Spot LTP unavailable; retrying next poll.")
                if run_once:
                    break
                pytime.sleep(5.0)
                continue

            pinned_ce = os.environ.get("ATM_CE_KEY", "").strip()
            if pinned_ce:
                ce_meta = (pinned_ce, int(round(spot_ltp / 50.0) * 50), now_ist.date().isoformat(), pinned_ce)
            elif ce_meta is None or abs((spot_ltp - ce_meta[1])) >= 75.0:
                ce_meta = select_atm_ce_contract(token, spot_price=spot_ltp, spot_key=SPOT_KEY_DEFAULT)

            opt_snap = fetch_quotes(token, [ce_meta[0]])[ce_meta[0]]
            is_cutoff = force_stop_now or (bar_dt.time() >= AUTO_STOP_TIME)

            bar_row, closed_trade = engine.step_bar(
                bar_dt_ist=bar_dt,
                spot_q=spot_snap,
                opt_q=opt_snap,
                ce_meta=ce_meta,
                force_flat=is_cutoff,
            )
            append_csv_row(bars_csv, bar_fields, bar_row)
            if closed_trade is not None:
                append_csv_row(trades_csv, trade_fields, closed_trade)
                print(
                    f"  -> [TRADE EXIT #{closed_trade['trade_id']}] {closed_trade['exit_reason']} "
                    f"@ {closed_trade['exit_price']} | Net: Rs {closed_trade['net_pnl_rs']:+.2f} "
                    f"(Cum: Rs {closed_trade['cum_net_pnl_rs']:+.2f})"
                )

            print(
                f"[{bar_row['bar_ist']} IST] Spot={spot_ltp:.2f} | {ce_meta[3]} ({ce_meta[1]}CE) "
                f"LTP={opt_snap.get('ltp')} Bid={opt_snap.get('best_bid')} Ask={opt_snap.get('best_ask')} "
                f"Sprd={opt_snap.get('spread_pts')} ({opt_snap.get('spread_bps')} bps) | Act={bar_row['action']}"
            )
            last_processed_bar = bar_dt

        except Exception as exc:
            print(f"[DryRun] Error on bar {bar_dt.strftime('%H:%M:%S')}: {exc}")
            if run_once:
                raise
            pytime.sleep(5.0)
            continue

        if run_once:
            # If a position is still open in a single-shot run, allow force-flat test if requested
            if force_stop_now and engine.open_trade is not None:
                spot_snap = fetch_quotes(token, [SPOT_KEY_DEFAULT])[SPOT_KEY_DEFAULT]
                opt_snap = fetch_quotes(token, [ce_meta[0]])[ce_meta[0]]
                bar_row, closed_trade = engine.step_bar(
                    bar_dt_ist=bar_dt,
                    spot_q=spot_snap,
                    opt_q=opt_snap,
                    ce_meta=ce_meta,
                    force_flat=True,
                )
                append_csv_row(bars_csv, bar_fields, bar_row)
                if closed_trade is not None:
                    append_csv_row(trades_csv, trade_fields, closed_trade)
            break


if __name__ == "__main__":
    once_flag = os.environ.get("DRY_RUN_ONCE", "").strip() in ("1", "true", "yes")
    force_flat_flag = os.environ.get("DRY_RUN_FORCE_FLAT", "").strip() in ("1", "true", "yes")
    bars_out = Path(os.environ.get("DRY_RUN_BARS_CSV", r".\dry_run_bars.csv"))
    trades_out = Path(os.environ.get("DRY_RUN_TRADES_CSV", r".\dry_run_trades.csv"))
    run_dry_run(
        bars_csv=bars_out,
        trades_csv=trades_out,
        run_once=once_flag,
        force_stop_now=force_flat_flag,
    )