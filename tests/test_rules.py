"""Tests for quantitative entry/exit rules and NIFTY strategy leg builders."""

from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from auto_opt_ind.config import AppConfig
from auto_opt_ind.data.mock_feed import MockNiftyDataProvider
from auto_opt_ind.models import AccountSummary, MarketBias, Side
from auto_opt_ind.rules.engine import QuantitativeRuleEngine

IST = ZoneInfo("Asia/Kolkata")


def _account(
    initial: float = 500_000.0,
    realized: float = 0.0,
    unrealized: float = 0.0,
    charges: float = 0.0,
    open_count: int = 0,
    trades_today: int = 0,
) -> AccountSummary:
    return AccountSummary(
        initial_capital=initial,
        available_cash=initial + realized - charges,
        realized_pnl=realized,
        unrealized_pnl=unrealized,
        total_charges=charges,
        open_positions_count=open_count,
        trades_today=trades_today,
    )


def test_bullish_pcr_builds_bull_call_spread() -> None:
    cfg = AppConfig()
    provider = MockNiftyDataProvider(
        initial_spot=24500.0,
        pcr_bias=1.35,
        start_time=datetime(2026, 12, 7, 10, 15, tzinfo=IST),
    )
    expiry = provider.list_expiries(cfg.underlying.instrument_key)[0]
    chain = provider.get_option_chain(cfg.underlying.instrument_key, expiry)

    engine = QuantitativeRuleEngine(cfg)
    result = engine.evaluate_entry(chain, _account())

    assert result.allowed is True
    assert result.signal is not None
    assert result.signal.bias == MarketBias.BULLISH
    assert result.signal.strategy_name == "bull_call_spread"
    assert len(result.signal.legs) == 2
    assert result.signal.legs[0].side == Side.BUY
    assert result.signal.legs[1].side == Side.SELL
    assert result.signal.legs[1].quote.strike_price > result.signal.legs[0].quote.strike_price


def test_bearish_pcr_builds_bear_put_spread() -> None:
    cfg = AppConfig()
    provider = MockNiftyDataProvider(
        initial_spot=24500.0,
        pcr_bias=0.65,
        start_time=datetime(2026, 12, 7, 10, 15, tzinfo=IST),
    )
    expiry = provider.list_expiries(cfg.underlying.instrument_key)[0]
    chain = provider.get_option_chain(cfg.underlying.instrument_key, expiry)

    engine = QuantitativeRuleEngine(cfg)
    result = engine.evaluate_entry(chain, _account())

    assert result.allowed is True
    assert result.signal is not None
    assert result.signal.bias == MarketBias.BEARISH
    assert result.signal.strategy_name == "bear_put_spread"
    assert len(result.signal.legs) == 2
    assert result.signal.legs[0].side == Side.BUY
    assert result.signal.legs[1].side == Side.SELL
    assert result.signal.legs[1].quote.strike_price < result.signal.legs[0].quote.strike_price


def test_neutral_pcr_builds_iron_condor() -> None:
    cfg = AppConfig()
    provider = MockNiftyDataProvider(
        initial_spot=24500.0,
        pcr_bias=1.0,
        start_time=datetime(2026, 12, 7, 10, 15, tzinfo=IST),
    )
    expiry = provider.list_expiries(cfg.underlying.instrument_key)[0]
    chain = provider.get_option_chain(cfg.underlying.instrument_key, expiry)

    engine = QuantitativeRuleEngine(cfg)
    result = engine.evaluate_entry(chain, _account())

    assert result.allowed is True
    assert result.signal is not None
    assert result.signal.bias == MarketBias.NEUTRAL
    assert result.signal.strategy_name == "iron_condor"
    assert len(result.signal.legs) == 4


def test_entry_blocked_by_kill_switch_and_session_window() -> None:
    cfg = AppConfig()
    provider = MockNiftyDataProvider(
        initial_spot=24500.0,
        pcr_bias=1.35,
        start_time=datetime(2026, 12, 7, 15, 5, tzinfo=IST),  # After 14:45 entry_end
    )
    expiry = provider.list_expiries(cfg.underlying.instrument_key)[0]
    chain = provider.get_option_chain(cfg.underlying.instrument_key, expiry)

    engine = QuantitativeRuleEngine(cfg)
    result = engine.evaluate_entry(chain, _account(realized=-12_000.0))

    assert result.allowed is False
    assert any("Outside entry window" in r for r in result.reasons)
    assert any("Daily kill switch" in r for r in result.reasons)


def test_entry_blocked_when_dte_exceeds_max() -> None:
    cfg = replace(AppConfig())
    start = datetime(2026, 12, 7, 10, 15, tzinfo=IST)
    provider = MockNiftyDataProvider(
        initial_spot=24500.0,
        expiry_date=start.date() + timedelta(days=14),
        start_time=start,
    )
    chain = provider.get_option_chain(cfg.underlying.instrument_key, provider.expiry_date)
    engine = QuantitativeRuleEngine(cfg)
    result = engine.evaluate_entry(chain, _account())

    assert result.allowed is False
    assert any("Expiry DTE" in r for r in result.reasons)
