from __future__ import annotations

import argparse
import csv
import json
import os
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, time as dtime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests

IST = ZoneInfo("Asia/Kolkata")
DEFAULT_FUT_KEY = "NSE_FO|58875"


def load_dotenv_if_present(env_path: Path) -> None:
    """Non-interactive .env loader that does not overwrite already-set env vars."""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def _parse_ist_timestamp(ts_raw: str) -> datetime:
    dt = datetime.fromisoformat(ts_raw)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def build_dashboard_state(engine: "PaperEngine", payload: dict[str, Any]) -> dict[str, Any]:
    """Attach zone-lock metadata and loss-cap headroom fields for the dashboard."""
    realized = float(payload.get("realized_pnl_inr", getattr(engine, "realized_pnl_inr", 0.0)) or 0.0)
    loss_cap = float(payload.get("loss_cap_inr", engine._loss_cap_inr()))
    qty = float(payload.get("qty", getattr(engine.cfg, "qty", 65)) or 65)
    stop_pts = float(getattr(engine.cfg, "stop_pts", 25.0))
    max_spread_pts = float(getattr(engine.cfg, "max_spread_pts", 3.0))
    est_fees = float(engine._est_fees_inr())

    worst_case_loss = qty * (stop_pts + max_spread_pts * 0.5) + est_fees
    remaining_headroom = realized - loss_cap

    locked_raw = getattr(engine, "locked_zones", None)
    if locked_raw is None:
        locked_raw = payload.get("locked_zones") or []
    locked_zones = sorted({str(z).strip() for z in locked_raw if str(z).strip()})

    enriched = dict(payload)
    enriched["locked_zones"] = locked_zones
    enriched["entry_buf_pts"] = float(getattr(engine.cfg, "buf_pts", 8.0))
    enriched["worst_case_loss_inr"] = round(worst_case_loss, 2)
    enriched["loss_cap_remaining_inr"] = round(remaining_headroom, 2)
    enriched["headroom_blocks_entry"] = remaining_headroom < worst_case_loss
    return enriched


@dataclass
class Position:
    trade_id: str
    side: str  # "LONG" | "SHORT"
    zone: str
    entry_ts: str
    entry_signal_px: float
    entry_fill_px: float
    qty: int
    stop_px: float
    target_px: float
    trail_activation_pts: float
    trail_offset_pts: float
    trail_active: bool = False
    best_px: float = 0.0
    rvol_fut: float = 0.0
    rvol_source: str = "futures"
    spread_at_entry: float = 0.0
    slippage_pts: float = 0.0


@dataclass
class EngineConfig:
    fut_csv: Path
    out_dir: Path
    fut_key: str = DEFAULT_FUT_KEY
    poll_seconds: float = 5.0
    qty: int = 65
    stop_pts: float = 25.0
    target_pts: float = 70.0
    trail_activation_pts: float = 40.0
    trail_offset_pts: float = 15.0
    buf_pts: float = 8.0
    min_rvol: float = 1.0
    max_trades_per_zone: int = 2
    daily_trades_cap: int = 5
    daily_loss_cap_pct: float = 1.5
    capital_inr: float = 250000.0
    cooldown_minutes: int = 10
    max_spread_pts: float = 3.0
    min_sr_band_pts: float = 20.0
    entry_cutoff: str = "15:00"
    hard_entry_cutoff: str = "09:45"
    allow_opening_bell: bool = False
    square_off: str = "15:14"
    dashboard_port: int = 8765
    non_interactive: bool = True
    freeze_sr_on_seed: bool = False
    restore_same_day_state: bool = True
    replay_csv: Path | None = None
    replay_seed_bars: int = 0
    replay_spread: float = 1.0
    replay_delay_ms: float = 0.0
    no_dashboard: bool = False


class CandleAggregator:
    def __init__(self) -> None:
        self.bars_1m: list[dict[str, Any]] = []
        self.bars_5m: list[dict[str, Any]] = []
        self.bars_15m: list[dict[str, Any]] = []
        self.bars_1h: list[dict[str, Any]] = []
        self._vol_hist: deque[float] = deque(maxlen=20)

    @staticmethod
    def _bucket_start(dt: datetime, minutes: int) -> str:
        total_min = dt.hour * 60 + dt.minute
        bucket_min = (total_min // minutes) * minutes
        h, m = divmod(bucket_min, 60)
        return dt.replace(hour=h, minute=m, second=0, microsecond=0).isoformat()

    def _upsert(
        self,
        target: list[dict[str, Any]],
        bucket: str,
        o: float,
        h: float,
        l: float,
        c: float,
        v: float,
    ) -> None:
        if target and target[-1]["time"] == bucket:
            b = target[-1]
            b["high"] = max(b["high"], h)
            b["low"] = min(b["low"], l)
            b["close"] = c
            b["volume"] += v
        else:
            target.append(
                {"time": bucket, "open": o, "high": h, "low": l, "close": c, "volume": v}
            )
            if len(target) > 1500:
                del target[:-1500]

    def push_1m(
        self, dt: datetime, o: float, h: float, l: float, c: float, v: float
    ) -> tuple[float, str]:
        ts = dt.isoformat()
        self._upsert(self.bars_1m, ts, o, h, l, c, v)
        self._upsert(self.bars_5m, self._bucket_start(dt, 5), o, h, l, c, v)
        self._upsert(self.bars_15m, self._bucket_start(dt, 15), o, h, l, c, v)
        self._upsert(self.bars_1h, self._bucket_start(dt, 60), o, h, l, c, v)

        if v > 0:
            avg_v = (sum(self._vol_hist) / len(self._vol_hist)) if self._vol_hist else v
            rvol = (v / avg_v) if avg_v > 0 else 1.0
            self._vol_hist.append(v)
            return round(rvol, 3), "futures"
        return 0.0, "missing"


class PaperEngine:
    def __init__(self, cfg: EngineConfig) -> None:
        self.cfg = cfg
        self.cfg.out_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.cfg.out_dir / "live_state.json"
        self.trades_csv = self.cfg.out_dir / "paper_fut_trades.csv"
        self.sr_history_path = self.cfg.out_dir / "sr_levels_history.json"
        self.post_close_log_path = self.cfg.out_dir / "post_close_bars.jsonl"
        self.agg = CandleAggregator()
        self.lock = threading.Lock()

        self.session_date = datetime.now(IST).strftime("%Y-%m-%d")
        self.mode = "RUNNING"
        self.kill_switch_reason: str | None = None
        self.open_position: Position | None = None
        self.closed_trades: list[dict[str, Any]] = []
        self.last_exit_dt: datetime | None = None
        self.zone_counts: dict[str, int] = {}
        self.locked_zones: set[str] = set()
        self.realized_pnl_inr = 0.0
        self.unrealized_pnl_inr = 0.0
        self.sr_levels: dict[str, list[float]] = {"1d": [], "1w": []}
        self.sr_levels_by_session: dict[str, dict[str, Any]] = {}
        self.last_tick_ts: str | None = None
        self.last_px: float | None = None
        self.rvol_sources = {"futures": 0, "spot_proxy": 0, "missing": 0}
        self.feed_status: dict[str, Any] = {
            "instrument_key": cfg.fut_key,
            "poll_seconds": cfg.poll_seconds,
            "poll_errors": 0,
            "last_error": None,
            "last_bar_ts": None,
            "last_bar_mode": None,
            "restored_from_state": False,
        }
        self._trade_seq = 0
        self._load_sr_history()
        self._ensure_csv()
        self.seed_from_csv()
        if self.cfg.restore_same_day_state and self.cfg.replay_csv is None:
            self._restore_same_day_state()
        self.flush_state()

    def _restore_same_day_state(self) -> None:
        """Restore same-day realized PnL, locked zones, trade counts, and loss-cap halt."""
        today_ist = datetime.now(IST).strftime("%Y-%m-%d")
        restored = False

        if self.state_path.exists():
            try:
                saved = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(saved, dict) and saved.get("session_date") == today_ist:
                    self.session_date = today_ist
                    self.realized_pnl_inr = float(saved.get("realized_pnl_inr") or 0.0)
                    locked = saved.get("locked_zones") or []
                    self.locked_zones = {str(z).strip() for z in locked if str(z).strip()}
                    saved_trades = saved.get("closed_trades") or []
                    if isinstance(saved_trades, list):
                        self.closed_trades = [
                            t for t in saved_trades if t.get("session_date") == today_ist
                        ]
                        self._trade_seq = len(self.closed_trades)
                        counts: dict[str, int] = {}
                        last_exit_str: str | None = None
                        for t in self.closed_trades:
                            z = str(t.get("zone") or "").strip()
                            if z:
                                counts[z] = counts.get(z, 0) + 1
                            if t.get("exit_ts"):
                                last_exit_str = str(t["exit_ts"])
                        self.zone_counts = counts
                        if last_exit_str:
                            try:
                                self.last_exit_dt = _parse_ist_timestamp(last_exit_str)
                            except Exception:
                                pass
                    if saved.get("mode") == "HALTED_LOSS_CAP":
                        self.mode = "HALTED_LOSS_CAP"
                    restored = True
            except Exception:
                restored = False

        if not restored and self.trades_csv.exists():
            try:
                with self.trades_csv.open(encoding="utf-8") as f:
                    rows = [r for r in csv.DictReader(f) if r.get("session_date") == today_ist]
                if rows:
                    self.session_date = today_ist
                    self.closed_trades = rows
                    self._trade_seq = len(rows)
                    self.realized_pnl_inr = float(rows[-1].get("daily_cum_pnl_inr") or 0.0)
                    counts = {}
                    locked_set: set[str] = set()
                    for r in rows:
                        z = str(r.get("zone") or "").strip()
                        if z:
                            counts[z] = counts.get(z, 0) + 1
                            if r.get("exit_reason") in ("TRAIL", "STOP"):
                                locked_set.add(z)
                    self.zone_counts = counts
                    self.locked_zones = locked_set
                    if self.realized_pnl_inr <= self._loss_cap_inr():
                        self.mode = "HALTED_LOSS_CAP"
                    restored = True
            except Exception:
                restored = False

        self.feed_status["restored_from_state"] = restored

    def append_post_close_log(self, entry: dict[str, Any]) -> None:
        """Append a JSONL record for post-close or flat-tick observations."""
        record = {"logged_at": datetime.now(IST).isoformat(), **entry}
        with self.lock:
            with self.post_close_log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")

    def _load_sr_history(self) -> None:
        if not self.sr_history_path.exists():
            return
        try:
            data = json.loads(self.sr_history_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self.sr_levels_by_session = data
        except Exception:
            self.sr_levels_by_session = {}

    def _write_json_atomic(self, target_path: Path, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, indent=2)
        tmp = target_path.with_suffix(target_path.suffix + ".tmp")
        tmp.write_text(encoded, encoding="utf-8")
        for attempt in range(6):
            try:
                os.replace(tmp, target_path)
                break
            except PermissionError:
                if attempt == 5:
                    target_path.write_text(encoded, encoding="utf-8")
                    if tmp.exists():
                        try:
                            tmp.unlink()
                        except OSError:
                            pass
                else:
                    time.sleep(0.05 * (attempt + 1))

    def _record_sr_session(self, session_date: str, source: str) -> None:
        self.sr_levels_by_session[session_date] = {
            "1d": list(self.sr_levels.get("1d") or []),
            "1w": list(self.sr_levels.get("1w") or []),
            "source": source,
            "updated_at": datetime.now(IST).isoformat(),
        }
        self._write_json_atomic(self.sr_history_path, self.sr_levels_by_session)

    def _ensure_csv(self) -> None:
        if not self.trades_csv.exists():
            with self.trades_csv.open("w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow([
                    "session_date", "trade_id", "side", "zone", "entry_ts", "exit_ts",
                    "entry_signal_px", "entry_fill_px", "exit_signal_px", "exit_fill_px",
                    "qty", "rvol_fut", "rvol_source", "spread_at_entry", "slippage_pts",
                    "exit_reason", "gross_pnl_inr", "est_fees_inr", "net_pnl_inr",
                    "daily_cum_pnl_inr", "daily_loss_cap_hit",
                ])

    def seed_from_csv(self) -> None:
        source_csv = self.cfg.replay_csv if self.cfg.replay_csv is not None else self.cfg.fut_csv
        if not source_csv.exists():
            self.set_kill_switch("Missing stitched futures CSV")
            return
        max_seed = self.cfg.replay_seed_bars if self.cfg.replay_seed_bars > 0 else None

        closes: list[float] = []
        closes_by_day: dict[str, list[float]] = {}
        seeded_bars = 0
        last_dt: datetime | None = None
        with source_csv.open(encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                if max_seed is not None and seeded_bars >= max_seed:
                    break
                ts_raw = (row.get("timestamp") or "").strip()
                if not ts_raw:
                    continue
                dt = _parse_ist_timestamp(ts_raw)
                last_dt = dt
                vol = float(row.get("volume") or 0.0)
                if vol > 0:
                    self.rvol_sources["futures"] += 1
                else:
                    self.rvol_sources["missing"] += 1

                px_raw = (row.get("close") or row.get("price") or "").strip()
                if not px_raw:
                    continue
                px = float(px_raw)
                if px <= 0:
                    continue
                o = float(row.get("open") or px)
                h = float(row.get("high") or px)
                l = float(row.get("low") or px)
                self.agg.push_1m(dt, o, h, l, px, vol)
                closes.append(px)
                closes_by_day.setdefault(dt.strftime("%Y-%m-%d"), []).append(px)
                self.last_px = px
                self.last_tick_ts = dt.isoformat()
                seeded_bars += 1

        for day_key, day_closes in closes_by_day.items():
            if len(day_closes) >= 20:
                d_hi, d_lo = max(day_closes), min(day_closes)
                if (d_hi - d_lo) >= max(self.cfg.min_sr_band_pts, 1.0):
                    self.sr_levels_by_session[day_key] = {
                        "1d": [round(d_lo, 2), round((d_hi + d_lo) / 2, 2), round(d_hi, 2)],
                        "1w": [round(min(closes) * 0.992, 2), round(max(closes) * 1.008, 2)],
                        "source": "seed_day",
                        "updated_at": datetime.now(IST).isoformat(),
                    }
        if self.sr_levels_by_session:
            self._write_json_atomic(self.sr_history_path, self.sr_levels_by_session)

        if closes and len(closes) >= 20:
            hi, lo = max(closes[-240:]), min(closes[-240:])
            if (hi - lo) >= max(self.cfg.min_sr_band_pts, 1.0):
                self.sr_levels = {
                    "1d": [round(lo, 2), round((hi + lo) / 2, 2), round(hi, 2)],
                    "1w": [round(min(closes) * 0.992, 2), round(max(closes) * 1.008, 2)],
                }
                seed_day = last_dt.strftime("%Y-%m-%d") if last_dt else self.session_date
                self._record_sr_session(seed_day, "seed")
        if seeded_bars == 0:
            self.set_kill_switch("Awaiting live OHLC bars (CSV has no close/price column)")
        elif self.rvol_sources["futures"] == 0:
            self.set_kill_switch("rvol_sources.futures == 0 (observe-only)")

    def set_kill_switch(self, reason: str) -> None:
        self.mode = "OBSERVE_ONLY"
        self.kill_switch_reason = reason

    def _parse_hhmm(self, hhmm: str) -> dtime:
        h, m = map(int, hhmm.split(":"))
        return dtime(h, m)

    def _loss_cap_inr(self) -> float:
        return -(self.cfg.capital_inr * (self.cfg.daily_loss_cap_pct / 100.0))

    def _est_fees_inr(self) -> float:
        return 145.0

    def _clamp_spread(self, spread: float) -> float:
        return min(max(0.0, float(spread)), max(0.0, self.cfg.max_spread_pts))

    def on_bar(
        self,
        dt: datetime,
        o: float,
        h: float,
        l: float,
        c: float,
        v: float,
        spread: float = 0.5,
    ) -> None:
        dt = dt.astimezone(IST) if dt.tzinfo else dt.replace(tzinfo=IST)
        safe_spread = self._clamp_spread(spread)
        bar_high = max(o, h, l, c)
        bar_low = min(o, h, l, c)

        with self.lock:
            self.session_date = dt.strftime("%Y-%m-%d")
            rvol, src = self.agg.push_1m(dt, o, bar_high, bar_low, c, v)
            self.rvol_sources[src] = self.rvol_sources.get(src, 0) + 1
            self.last_px = c
            self.last_tick_ts = dt.isoformat()

            if not self.sr_levels.get("1d") and not getattr(self.cfg, "freeze_sr_on_seed", False):
                recent_1m = self.agg.bars_1m[-240:]
                if len(recent_1m) >= 20:
                    hi = max(b["high"] for b in recent_1m)
                    lo = min(b["low"] for b in recent_1m)
                    if (hi - lo) >= max(self.cfg.min_sr_band_pts, 1.0):
                        self.sr_levels = {
                            "1d": [round(lo, 2), round((hi + lo) / 2, 2), round(hi, 2)],
                            "1w": [round(lo * 0.992, 2), round(hi * 1.008, 2)],
                        }
                        self._record_sr_session(self.session_date, "live_1m")
            elif self.sr_levels.get("1d") and self.session_date not in self.sr_levels_by_session:
                self._record_sr_session(self.session_date, "carried_1d")

            if src == "missing":
                self.set_kill_switch("Live futures volume missing on bar")
            elif self.mode == "OBSERVE_ONLY" and self.kill_switch_reason and (
                "volume missing" in self.kill_switch_reason
                or "volume == 0" in self.kill_switch_reason
                or "Awaiting live OHLC" in self.kill_switch_reason
            ):
                self.mode = "RUNNING"
                self.kill_switch_reason = None

            if self.open_position is not None:
                pos = self.open_position
                extreme_move = (
                    (bar_high - pos.entry_fill_px)
                    if pos.side == "LONG"
                    else (pos.entry_fill_px - bar_low)
                )
                close_move = (
                    (c - pos.entry_fill_px)
                    if pos.side == "LONG"
                    else (pos.entry_fill_px - c)
                )
                self.unrealized_pnl_inr = round(close_move * pos.qty, 2)

                exit_reason: str | None = None
                exit_px = c
                if dt.time() >= self._parse_hhmm(self.cfg.square_off):
                    exit_reason = "SQUAREOFF"
                    exit_px = c
                elif pos.side == "LONG" and bar_low <= pos.stop_px:
                    exit_reason = "TRAIL" if pos.trail_active else "STOP"
                    exit_px = o if o <= pos.stop_px else pos.stop_px
                elif pos.side == "SHORT" and bar_high >= pos.stop_px:
                    exit_reason = "TRAIL" if pos.trail_active else "STOP"
                    exit_px = o if o >= pos.stop_px else pos.stop_px
                elif pos.side == "LONG" and bar_high >= pos.target_px:
                    exit_reason = "TARGET"
                    exit_px = o if o >= pos.target_px else pos.target_px
                elif pos.side == "SHORT" and bar_low <= pos.target_px:
                    exit_reason = "TARGET"
                    exit_px = o if o <= pos.target_px else pos.target_px

                if exit_reason:
                    self._close_position(dt, round(exit_px, 2), exit_reason, safe_spread)
                    self.flush_state()
                    return

                pos.best_px = (
                    max(pos.best_px, bar_high)
                    if pos.side == "LONG"
                    else min(pos.best_px, bar_low)
                )
                if extreme_move >= pos.trail_activation_pts:
                    pos.trail_active = True
                    if pos.side == "LONG":
                        pos.stop_px = max(pos.stop_px, pos.best_px - pos.trail_offset_pts)
                    else:
                        pos.stop_px = min(pos.stop_px, pos.best_px + pos.trail_offset_pts)

            loss_cap_hit = (self.realized_pnl_inr + self.unrealized_pnl_inr) <= self._loss_cap_inr()
            if loss_cap_hit:
                self.mode = "HALTED_LOSS_CAP"
                self.flush_state()
                return

            if self.mode != "RUNNING" or self.open_position is not None:
                self.flush_state()
                return

            if self.last_exit_dt is not None:
                if dt <= self.last_exit_dt:
                    self.flush_state()
                    return
                elapsed_min = (dt - self.last_exit_dt).total_seconds() / 60.0
                if elapsed_min < max(float(self.cfg.cooldown_minutes), 1.0):
                    self.flush_state()
                    return

            if len(self.closed_trades) >= self.cfg.daily_trades_cap:
                self.flush_state()
                return

            worst_case_loss_inr = (
                self.cfg.qty * (self.cfg.stop_pts + safe_spread)
                + self._est_fees_inr()
            )
            if (self.realized_pnl_inr - worst_case_loss_inr) < self._loss_cap_inr():
                self.flush_state()
                return

            t_now = dt.time()
            if t_now > self._parse_hhmm(self.cfg.entry_cutoff):
                self.flush_state()
                return
            if t_now < self._parse_hhmm(self.cfg.hard_entry_cutoff) and not self.cfg.allow_opening_bell:
                self.flush_state()
                return

            levels = self.sr_levels.get("1d") or []
            if len(levels) >= 2 and rvol >= self.cfg.min_rvol:
                low_lvl, high_lvl = levels[0], levels[-1]
                if (high_lvl - low_lvl) < self.cfg.min_sr_band_pts:
                    self.flush_state()
                    return

                side: str | None = None
                zone = ""
                if c >= high_lvl + self.cfg.buf_pts:
                    side, zone = "LONG", f"R1_{high_lvl}"
                elif c <= low_lvl - self.cfg.buf_pts:
                    side, zone = "SHORT", f"S1_{low_lvl}"

                if (
                    side
                    and zone not in self.locked_zones
                    and self.zone_counts.get(zone, 0) < self.cfg.max_trades_per_zone
                ):
                    self._trade_seq += 1
                    slip = safe_spread / 2.0
                    fill_px = c + slip if side == "LONG" else c - slip
                    stop_px = fill_px - self.cfg.stop_pts if side == "LONG" else fill_px + self.cfg.stop_pts
                    target_px = fill_px + self.cfg.target_pts if side == "LONG" else fill_px - self.cfg.target_pts
                    self.open_position = Position(
                        trade_id=f"P1-{self.session_date}-{self._trade_seq:02d}",
                        side=side,
                        zone=zone,
                        entry_ts=dt.isoformat(),
                        entry_signal_px=c,
                        entry_fill_px=round(fill_px, 2),
                        qty=self.cfg.qty,
                        stop_px=round(stop_px, 2),
                        target_px=round(target_px, 2),
                        trail_activation_pts=self.cfg.trail_activation_pts,
                        trail_offset_pts=self.cfg.trail_offset_pts,
                        best_px=fill_px,
                        rvol_fut=rvol,
                        rvol_source=src,
                        spread_at_entry=safe_spread,
                        slippage_pts=round(slip, 2),
                    )
                    self.zone_counts[zone] = self.zone_counts.get(zone, 0) + 1
                    self.unrealized_pnl_inr = 0.0

            self.flush_state()

    def _close_position(self, dt: datetime, px: float, reason: str, spread: float) -> None:
        pos = self.open_position
        assert pos is not None
        safe_spread = self._clamp_spread(spread)
        exit_slip = safe_spread / 2.0
        fill_px = px - exit_slip if pos.side == "LONG" else px + exit_slip
        pts = (fill_px - pos.entry_fill_px) if pos.side == "LONG" else (pos.entry_fill_px - fill_px)
        gross = round(pts * pos.qty, 2)
        fees = self._est_fees_inr()
        net = round(gross - fees, 2)
        self.realized_pnl_inr = round(self.realized_pnl_inr + net, 2)
        self.unrealized_pnl_inr = 0.0
        self.last_exit_dt = dt
        loss_cap_hit = self.realized_pnl_inr <= self._loss_cap_inr()

        if reason in ("TRAIL", "STOP"):
            self.locked_zones.add(pos.zone)

        record = {
            "session_date": self.session_date,
            "trade_id": pos.trade_id,
            "side": pos.side,
            "zone": pos.zone,
            "entry_ts": pos.entry_ts,
            "exit_ts": dt.isoformat(),
            "entry_signal_px": pos.entry_signal_px,
            "entry_fill_px": pos.entry_fill_px,
            "exit_signal_px": px,
            "exit_fill_px": round(fill_px, 2),
            "qty": pos.qty,
            "rvol_fut": pos.rvol_fut,
            "rvol_source": pos.rvol_source,
            "spread_at_entry": pos.spread_at_entry,
            "slippage_pts": round(pos.slippage_pts + exit_slip, 2),
            "exit_reason": reason,
            "gross_pnl_inr": gross,
            "est_fees_inr": fees,
            "net_pnl_inr": net,
            "daily_cum_pnl_inr": self.realized_pnl_inr,
            "daily_loss_cap_hit": loss_cap_hit,
        }
        self.closed_trades.append(record)
        with self.trades_csv.open("a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow([record[k] for k in [
                "session_date", "trade_id", "side", "zone", "entry_ts", "exit_ts",
                "entry_signal_px", "entry_fill_px", "exit_signal_px", "exit_fill_px",
                "qty", "rvol_fut", "rvol_source", "spread_at_entry", "slippage_pts",
                "exit_reason", "gross_pnl_inr", "est_fees_inr", "net_pnl_inr",
                "daily_cum_pnl_inr", "daily_loss_cap_hit",
            ]])
        self.open_position = None
        if loss_cap_hit:
            self.mode = "HALTED_LOSS_CAP"

    def flush_state(self) -> None:
        payload = {
            "session_date": self.session_date,
            "mode": self.mode,
            "kill_switch_reason": self.kill_switch_reason,
            "last_tick_ts": self.last_tick_ts,
            "last_px": self.last_px,
            "qty": self.cfg.qty,
            "realized_pnl_inr": self.realized_pnl_inr,
            "unrealized_pnl_inr": self.unrealized_pnl_inr,
            "total_pnl_inr": round(self.realized_pnl_inr + self.unrealized_pnl_inr, 2),
            "loss_cap_inr": self._loss_cap_inr(),
            "trades_today": len(self.closed_trades) + (1 if self.open_position else 0),
            "daily_trades_cap": self.cfg.daily_trades_cap,
            "cooldown_minutes": self.cfg.cooldown_minutes,
            "last_exit_ts": self.last_exit_dt.isoformat() if self.last_exit_dt else None,
            "locked_zones": sorted(self.locked_zones),
            "rvol_sources": self.rvol_sources,
            "sr_levels": self.sr_levels,
            "sr_levels_by_session": self.sr_levels_by_session,
            "feed_status": self.feed_status,
            "open_position": asdict(self.open_position) if self.open_position else None,
            "closed_trades": self.closed_trades[-50:],
            "candles": {
                "1m": self.agg.bars_1m[-400:],
                "5m": self.agg.bars_5m[-300:],
                "15m": self.agg.bars_15m[-250:],
                "1h": self.agg.bars_1h[-200:],
            },
        }
        payload = build_dashboard_state(self, payload)
        encoded = json.dumps(payload)
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(encoded, encoding="utf-8")
        for attempt in range(6):
            try:
                os.replace(tmp, self.state_path)
                break
            except PermissionError:
                if attempt == 5:
                    self.state_path.write_text(encoded, encoding="utf-8")
                    if tmp.exists():
                        try:
                            tmp.unlink()
                        except OSError:
                            pass
                else:
                    time.sleep(0.05 * (attempt + 1))


def run_csv_replay(
    engine: PaperEngine,
    csv_path: Path,
    seed_bars: int,
    spread: float = 1.0,
    delay_ms: float = 0.0,
) -> int:
    """Step bars after seed_bars through PaperEngine.on_bar() without live polling."""
    if not csv_path.exists():
        engine.set_kill_switch("Missing replay futures CSV")
        engine.flush_state()
        return 0

    with csv_path.open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    start_idx = max(0, min(seed_bars, len(rows)))
    engine.feed_status["last_error"] = None
    replayed = 0

    for row in rows[start_idx:]:
        ts_raw = (row.get("timestamp") or "").strip()
        px_raw = (row.get("close") or row.get("price") or "").strip()
        if not ts_raw or not px_raw:
            continue

        dt = _parse_ist_timestamp(ts_raw)
        c = float(px_raw)
        if c <= 0:
            continue

        o = float(row.get("open") or c)
        h = float(row.get("high") or c)
        l = float(row.get("low") or c)
        v = float(row.get("volume") or 0.0)

        engine.feed_status["last_bar_ts"] = dt.isoformat()
        engine.feed_status["last_bar_mode"] = "replay"
        engine.on_bar(dt, o, h, l, c, v, spread=spread)
        replayed += 1

        if delay_ms > 0:
            time.sleep(delay_ms / 1000.0)

    engine.flush_state()
    return replayed


class UpstoxFuturesFeed:
    """Non-interactive Upstox 1m polling adapter feeding PaperEngine.on_bar()."""

    OHLC_URL = "https://api.upstox.com/v2/market-quote/ohlc"
    QUOTE_URL = "https://api.upstox.com/v2/market-quote/quotes"
    HEADERS = {
        "Accept": "application/json",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
    }

    def __init__(
        self,
        engine: PaperEngine,
        instrument_key: str,
        token: str | None,
        poll_seconds: float = 5.0,
    ) -> None:
        self.engine = engine
        self.instrument_key = instrument_key
        self.token = (token or "").strip()
        self.poll_seconds = max(1.0, float(poll_seconds))
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_bar_ts: str | None = None
        self._last_logged_post_close_key: str | None = None
        self._prev_quote_vol: float | None = None
        self._pending_bar_vol: float = 0.0
        self._session = requests.Session()
        self.poll_errors = 0
        self.last_error: str | None = None

    def _get_json(self, base_url: str, params: dict[str, str]) -> dict[str, Any]:
        headers = {**self.HEADERS, "Authorization": f"Bearer {self.token}"}
        resp = self._session.get(base_url, params=params, headers=headers, timeout=10)
        resp.raise_for_status()
        return resp.json()

    @staticmethod
    def _extract_key_payload(data: dict[str, Any], instrument_key: str) -> dict[str, Any]:
        if instrument_key in data:
            return data[instrument_key]
        encoded = instrument_key.replace("|", ":")
        if encoded in data:
            return data[encoded]
        for item in data.values():
            if isinstance(item, dict) and item.get("instrument_token") == instrument_key:
                return item
        return next(iter(data.values()), {})

    def _fetch_quote_meta(self) -> tuple[float, float, float]:
        spread = 0.5
        volume = 0.0
        last_price = 0.0
        try:
            payload = self._get_json(self.QUOTE_URL, {"instrument_key": self.instrument_key})
            q = self._extract_key_payload(payload.get("data") or {}, self.instrument_key)
            if isinstance(q, dict):
                volume = float(q.get("volume") or 0.0)
                last_price = float(q.get("last_price") or 0.0)
                depth = q.get("depth") or {}
                buys = depth.get("buy") or []
                sells = depth.get("sell") or []
                if buys and sells:
                    bid = float(buys[0].get("price") or 0.0)
                    ask = float(sells[0].get("price") or 0.0)
                    if bid > 0 and ask >= bid:
                        spread = round(ask - bid, 2)
        except Exception:
            pass
        return volume, spread, last_price

    def _parse_bar(
        self, payload: dict[str, Any]
    ) -> tuple[datetime, float, float, float, float, float, bool] | None:
        data = payload.get("data") or {}
        item = self._extract_key_payload(data, self.instrument_key)
        if not isinstance(item, dict):
            return None

        has_live_ohlc = isinstance(item.get("live_ohlc"), dict)
        block = item.get("live_ohlc") or item.get("ohlc") or {}
        ts_raw = block.get("ts") or item.get("last_trade_time")
        o = float(block.get("open") or 0.0)
        h = float(block.get("high") or 0.0)
        l = float(block.get("low") or 0.0)
        c = float(block.get("close") or item.get("last_price") or 0.0)
        v = float(block.get("volume") or 0.0)

        if c <= 0:
            return None

        if ts_raw:
            try:
                ts_val = int(ts_raw)
                if ts_val > 10_000_000_000:
                    ts_val /= 1000.0
                dt = datetime.fromtimestamp(ts_val, tz=IST)
            except (ValueError, TypeError):
                dt = _parse_ist_timestamp(str(ts_raw))
        else:
            dt = datetime.now(IST)

        return dt, o or c, max(h, c), min(l or c, c), c, v, has_live_ohlc

    def _sync_status(self, bar_mode: str | None = None) -> None:
        prev_mode = self.engine.feed_status.get("last_bar_mode")
        restored = bool(self.engine.feed_status.get("restored_from_state", False))
        self.engine.feed_status = {
            "instrument_key": self.instrument_key,
            "poll_seconds": self.poll_seconds,
            "poll_errors": self.poll_errors,
            "last_error": self.last_error,
            "last_bar_ts": self._last_bar_ts,
            "last_bar_mode": bar_mode if bar_mode is not None else prev_mode,
            "restored_from_state": restored,
        }

    def poll_once(self) -> None:
        if not self.token:
            with self.engine.lock:
                self.last_error = "Missing UPSTOX_PAPER_TOKEN / token"
                self._sync_status("no_token")
                self.engine.set_kill_switch("Missing UPSTOX_PAPER_TOKEN / token (observe-only)")
                self.engine.flush_state()
            return

        try:
            payload = self._get_json(
                self.OHLC_URL,
                {"instrument_key": self.instrument_key, "interval": "1d"},
            )
            parsed = self._parse_bar(payload)
            if parsed is None:
                raise ValueError("Empty OHLC payload from Upstox")

            dt, o, h, l, c, v, has_live_ohlc = parsed
            quote_vol, spread, quote_px = self._fetch_quote_meta()
            if quote_px > 0:
                c = quote_px

            if not has_live_ohlc:
                o, h, l = c, c, c

            now_ist = datetime.now(IST)
            bar_dt = now_ist.replace(second=0, microsecond=0)
            bar_key = bar_dt.strftime("%Y-%m-%dT%H:%M")
            is_post_close = now_ist.time() > self.engine._parse_hhmm(self.engine.cfg.square_off)

            if quote_vol <= 0 and v <= 0:
                self._last_bar_ts = bar_key
                if is_post_close and self._last_logged_post_close_key != bar_key:
                    self._last_logged_post_close_key = bar_key
                    self.engine.append_post_close_log({
                        "bar_key": bar_key,
                        "px": c,
                        "quote_vol": quote_vol,
                        "spread": spread,
                        "reason": "post_close_zero_volume",
                    })
                with self.engine.lock:
                    self.engine.rvol_sources["missing"] = self.engine.rvol_sources.get("missing", 0) + 1
                    self.engine.last_px = c
                    self.engine.last_tick_ts = now_ist.isoformat()
                    self.last_error = "Upstox quote volume == 0"
                    self._sync_status("post_close_observe" if is_post_close else "zero_vol_observe")
                    self.engine.set_kill_switch("Upstox futures volume == 0 (observe-only)")
                    self.engine.flush_state()
                return

            if v <= 0 and quote_vol > 0:
                if self._prev_quote_vol is None:
                    self._prev_quote_vol = quote_vol
                    self._last_bar_ts = bar_key
                    with self.engine.lock:
                        self.engine.last_px = c
                        self.engine.last_tick_ts = now_ist.isoformat()
                        self.last_error = None
                        self._sync_status("post_close_observe" if is_post_close else "baseline_tick")
                        self.engine.flush_state()
                    return
                delta = max(0.0, quote_vol - self._prev_quote_vol)
                self._prev_quote_vol = quote_vol
                self._pending_bar_vol += delta
                v = self._pending_bar_vol

            self.last_error = None
            if is_post_close and v <= 0:
                self._last_bar_ts = bar_key
                if self._last_logged_post_close_key != bar_key:
                    self._last_logged_post_close_key = bar_key
                    self.engine.append_post_close_log({
                        "bar_key": bar_key,
                        "open": o,
                        "high": h,
                        "low": l,
                        "close": c,
                        "quote_vol": quote_vol,
                        "spread": spread,
                        "reason": "post_close_flat_delta",
                    })
                with self.engine.lock:
                    self.engine.last_px = c
                    self.engine.last_tick_ts = now_ist.isoformat()
                    self._sync_status("post_close_observe")
                    self.engine.flush_state()
                return

            if bar_key != self._last_bar_ts and v > 0:
                self._last_bar_ts = bar_key
                self._pending_bar_vol = 0.0
                self._sync_status("live_bar")
                self.engine.on_bar(bar_dt, o, h, l, c, v, spread=spread)
            else:
                with self.engine.lock:
                    self._sync_status("post_close_observe" if is_post_close else "tick_update")
                    self.engine.last_px = c
                    self.engine.last_tick_ts = now_ist.isoformat()
                    self.engine.flush_state()
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else 0
            self.poll_errors += 1
            self.last_error = f"HTTP {status} on Upstox feed"
            with self.engine.lock:
                self._sync_status("http_error")
                if status in (401, 403):
                    self.engine.set_kill_switch("Upstox token expired/unauthorized (observe-only)")
                self.engine.flush_state()
        except Exception as exc:
            self.poll_errors += 1
            self.last_error = str(exc)[:180]
            with self.engine.lock:
                self._sync_status("poll_error")
                self.engine.flush_state()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run_loop, name="upstox-1m-feed", daemon=True)
        self._thread.start()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self.poll_once()
            self._stop_event.wait(self.poll_seconds)

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=3.0)


def start_dashboard(engine: PaperEngine, port: int, html_path: Path) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path == "/api/state":
                if engine.state_path.exists():
                    data = engine.state_path.read_bytes()
                else:
                    data = json.dumps(build_dashboard_state(engine, {})).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return
            html = html_path.read_bytes() if html_path.exists() else b"<h1>Dashboard missing</h1>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    load_dotenv_if_present(repo_root / ".env")

    env_fut_key = (os.getenv("UPSTOX_FUT_KEY") or DEFAULT_FUT_KEY).strip()

    ap = argparse.ArgumentParser()
    ap.add_argument("--fut-csv", type=Path, required=True)
    ap.add_argument("--fut-key", default=env_fut_key)
    ap.add_argument("--poll-seconds", type=float, default=5.0)
    ap.add_argument("--out-dir", type=Path, default=Path("sr_strategy/runs/paper_phase1"))
    ap.add_argument("--qty", type=int, default=65)
    ap.add_argument("--stop-pts", type=float, default=25.0)
    ap.add_argument("--target-pts", type=float, default=70.0)
    ap.add_argument("--trail-activation-pts", type=float, default=40.0)
    ap.add_argument("--trail-offset-pts", type=float, default=15.0)
    ap.add_argument("--buf-pts", type=float, default=8.0)
    ap.add_argument("--min-rvol", type=float, default=1.0)
    ap.add_argument("--max-trades-per-zone", type=int, default=2)
    ap.add_argument("--daily-trades-cap", type=int, default=5)
    ap.add_argument("--daily-loss-cap-pct", type=float, default=1.5)
    ap.add_argument("--capital-inr", type=float, default=250000.0)
    ap.add_argument("--cooldown-minutes", type=int, default=10)
    ap.add_argument("--max-spread-pts", type=float, default=3.0)
    ap.add_argument("--min-sr-band-pts", type=float, default=20.0)
    ap.add_argument("--entry-cutoff", default="15:00")
    ap.add_argument("--hard-entry-cutoff", dest="hard_entry_cutoff", default="09:45")
    ap.add_argument("--square-off", default="15:14")
    ap.add_argument("--dashboard-port", type=int, default=8765)
    ap.add_argument("--non-interactive", action="store_true")
    ap.add_argument("--no-restore-state", action="store_true")
    ap.add_argument("--replay-csv", type=Path, default=None)
    ap.add_argument("--replay-seed-bars", type=int, default=0)
    ap.add_argument("--replay-spread", type=float, default=1.0)
    ap.add_argument("--replay-delay-ms", type=float, default=0.0)
    ap.add_argument("--no-dashboard", action="store_true")
    ap.add_argument("--replay-freeze-sr", action="store_true")
    args = ap.parse_args()

    replay_path = args.replay_csv or (args.fut_csv if args.replay_seed_bars > 0 else None)

    cfg = EngineConfig(
        fut_csv=args.fut_csv,
        out_dir=args.out_dir,
        fut_key=args.fut_key,
        poll_seconds=args.poll_seconds,
        qty=args.qty,
        stop_pts=args.stop_pts,
        target_pts=args.target_pts,
        trail_activation_pts=args.trail_activation_pts,
        trail_offset_pts=args.trail_offset_pts,
        buf_pts=args.buf_pts,
        min_rvol=args.min_rvol,
        max_trades_per_zone=args.max_trades_per_zone,
        daily_trades_cap=args.daily_trades_cap,
        daily_loss_cap_pct=args.daily_loss_cap_pct,
        capital_inr=args.capital_inr,
        cooldown_minutes=args.cooldown_minutes,
        max_spread_pts=args.max_spread_pts,
        min_sr_band_pts=args.min_sr_band_pts,
        entry_cutoff=args.entry_cutoff,
        hard_entry_cutoff=args.hard_entry_cutoff,
        square_off=args.square_off,
        dashboard_port=args.dashboard_port,
        non_interactive=args.non_interactive,
        restore_same_day_state=not args.no_restore_state,
        replay_csv=replay_path,
        replay_seed_bars=args.replay_seed_bars,
        replay_spread=args.replay_spread,
        replay_delay_ms=args.replay_delay_ms,
        no_dashboard=args.no_dashboard,
        freeze_sr_on_seed=args.replay_freeze_sr,
    )

    engine = PaperEngine(cfg)
    server: ThreadingHTTPServer | None = None
    if not cfg.no_dashboard:
        html_path = Path(__file__).resolve().parent / "dashboard.html"
        server = start_dashboard(engine, cfg.dashboard_port, html_path)

    if replay_path is not None:
        replayed = run_csv_replay(
            engine=engine,
            csv_path=replay_path,
            seed_bars=cfg.replay_seed_bars,
            spread=cfg.replay_spread,
            delay_ms=cfg.replay_delay_ms,
        )
        print(
            f"[REPLAY] bars={replayed} seed_bars={cfg.replay_seed_bars} "
            f"trades={len(engine.closed_trades)} pnl={engine.realized_pnl_inr} "
            f"locked_zones={sorted(engine.locked_zones)}"
        )
        if server is not None:
            server.shutdown()
        return

    token = (
        os.getenv("UPSTOX_PAPER_TOKEN")
        or os.getenv("UPSTOX_LIVE_ACCESS_TOKEN")
        or os.getenv("UPSTOX_ACCESS_TOKEN")
    )
    feed = UpstoxFuturesFeed(
        engine=engine,
        instrument_key=cfg.fut_key,
        token=token,
        poll_seconds=cfg.poll_seconds,
    )
    feed.start()

    print(
        f"[PAPER] Dashboard=http://127.0.0.1:{cfg.dashboard_port} | "
        f"fut_key={cfg.fut_key} | mode={engine.mode} | "
        f"restored={engine.feed_status.get('restored_from_state')}"
    )

    try:
        while True:
            time.sleep(2.0)
    except KeyboardInterrupt:
        feed.stop()
        if server is not None:
            server.shutdown()


if __name__ == "__main__":
    main()