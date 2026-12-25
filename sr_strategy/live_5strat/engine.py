from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests

from sr_strategy.live_5strat.auth_auto import ensure_valid_token, rotate_token_headless
from sr_strategy.live_5strat.store import Live5StratStore
from sr_strategy.sr_spot_fut_ladder_backtest import (
    _compute_rsi,
    tick_ceil,
    tick_floor,
    tick_round,
)

IST = ZoneInfo("Asia/Kolkata")
API_BASE = "https://api.upstox.com"
SPOT_KEY = "NSE_INDEX|Nifty 50"


@dataclass(frozen=True)
class LiveStrategySpec:
    strategy_id: str
    mode: Literal["FUTURES", "OPTIONS"]
    use_ema: bool
    use_rsi: bool
    fees_per_trade: float
    spread_pts: float


STRATEGY_SPECS: list[LiveStrategySpec] = [
    LiveStrategySpec("1_fut_ema_rsi", "FUTURES", True, True, 145.0, 1.0),
    LiveStrategySpec("2_opt_none", "OPTIONS", False, False, 55.0, 0.5),
    LiveStrategySpec("3_opt_rsi_only", "OPTIONS", False, True, 55.0, 0.5),
    LiveStrategySpec("4_opt_ema_only", "OPTIONS", True, False, 55.0, 0.5),
    LiveStrategySpec("5_opt_ema_rsi", "OPTIONS", True, True, 55.0, 0.5),
]


class Live5StrategyRunner:
    """Runs all 5 NIFTY S/R strategies simultaneously in live paper-trading mode."""

    def __init__(
        self,
        store: Live5StratStore,
        fut_key: str = "NSE_FO|58875",
        poll_seconds: float = 10.0,
        qty: int = 65,
        dry_run: bool = False,
    ) -> None:
        self.store = store
        self.fut_key = fut_key
        self.poll_seconds = poll_seconds
        self.qty = qty
        self.dry_run = dry_run
        self._stop = threading.Event()
        self._token = ""

        # Shared live telemetry shown on the dashboard
        self.state: dict[str, Any] = {
            "status": "STARTING",
            "last_update": "",
            "spot_ltp": 0.0,
            "fut_ltp": 0.0,
            "sr_low": 0.0,
            "sr_high": 0.0,
            "ema9": 0.0,
            "rsi14": 50.0,
            "rvol": 0.0,
            "last_5m_dir": "NEUTRAL",
            "expiry": "",
            "token_status": "PENDING",
            "strategies": [s.strategy_id for s in STRATEGY_SPECS],
            "error": "",
        }

        self._active: dict[str, dict[str, Any]] = {}
        self._locked_zones: dict[str, set[str]] = {s.strategy_id: set() for s in STRATEGY_SPECS}
        self._zone_counts: dict[str, dict[str, int]] = {s.strategy_id: {} for s in STRATEGY_SPECS}
        self._trades_today: dict[str, int] = {s.strategy_id: 0 for s in STRATEGY_SPECS}
        self._last_exit_dt: dict[str, datetime | None] = {s.strategy_id: None for s in STRATEGY_SPECS}
        self._session_date = ""
        self._sr_low = 0.0
        self._sr_high = 0.0
        self._expiry: str = ""
        self._lock = threading.Lock()

        # Restore any open positions from SQLite on restart
        for row in self.store.get_open_positions():
            self._active[row["strategy_id"]] = dict(row)

    def _headers(self) -> dict[str, str]:
        return {"Accept": "application/json", "Authorization": f"Bearer {self._token}"}

    def _get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        r = requests.get(f"{API_BASE}{path}", params=params, headers=self._headers(), timeout=15)
        if r.status_code == 401:
            rotated = rotate_token_headless()
            if rotated:
                self._token = rotated
                self.state["token_status"] = "ROTATED"
                r = requests.get(f"{API_BASE}{path}", params=params, headers=self._headers(), timeout=15)
        r.raise_for_status()
        return r.json()

    def _refresh_prev_day_sr(self, today: date) -> None:
        from_d = (today - timedelta(days=7)).isoformat()
        to_d = (today - timedelta(days=1)).isoformat()
        qk = quote(SPOT_KEY, safe="")
        data = self._get_json(f"/v3/historical-candle/{qk}/days/1/{to_d}/{from_d}")
        candles = data.get("data", {}).get("candles", [])
        if candles:
            last = sorted(candles, key=lambda c: c[0])[-1]
            self._sr_high = float(last[2])
            self._sr_low = float(last[3])

    def _refresh_expiry(self, today: date) -> None:
        data = self._get_json("/v2/option/contract", {"instrument_key": SPOT_KEY})
        exps = sorted({str(c.get("expiry", ""))[:10] for c in data.get("data", []) if c.get("expiry")})
        future = [e for e in exps if e > today.isoformat()]
        self._expiry = future[0] if future else (exps[0] if exps else "")

    def _fetch_live_indicators(self) -> dict[str, Any]:
        s_qk = quote(SPOT_KEY, safe="")
        f_qk = quote(self.fut_key, safe="")
        s_data = self._get_json(f"/v3/historical-candle/intraday/{s_qk}/minutes/1").get("data", {}).get("candles", [])
        f_data = self._get_json(f"/v3/historical-candle/intraday/{f_qk}/minutes/1").get("data", {}).get("candles", [])
        s_data.sort(key=lambda c: c[0])
        f_data.sort(key=lambda c: c[0])
        if not s_data or not f_data:
            raise RuntimeError("No intraday 1m candles returned yet.")

        spot_closes = [float(c[4]) for c in s_data]
        spot_ltp = spot_closes[-1]
        fut_ltp = float(f_data[-1][4])

        # EMA9
        ema9 = spot_closes[0]
        k9 = 2.0 / 10.0
        for px in spot_closes[1:]:
            ema9 = px * k9 + ema9 * (1.0 - k9)

        rsi14 = _compute_rsi(spot_closes, 14)

        vols = [float(c[5]) for c in f_data[-21:]]
        cur_v = vols[-1]
        hist_v = vols[:-1] if len(vols) > 1 else vols
        avg_v = sum(hist_v) / len(hist_v) if hist_v else cur_v
        rvol = (cur_v / avg_v) if avg_v > 0 else 1.0

        # Last completed 5m candle direction
        last_5m_dir = "NEUTRAL"
        if len(s_data) >= 6:
            c_open = float(s_data[-6][1])
            c_close = float(s_data[-2][4])
            last_5m_dir = "BULL" if c_close > c_open else ("BEAR" if c_close < c_open else "NEUTRAL")

        return {
            "spot_ltp": spot_ltp,
            "fut_ltp": fut_ltp,
            "ema9": round(ema9, 2),
            "rsi14": rsi14,
            "rvol": round(rvol, 3),
            "last_5m_dir": last_5m_dir,
            "fut_vol": cur_v,
        }

    def _fetch_option_ltp(self, strike: int, opt_type: Literal["CE", "PE"]) -> tuple[str, str, float] | None:
        if not self._expiry:
            return None
        data = self._get_json(
            "/v2/option/chain",
            {"instrument_key": SPOT_KEY, "expiry_date": self._expiry},
        ).get("data", [])
        for row in data:
            if int(round(float(row.get("strike_price", 0)))) != strike:
                continue
            leg = row.get("call_options" if opt_type == "CE" else "put_options") or {}
            md = leg.get("market_data") or {}
            key = str(leg.get("instrument_key") or "")
            ltp = float(md.get("ltp") or 0.0)
            if key and ltp > 0:
                sym = f"NIFTY {strike} {opt_type} {self._expiry}"
                return key, sym, ltp
        return None

    def _roll_day_if_needed(self, now: datetime) -> None:
        d_str = now.date().isoformat()
        if d_str != self._session_date:
            self._session_date = d_str
            self._locked_zones = {s.strategy_id: set() for s in STRATEGY_SPECS}
            self._zone_counts = {s.strategy_id: {} for s in STRATEGY_SPECS}
            self._trades_today = {s.strategy_id: 0 for s in STRATEGY_SPECS}
            self._last_exit_dt = {s.strategy_id: None for s in STRATEGY_SPECS}
            self._refresh_prev_day_sr(now.date())
            self._refresh_expiry(now.date())

    def _step_strategy(self, spec: LiveStrategySpec, snap: dict[str, Any], now: datetime) -> None:
        sid = spec.strategy_id
        is_opt = spec.mode == "OPTIONS"
        spot_ltp = snap["spot_ltp"]
        fut_ltp = snap["fut_ltp"]

        # Ladder scaling: options use full 10/20/30/50%, futures use scaled 0.10/0.20/0.30/0.50%
        sl_pct = 0.10 if is_opt else 0.0010
        t2_pct = 0.20 if is_opt else 0.0020
        t3_pct = 0.30 if is_opt else 0.0030
        pre_t1_pct = 0.08 if is_opt else 0.0008
        t3_mod_below = 0.02 if is_opt else 0.0002
        t3_ext_pct = 0.50 if is_opt else 0.0050
        trail_pct = 0.08 if is_opt else 0.0008

        pos = self._active.get(sid)
        if pos is not None:
            if is_opt:
                parts = pos["symbol"].split()
                strike = int(parts[1])
                opt_t: Literal["CE", "PE"] = "CE" if pos["side"] == "LONG" else "PE"
                res = self._fetch_option_ltp(strike, opt_t)
                cur_px = res[2] if res else pos["current_px"]
                is_long = True
            else:
                cur_px = fut_ltp
                is_long = pos["side"] == "LONG"

            entry_px = float(pos["entry_px"])
            stop_px = float(pos["stop_px"])
            target_px = float(pos["target_px"])
            peak_px = float(pos["peak_px"])
            stage = str(pos["stage"])
            exit_reason: str | None = None

            if now.time() >= dtime(15, 14):
                exit_reason = "SQUAREOFF"
            elif is_long:
                if cur_px <= stop_px:
                    exit_reason = stage if stage != "INITIAL" else "SL"
                elif cur_px >= target_px:
                    exit_reason = "TARGET"
                else:
                    peak_px = max(peak_px, cur_px)
                    if cur_px >= entry_px * (1.0 + t2_pct) and stage != "SL_TRAIL_T3":
                        stage = "SL_TRAIL_T2"
                    if stage != "SL_TRAIL_T3" and cur_px >= entry_px * (1.0 + t3_pct) * (1.0 - t3_mod_below):
                        target_px = tick_round(entry_px * (1.0 + t3_ext_pct))
                        stop_px = max(stop_px, tick_floor(peak_px * (1.0 - trail_pct)))
                        stage = "SL_TRAIL_T3"
                    elif stage == "INITIAL" and cur_px >= entry_px * (1.0 + pre_t1_pct):
                        stop_px = max(stop_px, tick_floor(peak_px * (1.0 - trail_pct)))
                        stage = "SL_TRAIL_T1"
                    elif stage in ("SL_TRAIL_T1", "SL_TRAIL_T2", "SL_TRAIL_T3"):
                        stop_px = max(stop_px, tick_floor(peak_px * (1.0 - trail_pct)))
            else:
                if cur_px >= stop_px:
                    exit_reason = stage if stage != "INITIAL" else "SL"
                elif cur_px <= target_px:
                    exit_reason = "TARGET"
                else:
                    peak_px = min(peak_px, cur_px)
                    if cur_px <= entry_px * (1.0 - t2_pct) and stage != "SL_TRAIL_T3":
                        stage = "SL_TRAIL_T2"
                    if stage != "SL_TRAIL_T3" and cur_px <= entry_px * (1.0 - t3_pct) * (1.0 + t3_mod_below):
                        target_px = tick_round(entry_px * (1.0 - t3_ext_pct))
                        stop_px = min(stop_px, tick_ceil(peak_px * (1.0 + trail_pct)))
                        stage = "SL_TRAIL_T3"
                    elif stage == "INITIAL" and cur_px <= entry_px * (1.0 - pre_t1_pct):
                        stop_px = min(stop_px, tick_ceil(peak_px * (1.0 + trail_pct)))
                        stage = "SL_TRAIL_T1"
                    elif stage in ("SL_TRAIL_T1", "SL_TRAIL_T2", "SL_TRAIL_T3"):
                        stop_px = min(stop_px, tick_ceil(peak_px * (1.0 + trail_pct)))

            pts = (cur_px - entry_px) if is_long else (entry_px - cur_px)
            unr = round(pts * self.qty, 2)

            if exit_reason:
                slip = spec.spread_pts / 2.0
                exit_px = max(0.05, cur_px - slip) if is_long else (cur_px + slip)
                gross = round(((exit_px - entry_px) if is_long else (entry_px - exit_px)) * self.qty, 2)
                net = round(gross - spec.fees_per_trade, 2)
                self.store.record_trade(
                    {
                        "trade_id": f"{sid}-{uuid.uuid4().hex[:8].upper()}",
                        "session_date": self._session_date,
                        "strategy_id": sid,
                        "mode": spec.mode,
                        "side": pos["side"],
                        "symbol": pos["symbol"],
                        "zone": pos["zone"],
                        "entry_ts": pos["entry_ts"],
                        "exit_ts": now.isoformat(),
                        "entry_px": entry_px,
                        "exit_px": round(exit_px, 2),
                        "qty": self.qty,
                        "exit_reason": exit_reason,
                        "gross_pnl_inr": gross,
                        "est_fees_inr": spec.fees_per_trade,
                        "net_pnl_inr": net,
                    }
                )
                self.store.delete_open_position(sid)
                self._active.pop(sid, None)
                if exit_reason in ("SL", "SL_TRAIL_T1", "SL_TRAIL_T2", "SL_TRAIL_T3"):
                    self._locked_zones[sid].add(pos["zone"])
                self._last_exit_dt[sid] = now
                self._trades_today[sid] += 1
            else:
                pos.update(
                    {
                        "current_px": round(cur_px, 2),
                        "stop_px": round(stop_px, 2),
                        "target_px": round(target_px, 2),
                        "peak_px": round(peak_px, 2),
                        "stage": stage,
                        "unrealized_pnl": unr,
                    }
                )
                self.store.upsert_open_position(pos)
            return

        # --- Entry evaluation ---
        if not (dtime(10, 0) <= now.time() <= dtime(15, 0)):
            return
        if self._sr_high <= self._sr_low or (self._sr_high - self._sr_low) < 20.0:
            return
        if snap["fut_vol"] <= 0 or snap["rvol"] < 1.0:
            return
        if self._trades_today[sid] >= 5:
            return
        last_ex = self._last_exit_dt[sid]
        if last_ex is not None and (now - last_ex).total_seconds() / 60.0 < 10.0:
            return

        side: Literal["LONG", "SHORT"] | None = None
        zone = ""
        if spot_ltp >= self._sr_high + 8.0 and snap["last_5m_dir"] == "BULL":
            side, zone = "LONG", f"R1_{self._sr_high:.2f}"
        elif spot_ltp <= self._sr_low - 8.0 and snap["last_5m_dir"] == "BEAR":
            side, zone = "SHORT", f"S1_{self._sr_low:.2f}"

        if not side or zone in self._locked_zones[sid] or self._zone_counts[sid].get(zone, 0) >= 2:
            return

        if spec.use_ema and spot_ltp > 0 and (abs(spot_ltp - snap["ema9"]) / spot_ltp) <= 0.0015:
            return
        if spec.use_rsi:
            if side == "LONG" and snap["rsi14"] >= 70.0:
                return
            if side == "SHORT" and snap["rsi14"] <= 25.0:
                return

        slip = spec.spread_pts / 2.0
        if is_opt:
            strike = int(round(spot_ltp / 50.0) * 50)
            opt_t = "CE" if side == "LONG" else "PE"
            res = self._fetch_option_ltp(strike, opt_t)
            if not res:
                return
            ikey, symbol, ltp = res
            entry_px = tick_round(ltp + slip)
            stop_px = tick_floor(entry_px * (1.0 - sl_pct))
            target_px = tick_round(entry_px * (1.0 + t3_pct))
        else:
            ikey, symbol = self.fut_key, f"NIFTY FUT ({self.fut_key})"
            entry_px = (fut_ltp + slip) if side == "LONG" else (fut_ltp - slip)
            stop_px = tick_floor(entry_px * (1.0 - sl_pct)) if side == "LONG" else tick_ceil(entry_px * (1.0 + sl_pct))
            target_px = tick_round(entry_px * (1.0 + t3_pct)) if side == "LONG" else tick_round(entry_px * (1.0 - t3_pct))

        self._zone_counts[sid][zone] = self._zone_counts[sid].get(zone, 0) + 1
        row = {
            "strategy_id": sid,
            "mode": spec.mode,
            "side": side,
            "symbol": symbol,
            "instrument_key": ikey,
            "zone": zone,
            "entry_ts": now.isoformat(),
            "entry_px": round(entry_px, 2),
            "current_px": round(entry_px, 2),
            "stop_px": round(stop_px, 2),
            "target_px": round(target_px, 2),
            "stage": "INITIAL",
            "qty": self.qty,
            "unrealized_pnl": 0.0,
            "peak_px": round(entry_px, 2),
        }
        self._active[sid] = row
        self.store.upsert_open_position(row)

    def run_forever(self) -> None:
        if self.dry_run:
            with self._lock:
                self.state.update({"status": "DRY_RUN", "token_status": "SKIPPED", "last_update": datetime.now(IST).isoformat()})
            return

        self._token = ensure_valid_token()
        with self._lock:
            self.state["token_status"] = "VALID"
            self.state["status"] = "RUNNING"

        while not self._stop.is_set():
            try:
                now = datetime.now(IST)
                self._roll_day_if_needed(now)
                snap = self._fetch_live_indicators()
                for spec in STRATEGY_SPECS:
                    self._step_strategy(spec, snap, now)
                with self._lock:
                    self.state.update(
                        {
                            "status": "RUNNING",
                            "last_update": now.strftime("%Y-%m-%d %H:%M:%S IST"),
                            "spot_ltp": snap["spot_ltp"],
                            "fut_ltp": snap["fut_ltp"],
                            "sr_low": self._sr_low,
                            "sr_high": self._sr_high,
                            "ema9": snap["ema9"],
                            "rsi14": snap["rsi14"],
                            "rvol": snap["rvol"],
                            "last_5m_dir": snap["last_5m_dir"],
                            "expiry": self._expiry,
                            "error": "",
                        }
                    )
            except Exception as exc:
                with self._lock:
                    self.state["error"] = str(exc)
                    self.state["status"] = "ERROR"
            time.sleep(self.poll_seconds)

    def stop(self) -> None:
        self._stop.set()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            state = dict(self.state)
        return {
            "engine": state,
            "strategy_stats": self.store.get_strategy_stats([s.strategy_id for s in STRATEGY_SPECS]),
            "open_positions": self.store.get_open_positions(),
            "trades": self.store.get_trades(limit=200),
        }
