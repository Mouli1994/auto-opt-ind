"""Tests for PassThroughGate and mocked LayaGate behavior."""

from datetime import datetime
from zoneinfo import ZoneInfo

from auto_opt_ind.config import AppConfig
from auto_opt_ind.data.mock_feed import MockNiftyDataProvider
from auto_opt_ind.gates.base import GateContext, PassThroughGate
from auto_opt_ind.gates.laya_gate import LayaGate
from auto_opt_ind.models import AccountSummary
from auto_opt_ind.rules.engine import QuantitativeRuleEngine

IST = ZoneInfo("Asia/Kolkata")


class _StubLayaPredictor:
    def __init__(self, payload: dict) -> None:
        self.payload = payload

    def predict(self, state: dict, questions: dict) -> dict:
        assert "headlines" in state
        assert "event_risk_block" in questions
        return self.payload


def _sample_context(headlines: tuple[str, ...]) -> GateContext:
    cfg = AppConfig()
    provider = MockNiftyDataProvider(
        initial_spot=24500.0,
        pcr_bias=1.35,
        start_time=datetime(2026, 12, 7, 10, 15, tzinfo=IST),
    )
    expiry = provider.list_expiries(cfg.underlying.instrument_key)[0]
    chain = provider.get_option_chain(cfg.underlying.instrument_key, expiry)
    acc = AccountSummary(500_000.0, 500_000.0, 0.0, 0.0, 0.0, 0, 0)
    signal = QuantitativeRuleEngine(cfg).evaluate_entry(chain, acc).signal
    assert signal is not None
    return GateContext(signal=signal, chain=chain, headlines=headlines)


def test_passthrough_gate_allows() -> None:
    ctx = _sample_context(())
    decision = PassThroughGate().evaluate(ctx)
    assert decision.allow is True
    assert decision.confidence == 1.0


def test_laya_gate_blocks_high_confidence_event_risk() -> None:
    ctx = _sample_context(("Emergency RBI rate hike announced mid-session",))
    gate = LayaGate(
        min_confidence=0.75,
        predictor=_StubLayaPredictor(
            {
                "event_risk_block": {"answer": True, "confidence": 0.91},
                "headline_sentiment": {"answer": "BEARISH", "confidence": 0.88},
            }
        ),
    )
    decision = gate.evaluate(ctx)
    assert decision.allow is False
    assert decision.confidence == 0.91
    assert "event risk" in decision.reason


def test_laya_gate_allows_when_no_risk_and_confident() -> None:
    ctx = _sample_context(("Nifty steady ahead of weekly expiry",))
    gate = LayaGate(
        min_confidence=0.75,
        predictor=_StubLayaPredictor(
            {
                "event_risk_block": {"answer": False, "confidence": 0.93},
                "headline_sentiment": {"answer": "NEUTRAL", "confidence": 0.82},
            }
        ),
    )
    decision = gate.evaluate(ctx)
    assert decision.allow is True
