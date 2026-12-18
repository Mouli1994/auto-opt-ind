from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

from .config import StrategyConfig
from .models import (
    Candle,
    LevelSide,
    OpportunityLog,
    OptionSide,
    RSIInfo,
    SRLevel,
    SpotSignal,
    TF_PRIORITY,
    Timeframe,
)


class EMATracker:
    def __init__(self, period: int) -> None:
        self.period = period
        self.alpha = 2.0 / (period + 1.0)
        self.prev_value: Optional[float] = None
        self.value: Optional[float] = None
        self.count: int = 0

    def update(self, close: float) -> Optional[float]:
        self.prev_value = self.value
        self.count += 1
        if self.value is None:
            self.value = close
        else:
            self.value = (close - self.value) * self.alpha + self.value
        return self.value if self.count >= self.period else None

    @property
    def ready(self) -> bool:
        return self.value is not None and self.count >= self.period


class RSIInformationalTracker:
    """Wilder's RSI treated strictly as a to-know parameter (lowest priority)."""

    def __init__(self, cfg: StrategyConfig) -> None:
        self.cfg = cfg
        self.period = cfg.rsi_period
        self.prev_close: Optional[float] = None
        self.avg_gain: Optional[float] = None
        self.avg_loss: Optional[float] = None
        self._init_gains: List[float] = []
        self._init_losses: List[float] = []
        self.prev_rsi: Optional[float] = None
        self.current: Optional[RSIInfo] = None

    def update(self, close: float) -> Optional[RSIInfo]:
        if self.prev_close is None:
            self.prev_close = close
            return None

        delta_price = close - self.prev_close
        self.prev_close = close
        gain = max(delta_price, 0.0)
        loss = max(-delta_price, 0.0)

        if self.avg_gain is None or self.avg_loss is None:
            self._init_gains.append(gain)
            self._init_losses.append(loss)
            if len(self._init_gains) < self.period:
                return None
            self.avg_gain = sum(self._init_gains) / self.period
            self.avg_loss = sum(self._init_losses) / self.period
        else:
            p = self.period
            self.avg_gain = (self.avg_gain * (p - 1) + gain) / p
            self.avg_loss = (self.avg_loss * (p - 1) + loss) / p

        rsi = 100.0 if self.avg_loss == 0 else 100.0 - (100.0 / (1.0 + (self.avg_gain / self.avg_loss)))
        rsi_delta = 0.0 if self.prev_rsi is None else rsi - self.prev_rsi
        self.prev_rsi = rsi

        lo_s, hi_s = self.cfg.rsi_support_zone
        lo_r, hi_r = self.cfg.rsi_resistance_zone
        if lo_s <= rsi <= hi_s:
            zone = "OVERSOLD_SUPPORT"
        elif lo_r <= rsi <= hi_r:
            zone = "OVERBOUGHT_RESISTANCE"
        else:
            zone = "NEUTRAL"

        sharp_move = abs(rsi_delta) >= self.cfg.rsi_sharp_move_delta
        note_level = "MEDIUM" if (zone != "NEUTRAL" and sharp_move) else "INFO"

        self.current = RSIInfo(value=round(rsi, 2), delta=round(rsi_delta, 2), zone=zone, note_level=note_level)
        return self.current


@dataclass
class SRFlipEvent:
    level: SRLevel
    new_side: LevelSide
    close_price: float
    in_flip_cooldown: bool = False


class MultiTimeframeSRStore:
    """
    Clusters repeated rejections/bounces per timeframe.
    Supports pre-session 1d S/R ranking (1st resistance = most touches),
    1w fallback on weak 1d resistance, SMA/EMA synthetic resistance at new highs,
    and per-level flip cooldowns.
    """

    def __init__(self, cfg: StrategyConfig) -> None:
        self.cfg = cfg
        self.levels: Dict[Timeframe, List[SRLevel]] = {tf: [] for tf in Timeframe}
        self._recent: Dict[Timeframe, deque[Candle]] = {tf: deque(maxlen=3) for tf in Timeframe}
        self.session_levels: List[SRLevel] = []

    def _min_touches(self, tf: Timeframe) -> int:
        return self.cfg.sr_min_touches.get(tf.value, 2)

    def _level_in_flip_cooldown(self, lvl: SRLevel, ts: datetime) -> bool:
        if lvl.flipped_at is None:
            return False
        return (ts - lvl.flipped_at) < timedelta(minutes=self.cfg.level_flip_cooldown_minutes)

    def _break_buffer(self, price: float) -> float:
        return price * (self.cfg.sr_break_buffer_bps / 10_000.0)

    def _upsert_touch(
        self,
        tf: Timeframe,
        price: float,
        side: LevelSide,
        candle: Candle,
        tag: str = "PRICE_ACTION",
    ) -> None:
        tol = price * self.cfg.sr_cluster_tolerance_pct
        for lvl in self.levels[tf]:
            if lvl.side == side and abs(lvl.price - price) <= tol:
                if lvl.last_touch_ts != candle.timestamp:
                    lvl.price = (lvl.price * lvl.touches + price) / (lvl.touches + 1)
                    lvl.touches += 1
                    lvl.last_touch_ts = candle.timestamp
                return
        self.levels[tf].append(
            SRLevel(
                timeframe=tf,
                price=price,
                side=side,
                touches=1,
                last_touch_ts=candle.timestamp,
                source_tag=tag,
            )
        )

    def confirmed_levels(self, tf: Optional[Timeframe] = None) -> List[SRLevel]:
        items: List[SRLevel] = []
        tfs = [tf] if tf else list(Timeframe)
        for cur_tf in tfs:
            req = self._min_touches(cur_tf)
            items.extend(lvl for lvl in self.levels[cur_tf] if lvl.touches >= req)
        items.sort(key=lambda l: (l.touches, l.priority), reverse=True)
        return items

    def build_session_sr_levels(
        self,
        d1_history: List[Candle],
        w1_history: List[Candle],
        ema_ref: Optional[float] = None,
        sma_ref: Optional[float] = None,
    ) -> List[SRLevel]:
        """
        Pre-session / session-start S/R snapshot:
        1. Collect strong 1d levels (sorted by touches desc -> 1st resistance has most touches).
        2. If 1d resistance is weak/missing, fall back to 1w levels.
        3. Add SMA/EMA synthetic resistance above the highest historical high (for new highs).
        """
        d1_strong = list(self.confirmed_levels(Timeframe.D1))
        d1_res = [l for l in d1_strong if l.side == LevelSide.RESISTANCE]

        selected: List[SRLevel] = list(d1_strong)
        if len(d1_res) < self.cfg.sr_1d_weak_resistance_max_count:
            w1_strong = self.confirmed_levels(Timeframe.W1)
            selected.extend(w1_strong)

        highest_hist = max((c.high for c in d1_history), default=0.0)
        anchor_ts = (
            d1_history[-1].timestamp
            if d1_history
            else (w1_history[-1].timestamp if w1_history else datetime.now())
        )
        synthetic_price = ema_ref or sma_ref
        if synthetic_price is not None and synthetic_price > highest_hist:
            selected.append(
                SRLevel(
                    timeframe=Timeframe.D1,
                    price=synthetic_price,
                    side=LevelSide.RESISTANCE,
                    touches=999,
                    last_touch_ts=anchor_ts,
                    source_tag="NEW_HIGH_EMA_SMA_FALLBACK",
                )
            )

        selected.sort(key=lambda l: (l.touches, l.priority), reverse=True)
        self.session_levels = selected
        return selected

    def update(self, candle: Candle) -> List[SRFlipEvent]:
        tf = candle.timeframe
        flips: List[SRFlipEvent] = []
        buf = self._break_buffer(candle.close)

        req = self._min_touches(tf)
        for lvl in self.levels[tf]:
            if lvl.touches < req:
                continue
            in_cd = self._level_in_flip_cooldown(lvl, candle.timestamp)
            if lvl.side == LevelSide.RESISTANCE and candle.close > (lvl.price + buf):
                if not in_cd:
                    lvl.flipped_from = LevelSide.RESISTANCE
                    lvl.side = LevelSide.SUPPORT
                    lvl.flipped_at = candle.timestamp
                flips.append(SRFlipEvent(lvl, LevelSide.SUPPORT, candle.close, in_flip_cooldown=in_cd))
            elif lvl.side == LevelSide.SUPPORT and candle.close < (lvl.price - buf):
                if not in_cd:
                    lvl.flipped_from = LevelSide.SUPPORT
                    lvl.side = LevelSide.RESISTANCE
                    lvl.flipped_at = candle.timestamp
                flips.append(SRFlipEvent(lvl, LevelSide.RESISTANCE, candle.close, in_flip_cooldown=in_cd))

        for lvl in self.levels[tf]:
            tol = lvl.price * self.cfg.sr_cluster_tolerance_pct
            if lvl.side == LevelSide.RESISTANCE and candle.high >= lvl.price - tol and candle.close < lvl.price:
                self._upsert_touch(tf, candle.high, LevelSide.RESISTANCE, candle)
            elif lvl.side == LevelSide.SUPPORT and candle.low <= lvl.price + tol and candle.close > lvl.price:
                self._upsert_touch(tf, candle.low, LevelSide.SUPPORT, candle)

        window = self._recent[tf]
        window.append(candle)
        if len(window) == 3:
            left, mid, right = window[0], window[1], window[2]
            if mid.high > left.high and mid.high >= right.high:
                self._upsert_touch(tf, mid.high, LevelSide.RESISTANCE, mid)
            if mid.low < left.low and mid.low <= right.low:
                self._upsert_touch(tf, mid.low, LevelSide.SUPPORT, mid)

        return flips


class SpotSignalEngine:
    """
    Evaluates NIFTY 50 spot candles ONLY.
    Enters only on S/R breakouts/breakdowns (with bps buffer, session 1d/1w S/R levels,
    EMA/SMA fallback for new highs, and per-level flip cooldown opportunity logging).
    """

    def __init__(self, cfg: StrategyConfig) -> None:
        self.cfg = cfg
        self.sr_store = MultiTimeframeSRStore(cfg)
        self.fast_ema: Dict[Timeframe, EMATracker] = {
            Timeframe.M5: EMATracker(cfg.fast_ema_period),
            Timeframe.M15: EMATracker(cfg.fast_ema_period),
            Timeframe.H1: EMATracker(cfg.fast_ema_period),
            Timeframe.D1: EMATracker(cfg.fast_ema_period),
        }
        self.slow_ema: Dict[Timeframe, EMATracker] = {
            Timeframe.M5: EMATracker(cfg.slow_ema_period),
            Timeframe.M15: EMATracker(cfg.slow_ema_period),
            Timeframe.H1: EMATracker(cfg.slow_ema_period),
            Timeframe.D1: EMATracker(cfg.slow_ema_period),
        }
        self._d1_closes: deque[float] = deque(maxlen=cfg.sma_fallback_period)
        self.rsi_5m = RSIInformationalTracker(cfg)
        self._prev_5m_close: Optional[float] = None
        self._body_history_5m: deque[float] = deque(maxlen=cfg.ema_avg_body_lookback)
        self.last_spot_ts: Optional[object] = None
        self.opportunity_logs: List[OpportunityLog] = []

    def prepare_session_levels(self, d1_history: List[Candle], w1_history: List[Candle]) -> List[SRLevel]:
        sma_val = (
            sum(self._d1_closes) / len(self._d1_closes)
            if len(self._d1_closes) >= self.cfg.sma_fallback_period
            else None
        )
        ema_val = self.fast_ema[Timeframe.D1].value
        return self.sr_store.build_session_sr_levels(d1_history, w1_history, ema_ref=ema_val, sma_ref=sma_val)

    def _is_near_ema(self, candle: Candle, ema_val: float) -> bool:
        pct_dist = abs(candle.close - ema_val) / candle.close
        band = candle.close * self.cfg.ema_proximity_pct
        range_touches = (candle.low - band) <= ema_val <= (candle.high + band)
        return pct_dist <= self.cfg.ema_proximity_pct or range_touches

    def _evaluate_ema_context(self, candle: Candle) -> Tuple[bool, Optional[OptionSide], List[str]]:
        reasons: List[str] = []
        blocked_side: Optional[OptionSide] = None
        ema_near = False
        prev_close = self._prev_5m_close

        for label, tracker in (("FAST_EMA", self.fast_ema[Timeframe.M5]), ("SLOW_EMA", self.slow_ema[Timeframe.M5])):
            if not tracker.ready or tracker.value is None or prev_close is None:
                continue
            val = tracker.value
            if not self._is_near_ema(candle, val):
                continue
            ema_near = True
            if candle.high >= val and candle.close < val and prev_close < val:
                blocked_side = OptionSide.CE
                reasons.append(f"{label}({val:.2f}) rejected upward probe")
            elif candle.low <= val and candle.close > val and prev_close > val:
                blocked_side = OptionSide.PE
                reasons.append(f"{label}({val:.2f}) rejected downward probe")
        return ema_near, blocked_side, reasons

    def _htf_confirmation(self, side: OptionSide, spot_price: float) -> Tuple[bool, str]:
        notes: List[str] = []
        aligned_all = True
        for tf in (Timeframe.M15, Timeframe.H1):
            f_tr, s_tr = self.fast_ema[tf], self.slow_ema[tf]
            if f_tr.ready and s_tr.ready and f_tr.value is not None and s_tr.value is not None:
                if side == OptionSide.CE and f_tr.value < s_tr.value:
                    aligned_all = False
                    notes.append(f"{tf.value}:EMA_BEAR")
                elif side == OptionSide.PE and f_tr.value > s_tr.value:
                    aligned_all = False
                    notes.append(f"{tf.value}:EMA_BULL")
                else:
                    notes.append(f"{tf.value}:EMA_ALIGNED")

        obs_band = spot_price * self.cfg.htf_obstacle_pct
        for lvl in self.sr_store.confirmed_levels():
            if lvl.priority < TF_PRIORITY[Timeframe.M15]:
                continue
            if side == OptionSide.CE and lvl.side == LevelSide.RESISTANCE and 0 < (lvl.price - spot_price) <= obs_band:
                aligned_all = False
                notes.append(f"OBSTACLE:{lvl.timeframe.value}_RES@{lvl.price:.1f}")
                break
            if side == OptionSide.PE and lvl.side == LevelSide.SUPPORT and 0 < (spot_price - lvl.price) <= obs_band:
                aligned_all = False
                notes.append(f"OBSTACLE:{lvl.timeframe.value}_SUP@{lvl.price:.1f}")
                break

        return aligned_all, "; ".join(notes) if notes else "HTF_WARMING_UP"

    def on_spot_candle(self, candle: Candle) -> Optional[SpotSignal]:
        """Feed completed spot candles for 1m, 5m, 15m, 1h, 1d, and 1w."""
        self.last_spot_ts = candle.timestamp
        flips = self.sr_store.update(candle)

        if candle.timeframe == Timeframe.D1:
            self._d1_closes.append(candle.close)

        if candle.timeframe in self.fast_ema:
            self.fast_ema[candle.timeframe].update(candle.close)
            self.slow_ema[candle.timeframe].update(candle.close)

        if candle.timeframe != Timeframe.M5:
            return None

        rsi_info = self.rsi_5m.update(candle.close)
        ema_near, ema_blocked_side, ema_reasons = self._evaluate_ema_context(candle)

        prev_close = self._prev_5m_close
        self._body_history_5m.append(candle.body)
        self._prev_5m_close = candle.close

        sr_flips = list(flips)
        buf = self.sr_store._break_buffer(candle.close)
        if prev_close is not None:
            pool = list(self.sr_store.session_levels) + [
                lvl
                for tf in (Timeframe.W1, Timeframe.D1, Timeframe.H1, Timeframe.M15)
                for lvl in self.sr_store.confirmed_levels(tf)
            ]
            seen_ids = set()
            for lvl in pool:
                key = (lvl.timeframe, lvl.side, round(lvl.price, 2), lvl.source_tag)
                if key in seen_ids:
                    continue
                seen_ids.add(key)
                in_cd = self.sr_store._level_in_flip_cooldown(lvl, candle.timestamp)
                if (
                    lvl.side == LevelSide.RESISTANCE
                    and prev_close <= (lvl.price + buf)
                    and candle.close > (lvl.price + buf)
                ):
                    if not in_cd:
                        lvl.flipped_from = LevelSide.RESISTANCE
                        lvl.side = LevelSide.SUPPORT
                        lvl.flipped_at = candle.timestamp
                    sr_flips.append(SRFlipEvent(lvl, LevelSide.SUPPORT, candle.close, in_flip_cooldown=in_cd))
                elif (
                    lvl.side == LevelSide.SUPPORT
                    and prev_close >= (lvl.price - buf)
                    and candle.close < (lvl.price - buf)
                ):
                    if not in_cd:
                        lvl.flipped_from = LevelSide.SUPPORT
                        lvl.side = LevelSide.RESISTANCE
                        lvl.flipped_at = candle.timestamp
                    sr_flips.append(SRFlipEvent(lvl, LevelSide.RESISTANCE, candle.close, in_flip_cooldown=in_cd))

        sr_flips.sort(key=lambda e: (e.level.touches, e.level.priority), reverse=True)
        if not sr_flips:
            return None

        top = sr_flips[0]
        candidate = OptionSide.CE if top.new_side == LevelSide.SUPPORT else OptionSide.PE
        if ema_near and ema_blocked_side == candidate and self.cfg.sr_breakout_only_entries:
            return None

        trigger_source = (
            f"SR_BREAKOUT_{top.level.timeframe.value}"
            if candidate == OptionSide.CE
            else f"SR_BREAKDOWN_{top.level.timeframe.value}"
        )
        reasons = list(ema_reasons)
        reasons.append(
            f"{top.level.timeframe.value} {top.level.side.value}@{top.level.price:.2f} "
            f"({top.level.touches} touches, {top.level.source_tag}) broken by "
            f">={self.cfg.sr_break_buffer_bps:.1f}bps ({buf:.1f}pts) on close={candle.close:.2f}"
        )

        htf_clear, htf_summary = self._htf_confirmation(candidate, candle.close)
        if self.cfg.require_htf_clear and not htf_clear:
            return None

        if rsi_info is not None:
            reasons.append(
                f"RSI={rsi_info.value} (d={rsi_info.delta:+.2f}, zone={rsi_info.zone}, note={rsi_info.note_level})"
            )

        status = "COOLDOWN_LEVEL_FLIP" if top.in_flip_cooldown else "ACTIVE"
        self.opportunity_logs.append(
            OpportunityLog(
                timestamp=candle.timestamp,
                direction=candidate,
                spot_price=candle.close,
                trigger_source=trigger_source,
                status=status,
                reasons=list(reasons),
            )
        )

        return SpotSignal(
            direction=candidate,
            spot_price=candle.close,
            timestamp=candle.timestamp,
            trigger_source=trigger_source,
            ema_near=ema_near,
            htf_summary=htf_summary,
            rsi_info=rsi_info,
            reasons=reasons,
            suppressed_by="LEVEL_FLIP_COOLDOWN" if top.in_flip_cooldown else None,
        )