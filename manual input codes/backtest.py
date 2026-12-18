from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import json
import math
import os
import random
import statistics
import time as pytime
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote
from urllib.request import Request, urlopen

try:
    import pandas as pd  # type: ignore
except ImportError:  # pragma: no cover
    pd = None

UPSTOX_V3_BASE = "https://api.upstox.com/v3/historical-candle"
DEFAULT_SPOT_KEY = "NSE_INDEX|Nifty 50"
DEFAULT_ENV_PATH = r"C:\Users\sanja\.gemini\antigravity\scratch\auto-opt-ind\.env"


@dataclass
class Bar:
    timestamp: datetime
    spot_open: float
    spot_high: float
    spot_low: float
    spot_close: float
    ce_open: float
    ce_high: float
    ce_low: float
    ce_close: float
    pe_open: float
    pe_high: float
    pe_low: float
    pe_close: float


@dataclass
class CostModel2026:
    lot_size: int = 65
    brokerage_per_order: float = 20.0
    slippage_bps: float = 15.0
    min_tick_slippage: float = 0.25
    stt_sell_rate: float = 0.0015          # 0.15% on option sell value (from Apr 1, 2026)
    exchange_txn_rate: float = 0.0003553   # NSE options transaction charge rate
    sebi_rate: float = 0.000001            # Rs 10 per crore
    stamp_buy_rate: float = 0.00003        # 0.003% on buy value
    gst_rate: float = 0.18                 # 18% GST on brokerage + exchange + SEBI

    def scaled_stress_copy(self, multiplier: float = 2.0) -> "CostModel2026":
        return CostModel2026(
            lot_size=self.lot_size,
            brokerage_per_order=self.brokerage_per_order,
            slippage_bps=self.slippage_bps * multiplier,
            min_tick_slippage=round(self.min_tick_slippage * multiplier, 4),
            stt_sell_rate=self.stt_sell_rate,
            exchange_txn_rate=self.exchange_txn_rate,
            sebi_rate=self.sebi_rate,
            stamp_buy_rate=self.stamp_buy_rate,
            gst_rate=self.gst_rate,
        )

    def slippage_per_unit(self, price: float) -> float:
        return max(price * (self.slippage_bps / 10_000.0), self.min_tick_slippage)

    def entry_fill_price(self, raw_buy: float) -> Tuple[float, float]:
        slip_unit = self.slippage_per_unit(raw_buy)
        return raw_buy + slip_unit, slip_unit

    def exit_fill_price(self, raw_sell: float) -> Tuple[float, float]:
        slip_unit = self.slippage_per_unit(raw_sell)
        fill_sell = max(0.05, raw_sell - slip_unit)
        actual_slip_unit = max(0.0, raw_sell - fill_sell)
        return fill_sell, actual_slip_unit

    def compute_round_trip_breakdown(
        self,
        raw_buy: float,
        fill_buy: float,
        entry_slip_unit: float,
        raw_sell: float,
        fill_sell: float,
        exit_slip_unit: float,
        lots: int,
    ) -> Tuple[float, float, float, float, float]:
        qty = lots * self.lot_size
        gross_pnl = (raw_sell - raw_buy) * qty
        slippage_cost = (entry_slip_unit + exit_slip_unit) * qty

        buy_val = fill_buy * qty
        sell_val = fill_sell * qty
        turnover = buy_val + sell_val

        brokerage = self.brokerage_per_order * 2.0
        stt = sell_val * self.stt_sell_rate
        exch_txn = turnover * self.exchange_txn_rate
        sebi = turnover * self.sebi_rate
        stamp = buy_val * self.stamp_buy_rate
        gst = (brokerage + exch_txn + sebi) * self.gst_rate

        statutory_brokerage_fees = brokerage + stt + exch_txn + sebi + stamp + gst
        total_friction = slippage_cost + statutory_brokerage_fees
        net_pnl = gross_pnl - total_friction
        return gross_pnl, slippage_cost, statutory_brokerage_fees, total_friction, net_pnl


@dataclass
class OpenPosition:
    leg: str
    entry_time: datetime
    raw_entry_price: float
    fill_entry_price: float
    entry_slip_unit: float
    lots: int
    one_r_points: float
    stop_price: float
    target_price: float
    peak_price: float
    trailing_activated: bool = False


@dataclass
class TradeRecord:
    leg: str
    day: str
    entry_time: datetime
    exit_time: datetime
    raw_entry: float
    fill_entry: float
    raw_exit: float
    fill_exit: float
    lots: int
    gross_pnl: float
    slippage_cost: float
    statutory_fees: float
    total_friction: float
    net_pnl: float
    exit_reason: str


@dataclass
class DrawdownCircuitBreaker:
    max_risk_per_trade_pct: float = 0.015   # 1.5% risk cap per trade (1%–2% range)
    daily_loss_limit_pct: float = 0.025     # Stop trading for the day if daily MTM loss >= 2.5%
    leg_max_drawdown_pct: float = 0.15      # Halt a leg if its peak-to-trough DD >= 15%
    portfolio_max_dd_pct: float = 0.18      # Halt all trading if portfolio DD >= 18%
    max_trades_per_leg_per_day: int = 2
    sizing_mode: str = "compounding"        # "compounding" or "fixed"
    fixed_lots: Optional[int] = None

    def calculate_lots(
        self,
        live_equity: float,
        initial_capital: float,
        entry_fill: float,
        stop_fill: float,
        lot_size: int,
    ) -> int:
        if self.sizing_mode == "fixed" and self.fixed_lots is not None:
            return max(0, int(self.fixed_lots))

        sizing_base = live_equity if self.sizing_mode == "compounding" else initial_capital
        risk_per_unit = entry_fill - stop_fill
        if risk_per_unit <= 0.05 or sizing_base <= 0:
            return 0
        max_risk_rupees = sizing_base * self.max_risk_per_trade_pct
        risk_per_lot = risk_per_unit * lot_size
        return max(0, math.floor(max_risk_rupees / risk_per_lot))


class BaseOptionLegStrategy:
    leg_name: str = "BASE"

    def __init__(
        self,
        fast_ema_period: int = 8,
        slow_ema_period: int = 21,
        sl_points: float = 18.0,
        rr_ratio: float = 3.0,
        trail_trigger_r: float = 1.5,
        trail_lock_r: float = 0.75,
        trail_step_r: float = 0.75,
        entry_start: time = time(9, 30),
        entry_end: time = time(14, 45),
        square_off_time: time = time(15, 15),
    ) -> None:
        self.fast_ema_period = fast_ema_period
        self.slow_ema_period = slow_ema_period
        self.sl_points = sl_points
        self.rr_ratio = rr_ratio
        self.trail_trigger_r = trail_trigger_r
        self.trail_lock_r = trail_lock_r
        self.trail_step_r = trail_step_r
        self.entry_start = entry_start
        self.entry_end = entry_end
        self.square_off_time = square_off_time

        self._fast_ema: Optional[float] = None
        self._slow_ema: Optional[float] = None
        self._prev_spot_close: Optional[float] = None

    def reset_session_state(self) -> None:
        pass

    def update_indicators(
        self, spot_close: float
    ) -> Tuple[Optional[float], Optional[float], Optional[float]]:
        prev_close = self._prev_spot_close
        if self._fast_ema is None:
            self._fast_ema = spot_close
            self._slow_ema = spot_close
        else:
            k_fast = 2.0 / (self.fast_ema_period + 1.0)
            k_slow = 2.0 / (self.slow_ema_period + 1.0)
            self._fast_ema = (spot_close * k_fast) + (self._fast_ema * (1.0 - k_fast))
            self._slow_ema = (spot_close * k_slow) + (self._slow_ema * (1.0 - k_slow))
        self._prev_spot_close = spot_close
        return self._fast_ema, self._slow_ema, prev_close

    def _option_ohlc(self, bar: Bar) -> Tuple[float, float, float, float]:
        if self.leg_name == "CE":
            return bar.ce_open, bar.ce_high, bar.ce_low, bar.ce_close
        return bar.pe_open, bar.pe_high, bar.pe_low, bar.pe_close

    def should_enter(
        self,
        bar: Bar,
        fast_ema: float,
        slow_ema: float,
        prev_spot_close: Optional[float],
    ) -> bool:
        raise NotImplementedError

    def manage_position(
        self,
        pos: OpenPosition,
        bar: Bar,
        cost_model: CostModel2026,
    ) -> Optional[TradeRecord]:
        _, opt_high, opt_low, opt_close = self._option_ohlc(bar)
        t = bar.timestamp.time()

        if opt_high > pos.peak_price:
            pos.peak_price = opt_high

        unrealized_peak_gain = pos.peak_price - pos.fill_entry_price
        trigger_threshold = self.trail_trigger_r * pos.one_r_points

        if unrealized_peak_gain >= trigger_threshold:
            pos.trailing_activated = True
            min_locked_stop = pos.fill_entry_price + (self.trail_lock_r * pos.one_r_points)
            dynamic_trail_stop = pos.peak_price - (self.trail_step_r * pos.one_r_points)
            candidate_stop = max(min_locked_stop, dynamic_trail_stop)
            if candidate_stop > pos.stop_price:
                pos.stop_price = candidate_stop

        exit_raw_price: Optional[float] = None
        exit_reason: Optional[str] = None

        if opt_low <= pos.stop_price:
            exit_raw_price = pos.stop_price
            exit_reason = "TRAILING_SL_1.5R+" if pos.trailing_activated else "INITIAL_SL"
        elif opt_high >= pos.target_price:
            exit_raw_price = pos.target_price
            exit_reason = "TARGET"
        elif t >= self.square_off_time:
            exit_raw_price = opt_close
            exit_reason = "TIME_SQUAREOFF"

        if exit_raw_price is None or exit_reason is None:
            return None

        fill_exit, exit_slip_unit = cost_model.exit_fill_price(exit_raw_price)
        gross_pnl, slippage_cost, statutory_fees, total_friction, net_pnl = (
            cost_model.compute_round_trip_breakdown(
                raw_buy=pos.raw_entry_price,
                fill_buy=pos.fill_entry_price,
                entry_slip_unit=pos.entry_slip_unit,
                raw_sell=exit_raw_price,
                fill_sell=fill_exit,
                exit_slip_unit=exit_slip_unit,
                lots=pos.lots,
            )
        )
        return TradeRecord(
            leg=self.leg_name,
            day=bar.timestamp.strftime("%Y-%m-%d"),
            entry_time=pos.entry_time,
            exit_time=bar.timestamp,
            raw_entry=pos.raw_entry_price,
            fill_entry=pos.fill_entry_price,
            raw_exit=exit_raw_price,
            fill_exit=fill_exit,
            lots=pos.lots,
            gross_pnl=gross_pnl,
            slippage_cost=slippage_cost,
            statutory_fees=statutory_fees,
            total_friction=total_friction,
            net_pnl=net_pnl,
            exit_reason=exit_reason,
        )


class BullishCEStrategy(BaseOptionLegStrategy):
    leg_name = "CE"

    def should_enter(
        self,
        bar: Bar,
        fast_ema: float,
        slow_ema: float,
        prev_spot_close: Optional[float],
    ) -> bool:
        if prev_spot_close is None:
            return False
        bullish_trend = (fast_ema > slow_ema) and (bar.spot_close > fast_ema)
        bullish_impulse = (bar.spot_close - bar.spot_open) >= 6.0 and (bar.spot_close > prev_spot_close)
        return bullish_trend and bullish_impulse


class BearishPEStrategy(BaseOptionLegStrategy):
    leg_name = "PE"

    def should_enter(
        self,
        bar: Bar,
        fast_ema: float,
        slow_ema: float,
        prev_spot_close: Optional[float],
    ) -> bool:
        if prev_spot_close is None:
            return False
        bearish_trend = (fast_ema < slow_ema) and (bar.spot_close < fast_ema)
        bearish_impulse = (bar.spot_open - bar.spot_close) >= 6.0 and (bar.spot_close < prev_spot_close)
        return bearish_trend and bearish_impulse


@dataclass
class BacktestOutput:
    name: str
    initial_capital: float
    final_equity: float
    gross_profit: float
    total_slippage_cost: float
    total_statutory_fees: float
    total_friction: float
    net_profit: float
    total_trades: int
    trailing_exits: int
    win_rate_pct: float
    profit_factor: float
    expectancy_per_trade: float
    max_drawdown_rs: float
    max_drawdown_pct: float
    sharpe_ratio: float
    calmar_ratio: float
    daily_pnl: Dict[str, float]
    trades: List[TradeRecord]


def run_backtest(
    name: str,
    bars: List[Bar],
    strategies: List[BaseOptionLegStrategy],
    cost_model: CostModel2026,
    breaker: DrawdownCircuitBreaker,
    initial_capital: float = 500_000.0,
) -> BacktestOutput:
    equity = initial_capital
    peak_equity = initial_capital
    leg_peak_equity: Dict[str, float] = {s.leg_name: initial_capital for s in strategies}
    leg_realized_pnl: Dict[str, float] = {s.leg_name: 0.0 for s in strategies}
    leg_halted: Dict[str, bool] = {s.leg_name: False for s in strategies}

    current_day: Optional[str] = None
    day_start_equity = initial_capital
    day_halted = False
    leg_trades_today: Dict[str, int] = {}
    daily_pnl: Dict[str, float] = {}

    open_positions: Dict[str, Optional[OpenPosition]] = {s.leg_name: None for s in strategies}
    pending_entry_leg: Optional[str] = None
    trades: List[TradeRecord] = []

    strat_map = {s.leg_name: s for s in strategies}

    for bar in bars:
        day_str = bar.timestamp.strftime("%Y-%m-%d")
        if day_str != current_day:
            current_day = day_str
            day_start_equity = equity
            day_halted = False
            leg_trades_today = {s.leg_name: 0 for s in strategies}
            daily_pnl.setdefault(day_str, 0.0)
            for s in strategies:
                s.reset_session_state()

        if pending_entry_leg is not None:
            strat = strat_map[pending_entry_leg]
            pending_entry_leg = None
            t = bar.timestamp.time()
            can_open = (
                not day_halted
                and not leg_halted[strat.leg_name]
                and open_positions[strat.leg_name] is None
                and leg_trades_today[strat.leg_name] < breaker.max_trades_per_leg_per_day
                and strat.entry_start <= t <= strat.entry_end
            )
            if can_open:
                raw_entry = bar.ce_open if strat.leg_name == "CE" else bar.pe_open
                fill_entry, entry_slip_unit = cost_model.entry_fill_price(raw_entry)
                stop_raw = max(0.05, raw_entry - strat.sl_points)
                fill_stop, _ = cost_model.exit_fill_price(stop_raw)
                one_r_points = max(0.25, fill_entry - fill_stop)

                lots = breaker.calculate_lots(
                    live_equity=equity,
                    initial_capital=initial_capital,
                    entry_fill=fill_entry,
                    stop_fill=fill_stop,
                    lot_size=cost_model.lot_size,
                )
                if lots >= 1:
                    target_raw = raw_entry + (one_r_points * strat.rr_ratio)
                    open_positions[strat.leg_name] = OpenPosition(
                        leg=strat.leg_name,
                        entry_time=bar.timestamp,
                        raw_entry_price=raw_entry,
                        fill_entry_price=fill_entry,
                        entry_slip_unit=entry_slip_unit,
                        lots=lots,
                        one_r_points=one_r_points,
                        stop_price=stop_raw,
                        target_price=target_raw,
                        peak_price=fill_entry,
                    )
                    leg_trades_today[strat.leg_name] += 1

        for s in strategies:
            pos = open_positions[s.leg_name]
            if pos is not None:
                closed = s.manage_position(pos, bar, cost_model)
                if closed is not None:
                    open_positions[s.leg_name] = None
                    trades.append(closed)
                    equity += closed.net_pnl
                    daily_pnl[day_str] += closed.net_pnl
                    leg_realized_pnl[s.leg_name] += closed.net_pnl

                    if equity > peak_equity:
                        peak_equity = equity
                    leg_eq = initial_capital + leg_realized_pnl[s.leg_name]
                    if leg_eq > leg_peak_equity[s.leg_name]:
                        leg_peak_equity[s.leg_name] = leg_eq

                    leg_dd_pct = (leg_peak_equity[s.leg_name] - leg_eq) / leg_peak_equity[s.leg_name]
                    if leg_dd_pct >= breaker.leg_max_drawdown_pct:
                        leg_halted[s.leg_name] = True

                    port_dd_pct = (peak_equity - equity) / peak_equity
                    if port_dd_pct >= breaker.portfolio_max_dd_pct:
                        day_halted = True
                        for k in leg_halted:
                            leg_halted[k] = True

                    daily_dd_pct = (day_start_equity - equity) / day_start_equity
                    if daily_dd_pct >= breaker.daily_loss_limit_pct:
                        day_halted = True

        for s in strategies:
            fast_ema, slow_ema, prev_close = s.update_indicators(bar.spot_close)
            if (
                fast_ema is not None
                and slow_ema is not None
                and not day_halted
                and not leg_halted[s.leg_name]
                and open_positions[s.leg_name] is None
                and leg_trades_today[s.leg_name] < breaker.max_trades_per_leg_per_day
                and pending_entry_leg is None
            ):
                if s.should_enter(bar, fast_ema, slow_ema, prev_close):
                    pending_entry_leg = s.leg_name

    gross_profit = sum(tr.gross_pnl for tr in trades)
    total_slippage_cost = sum(tr.slippage_cost for tr in trades)
    total_statutory_fees = sum(tr.statutory_fees for tr in trades)
    total_friction = sum(tr.total_friction for tr in trades)
    net_profit = equity - initial_capital
    trailing_exits = sum(1 for tr in trades if tr.exit_reason == "TRAILING_SL_1.5R+")

    wins = [tr.net_pnl for tr in trades if tr.net_pnl > 0]
    losses = [tr.net_pnl for tr in trades if tr.net_pnl < 0]
    gross_wins = sum(wins)
    gross_losses = abs(sum(losses))
    profit_factor = (
        (gross_wins / gross_losses)
        if gross_losses > 0
        else (math.inf if gross_wins > 0 else 0.0)
    )
    win_rate_pct = (len(wins) / len(trades) * 100.0) if trades else 0.0
    expectancy = statistics.mean([tr.net_pnl for tr in trades]) if trades else 0.0

    ordered_days = sorted(daily_pnl.keys())
    curve = [initial_capital]
    for d in ordered_days:
        curve.append(curve[-1] + daily_pnl[d])

    running_max = curve[0]
    max_dd_rs = 0.0
    max_dd_pct = 0.0
    for val in curve:
        if val > running_max:
            running_max = val
        dd_rs = running_max - val
        dd_pct = (dd_rs / running_max * 100.0) if running_max > 0 else 0.0
        if dd_rs > max_dd_rs:
            max_dd_rs = dd_rs
        if dd_pct > max_dd_pct:
            max_dd_pct = dd_pct

    daily_returns = [
        daily_pnl[d] / max(1.0, curve[idx])
        for idx, d in enumerate(ordered_days)
    ]
    sharpe = 0.0
    if len(daily_returns) > 1:
        sd = statistics.stdev(daily_returns)
        if sd > 0:
            sharpe = (statistics.mean(daily_returns) / sd) * math.sqrt(252.0)

    n_days = max(1, len(ordered_days))
    cagr = ((max(1.0, equity) / initial_capital) ** (252.0 / n_days)) - 1.0
    calmar = ((cagr * 100.0) / max_dd_pct) if max_dd_pct > 0 else 0.0

    return BacktestOutput(
        name=name,
        initial_capital=initial_capital,
        final_equity=equity,
        gross_profit=gross_profit,
        total_slippage_cost=total_slippage_cost,
        total_statutory_fees=total_statutory_fees,
        total_friction=total_friction,
        net_profit=net_profit,
        total_trades=len(trades),
        trailing_exits=trailing_exits,
        win_rate_pct=win_rate_pct,
        profit_factor=profit_factor,
        expectancy_per_trade=expectancy,
        max_drawdown_rs=max_dd_rs,
        max_drawdown_pct=max_dd_pct,
        sharpe_ratio=sharpe,
        calmar_ratio=calmar,
        daily_pnl=daily_pnl,
        trades=trades,
    )


def _parse_ts(val: str) -> datetime:
    cleaned = val.strip().replace("Z", "+00:00")
    for fmt in ("%Y-%m-%d %H:%M:%S%z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%d-%m-%Y %H:%M:%S"):
        try:
            dt = datetime.strptime(cleaned, fmt)
            return dt.replace(tzinfo=None) if dt.tzinfo else dt
        except ValueError:
            continue
    return datetime.fromisoformat(cleaned).replace(tzinfo=None)


def _rows_to_bars(rows: List[Dict[str, object]]) -> List[Bar]:
    req_cols = [
        "spot_open", "spot_high", "spot_low", "spot_close",
        "ce_open", "ce_high", "ce_low", "ce_close",
        "pe_open", "pe_high", "pe_low", "pe_close",
    ]
    bars: List[Bar] = []
    for r in rows:
        ts_raw = r["timestamp"]
        ts = ts_raw if isinstance(ts_raw, datetime) else _parse_ts(str(ts_raw))
        bars.append(
            Bar(
                timestamp=ts,
                **{col: float(r[col]) for col in req_cols},  # type: ignore[arg-type]
            )
        )
    bars.sort(key=lambda b: b.timestamp)
    return bars


def load_bars_from_file(filepath: str) -> List[Bar]:
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"Data file not found: {filepath}")

    ext = os.path.splitext(filepath)[1].lower()
    if ext == ".parquet":
        if pd is None:
            raise ImportError("pandas (with pyarrow/fastparquet) is required to read .parquet files.")
        df = pd.read_parquet(filepath)
        df.columns = [str(c).strip().lower() for c in df.columns]
        inst_col = "option_type" if "option_type" in df.columns else ("instrument" if "instrument" in df.columns else None)
        if inst_col:
            pivot_map: Dict[datetime, Dict[str, float]] = {}
            for _, row in df.iterrows():
                ts = _parse_ts(str(row["timestamp"]))
                slot = pivot_map.setdefault(ts, {})
                inst = str(row[inst_col]).strip().upper()
                prefix = "spot" if "SPOT" in inst or "NIFTY" in inst else ("ce" if "CE" in inst else "pe")
                for ohlc in ("open", "high", "low", "close"):
                    slot[f"{prefix}_{ohlc}"] = float(row[ohlc])
            complete_rows = [{"timestamp": ts, **slot} for ts, slot in pivot_map.items() if len(slot) == 12]
            return _rows_to_bars(complete_rows)
        return _rows_to_bars(df.to_dict(orient="records"))

    if ext == ".csv":
        if pd is not None:
            df = pd.read_csv(filepath)
            df.columns = [str(c).strip().lower() for c in df.columns]
            inst_col = "option_type" if "option_type" in df.columns else ("instrument" if "instrument" in df.columns else None)
            if inst_col:
                pivot_map = {}
                for _, row in df.iterrows():
                    ts = _parse_ts(str(row["timestamp"]))
                    slot = pivot_map.setdefault(ts, {})
                    inst = str(row[inst_col]).strip().upper()
                    prefix = "spot" if "SPOT" in inst or "NIFTY" in inst else ("ce" if "CE" in inst else "pe")
                    for ohlc in ("open", "high", "low", "close"):
                        slot[f"{prefix}_{ohlc}"] = float(row[ohlc])
                complete_rows = [{"timestamp": ts, **slot} for ts, slot in pivot_map.items() if len(slot) == 12]
                return _rows_to_bars(complete_rows)
            return _rows_to_bars(df.to_dict(orient="records"))

        with open(filepath, mode="r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            rows = [{k.strip().lower(): v for k, v in r.items() if k} for r in reader]
        return _rows_to_bars(rows)

    raise ValueError(f"Unsupported file extension '{ext}'. Use .csv or .parquet.")


def filter_bars_by_date(
    bars: List[Bar],
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> List[Bar]:
    start_dt = datetime.strptime(start_date, "%Y-%m-%d").date() if start_date else None
    end_dt = datetime.strptime(end_date, "%Y-%m-%d").date() if end_date else None
    return [
        b
        for b in bars
        if (start_dt is None or b.timestamp.date() >= start_dt)
        and (end_dt is None or b.timestamp.date() <= end_dt)
    ]


def export_trades_csv(trades: List[TradeRecord], filepath: str, regime_label: str = "") -> None:
    os.makedirs(os.path.dirname(filepath) or ".", exist_ok=True)
    fieldnames = [
        "regime", "leg", "day", "entry_time", "exit_time",
        "raw_entry", "fill_entry", "raw_exit", "fill_exit", "lots",
        "gross_pnl", "slippage_cost", "statutory_fees", "total_friction",
        "net_pnl", "exit_reason",
    ]
    with open(filepath, mode="w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for tr in trades:
            writer.writerow(
                {
                    "regime": regime_label,
                    "leg": tr.leg,
                    "day": tr.day,
                    "entry_time": tr.entry_time.isoformat(sep=" "),
                    "exit_time": tr.exit_time.isoformat(sep=" "),
                    "raw_entry": round(tr.raw_entry, 2),
                    "fill_entry": round(tr.fill_entry, 2),
                    "raw_exit": round(tr.raw_exit, 2),
                    "fill_exit": round(tr.fill_exit, 2),
                    "lots": tr.lots,
                    "gross_pnl": round(tr.gross_pnl, 2),
                    "slippage_cost": round(tr.slippage_cost, 2),
                    "statutory_fees": round(tr.statutory_fees, 2),
                    "total_friction": round(tr.total_friction, 2),
                    "net_pnl": round(tr.net_pnl, 2),
                    "exit_reason": tr.exit_reason,
                }
            )


def load_env_file(env_path: str) -> None:
    if not env_path or not os.path.exists(env_path):
        return
    with open(env_path, mode="r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            os.environ.setdefault(key, val)


def _parse_upstox_ts(raw_ts: str) -> datetime:
    dt = datetime.fromisoformat(raw_ts)
    return dt.replace(tzinfo=None) if dt.tzinfo else dt


def fetch_upstox_v3_candles(
    instrument_key: str,
    from_date: date,
    to_date: date,
    access_token: str,
    unit: str = "minutes",
    interval: int = 5,
    chunk_days: int = 28,
    pause_sec: float = 0.15,
) -> Dict[datetime, Dict[str, float]]:
    if not access_token:
        raise ValueError("Missing UPSTOX_ACCESS_TOKEN in environment or .env file.")
    if to_date < from_date:
        raise ValueError("to_date must be >= from_date.")

    encoded_key = quote(instrument_key, safe="")
    candles_by_ts: Dict[datetime, Dict[str, float]] = {}

    cur_start = from_date
    while cur_start <= to_date:
        cur_end = min(to_date, cur_start + timedelta(days=chunk_days - 1))
        url = (
            f"{UPSTOX_V3_BASE}/{encoded_key}/{unit}/{interval}/"
            f"{cur_end.isoformat()}/{cur_start.isoformat()}"
        )
        req = Request(
            url,
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {access_token}",
            },
        )
        with urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8"))

        if payload.get("status") != "success":
            raise RuntimeError(
                f"Upstox API error for {instrument_key} ({cur_start}..{cur_end}): {payload}"
            )

        raw_candles = payload.get("data", {}).get("candles", [])
        for item in raw_candles:
            if len(item) < 5:
                continue
            ts = _parse_upstox_ts(str(item[0]))
            candles_by_ts[ts] = {
                "open": float(item[1]),
                "high": float(item[2]),
                "low": float(item[3]),
                "close": float(item[4]),
            }

        cur_start = cur_end + timedelta(days=1)
        if cur_start <= to_date and pause_sec > 0:
            pytime.sleep(pause_sec)

    return candles_by_ts


def build_aligned_bars_from_upstox(
    spot_key: str,
    ce_key: str,
    pe_key: str,
    from_date: date,
    to_date: date,
    access_token: str,
    interval: int = 5,
    require_all_legs: bool = True,
) -> List[Bar]:
    spot_map = fetch_upstox_v3_candles(
        instrument_key=spot_key,
        from_date=from_date,
        to_date=to_date,
        access_token=access_token,
        unit="minutes",
        interval=interval,
    )
    ce_map = fetch_upstox_v3_candles(
        instrument_key=ce_key,
        from_date=from_date,
        to_date=to_date,
        access_token=access_token,
        unit="minutes",
        interval=interval,
    )
    pe_map = fetch_upstox_v3_candles(
        instrument_key=pe_key,
        from_date=from_date,
        to_date=to_date,
        access_token=access_token,
        unit="minutes",
        interval=interval,
    )

    common_ts = sorted(
        set(spot_map.keys())
        & (set(ce_map.keys()) if require_all_legs else set(spot_map.keys()))
        & (set(pe_map.keys()) if require_all_legs else set(spot_map.keys()))
    )

    bars: List[Bar] = []
    for ts in common_ts:
        sp = spot_map[ts]
        ce = ce_map.get(ts, sp)
        pe = pe_map.get(ts, sp)
        bars.append(
            Bar(
                timestamp=ts,
                spot_open=sp["open"],
                spot_high=sp["high"],
                spot_low=sp["low"],
                spot_close=sp["close"],
                ce_open=ce["open"],
                ce_high=ce["high"],
                ce_low=ce["low"],
                ce_close=ce["close"],
                pe_open=pe["open"],
                pe_high=pe["high"],
                pe_low=pe["low"],
                pe_close=pe["close"],
            )
        )
    return bars


def pearson_corr(xs: List[float], ys: List[float]) -> float:
    if len(xs) < 2 or len(xs) != len(ys):
        return 0.0
    mx = statistics.mean(xs)
    my = statistics.mean(ys)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den_x = math.sqrt(sum((x - mx) ** 2 for x in xs))
    den_y = math.sqrt(sum((y - my) ** 2 for y in ys))
    if den_x == 0 or den_y == 0:
        return 0.0
    return num / (den_x * den_y)


def print_comparison_report(
    scenario_title: str,
    ce_out: BacktestOutput,
    pe_out: BacktestOutput,
    comb_out: BacktestOutput,
) -> None:
    rows = [ce_out, pe_out, comb_out]
    print("\n" + "=" * 96)
    print(f"{scenario_title} — CE vs PE vs COMBINED")
    print("=" * 96)
    print(f"{'Metric':<32} {ce_out.name:>18} {pe_out.name:>18} {comb_out.name:>18}")
    print("-" * 96)

    def fmt_pf(pf: float) -> str:
        return "INF" if math.isinf(pf) else f"{pf:.2f}"

    metrics_spec = [
        ("Gross P&L (Rs)", [f"{r.gross_profit:,.2f}" for r in rows]),
        ("Slippage Cost (Rs)", [f"-{r.total_slippage_cost:,.2f}" for r in rows]),
        ("Statutory + Brok. Fees (Rs)", [f"-{r.total_statutory_fees:,.2f}" for r in rows]),
        ("Total Friction (Rs)", [f"-{r.total_friction:,.2f}" for r in rows]),
        ("Net Profit (Rs)", [f"{r.net_profit:,.2f}" for r in rows]),
        ("Final Equity (Rs)", [f"{r.final_equity:,.2f}" for r in rows]),
        ("Total Trades", [f"{r.total_trades}" for r in rows]),
        ("1.5R+ Trailing Exits", [f"{r.trailing_exits}" for r in rows]),
        ("Win Rate (%)", [f"{r.win_rate_pct:.2f}%" for r in rows]),
        ("Profit Factor", [fmt_pf(r.profit_factor) for r in rows]),
        ("Expectancy / Trade (Rs)", [f"{r.expectancy_per_trade:,.2f}" for r in rows]),
        ("Max Drawdown (Rs)", [f"{r.max_drawdown_rs:,.2f}" for r in rows]),
        ("Max Drawdown (%)", [f"{r.max_drawdown_pct:.2f}%" for r in rows]),
        ("Sharpe Ratio", [f"{r.sharpe_ratio:.2f}" for r in rows]),
        ("Calmar Ratio", [f"{r.calmar_ratio:.2f}" for r in rows]),
    ]
    for label, vals in metrics_spec:
        print(f"{label:<32} {vals[0]:>18} {vals[1]:>18} {vals[2]:>18}")

    days = sorted(set(ce_out.daily_pnl) | set(pe_out.daily_pnl))
    ce_series = [ce_out.daily_pnl.get(d, 0.0) for d in days]
    pe_series = [pe_out.daily_pnl.get(d, 0.0) for d in days]
    corr = pearson_corr(ce_series, pe_series)
    summed_dd_rs = ce_out.max_drawdown_rs + pe_out.max_drawdown_rs
    dd_reduction_pct = (
        ((summed_dd_rs - comb_out.max_drawdown_rs) / summed_dd_rs) * 100.0
        if summed_dd_rs > 0
        else 0.0
    )

    print("-" * 96)
    print(f"Daily P&L Correlation (CE vs PE): {corr:+.3f}")
    print(f"Summed Standalone Max DD (Rs):     {summed_dd_rs:,.2f}")
    print(f"Combined DD Reduction vs Sum:      {dd_reduction_pct:.2f}%")
    print("=" * 96)


def run_stress_matrix(
    bars: List[Bar],
    base_costs: CostModel2026,
    initial_capital: float = 500_000.0,
    trade_export_prefix: Optional[str] = None,
) -> None:
    regimes = [
        ("1. BASELINE (1x Slip) | COMPOUNDING", base_costs, "compounding"),
        ("2. BASELINE (1x Slip) | FIXED SIZING", base_costs, "fixed"),
        ("3. 2x SLIPPAGE STRESS | COMPOUNDING", base_costs.scaled_stress_copy(2.0), "compounding"),
        ("4. 2x SLIPPAGE STRESS | FIXED SIZING", base_costs.scaled_stress_copy(2.0), "fixed"),
    ]

    for idx, (title, c_model, mode) in enumerate(regimes, start=1):
        breaker = DrawdownCircuitBreaker(
            max_risk_per_trade_pct=0.015,
            daily_loss_limit_pct=0.025,
            leg_max_drawdown_pct=0.15,
            portfolio_max_dd_pct=0.18,
            max_trades_per_leg_per_day=2,
            sizing_mode=mode,
            fixed_lots=None,
        )
        ce_res = run_backtest(
            name="CE Only",
            bars=bars,
            strategies=[BullishCEStrategy(rr_ratio=3.0, trail_trigger_r=1.5, trail_lock_r=0.75, trail_step_r=0.75)],
            cost_model=c_model,
            breaker=breaker,
            initial_capital=initial_capital,
        )
        pe_res = run_backtest(
            name="PE Only",
            bars=bars,
            strategies=[BearishPEStrategy(rr_ratio=3.0, trail_trigger_r=1.5, trail_lock_r=0.75, trail_step_r=0.75)],
            cost_model=c_model,
            breaker=breaker,
            initial_capital=initial_capital,
        )
        comb_res = run_backtest(
            name="Combined (CE+PE)",
            bars=bars,
            strategies=[
                BullishCEStrategy(rr_ratio=3.0, trail_trigger_r=1.5, trail_lock_r=0.75, trail_step_r=0.75),
                BearishPEStrategy(rr_ratio=3.0, trail_trigger_r=1.5, trail_lock_r=0.75, trail_step_r=0.75),
            ],
            cost_model=c_model,
            breaker=breaker,
            initial_capital=initial_capital,
        )
        print_comparison_report(title, ce_res, pe_res, comb_res)

        if trade_export_prefix:
            export_trades_csv(comb_res.trades, f"{trade_export_prefix}_regime{idx}.csv", regime_label=title)


def generate_trending_nifty_bars(days: int = 80, seed: int = 42) -> List[Bar]:
    rng = random.Random(seed)
    bars: List[Bar] = []
    spot = 24500.0
    start_date = datetime(2026, 8, 1, 9, 15)

    for d_idx in range(days):
        day_dt = start_date + timedelta(days=d_idx)
        if day_dt.weekday() >= 5:
            continue

        regime = d_idx % 3
        if regime == 0:
            drift, vol = 4.2, 11.0
        elif regime == 2:
            drift, vol = -4.2, 11.0
        else:
            drift, vol = 0.0, 9.0

        spot += rng.gauss(drift * 2.0, 22.0)
        ce_prem = max(60.0, 145.0 + rng.gauss(0.0, 8.0))
        pe_prem = max(60.0, 145.0 + rng.gauss(0.0, 8.0))

        cur_dt = datetime.combine(day_dt.date(), time(9, 15))
        while cur_dt.time() <= time(15, 25):
            spot_move = rng.gauss(drift, vol)
            o_spot = spot
            c_spot = max(18000.0, o_spot + spot_move)
            h_spot = max(o_spot, c_spot) + abs(rng.gauss(5.0, 3.0))
            l_spot = min(o_spot, c_spot) - abs(rng.gauss(5.0, 3.0))

            actual_move = c_spot - o_spot
            ce_delta = min(0.82, max(0.25, 0.52 + (actual_move / 120.0)))
            pe_delta = min(0.82, max(0.25, 0.52 - (actual_move / 120.0)))

            theta_decay = 0.18
            ce_o = ce_prem
            ce_c = max(10.0, ce_o + (ce_delta * actual_move) - theta_decay + rng.gauss(0.0, 1.5))
            ce_h = max(ce_o, ce_c) + abs(rng.gauss(3.5, 2.0))
            ce_l = max(5.0, min(ce_o, ce_c) - abs(rng.gauss(3.5, 2.0)))

            pe_o = pe_prem
            pe_c = max(10.0, pe_o - (pe_delta * actual_move) - theta_decay + rng.gauss(0.0, 1.5))
            pe_h = max(pe_o, pe_c) + abs(rng.gauss(3.5, 2.0))
            pe_l = max(5.0, min(pe_o, pe_c) - abs(rng.gauss(3.5, 2.0)))

            bars.append(
                Bar(
                    timestamp=cur_dt,
                    spot_open=o_spot,
                    spot_high=h_spot,
                    spot_low=l_spot,
                    spot_close=c_spot,
                    ce_open=ce_o,
                    ce_high=ce_h,
                    ce_low=ce_l,
                    ce_close=ce_c,
                    pe_open=pe_o,
                    pe_high=pe_h,
                    pe_low=pe_l,
                    pe_close=pe_c,
                )
            )
            spot = c_spot
            ce_prem = ce_c
            pe_prem = pe_c
            cur_dt += timedelta(minutes=5)

    return bars


if __name__ == "__main__":
    env_path = os.environ.get("ENV_FILE", DEFAULT_ENV_PATH).strip()
    load_env_file(env_path)

    token = os.environ.get("UPSTOX_ACCESS_TOKEN", "").strip()
    spot_instrument = os.environ.get("NIFTY_SPOT_KEY", DEFAULT_SPOT_KEY).strip()
    ce_instrument = os.environ.get("NIFTY_CE_KEY", "").strip()
    pe_instrument = os.environ.get("NIFTY_PE_KEY", "").strip()
    data_file = os.environ.get("NIFTY_DATA_FILE", "").strip()

    if token and ce_instrument and pe_instrument:
        from_d = date.fromisoformat(os.environ.get("FROM_DATE", "2026-10-01"))
        to_d = date.fromisoformat(os.environ.get("TO_DATE", "2026-12-15"))
        bar_interval = int(os.environ.get("BAR_INTERVAL", "5"))
        dataset_bars = build_aligned_bars_from_upstox(
            spot_key=spot_instrument,
            ce_key=ce_instrument,
            pe_key=pe_instrument,
            from_date=from_d,
            to_date=to_d,
            access_token=token,
            interval=bar_interval,
            require_all_legs=True,
        )
        print(f"Loaded {len(dataset_bars)} real {bar_interval}m bars from Upstox ({from_d} to {to_d}).")
    elif data_file:
        dataset_bars = load_bars_from_file(data_file)
        print(f"Loaded {len(dataset_bars)} bars from '{data_file}'.")
    else:
        dataset_bars = generate_trending_nifty_bars(days=80, seed=42)
        print(f"Using {len(dataset_bars)} synthetic trending bars.")

    start_filter: Optional[str] = os.environ.get("START_DATE", "").strip() or None
    end_filter: Optional[str] = os.environ.get("END_DATE", "").strip() or None
    if start_filter or end_filter:
        dataset_bars = filter_bars_by_date(dataset_bars, start_date=start_filter, end_date=end_filter)
        print(f"Filtered to {len(dataset_bars)} bars ({start_filter or 'start'} to {end_filter or 'end'}).")

    trade_export_prefix: Optional[str] = os.environ.get("TRADE_LOG_CSV", "").strip() or None
    base_costs = CostModel2026(lot_size=65, slippage_bps=15.0, min_tick_slippage=0.25)
    run_stress_matrix(
        bars=dataset_bars,
        base_costs=base_costs,
        initial_capital=500_000.0,
        trade_export_prefix=trade_export_prefix,
    )