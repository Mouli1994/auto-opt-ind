"""Optional Laya System-1 qualitative gate for Phase 2 news/catalyst filtering."""

from __future__ import annotations

from typing import Any, Protocol

from auto_opt_ind.gates.base import GateContext, GateDecision, SignalGate


class LayaPredictor(Protocol):
    """Minimal protocol satisfied by a loaded Laya model or test double."""

    def predict(self, state: dict[str, Any], questions: dict[str, Any]) -> dict[str, Any]:
        ...


class LayaGate(SignalGate):
    """Evaluates unstructured market/news context using Laya calibrated decisions.

    In Phase 1 (pure quantitative), use PassThroughGate. When expanding to
    qualitative rules (e.g., blocking premium-selling trades during unexpected
    RBI/budget/macro shocks), enable mode='laya' in config.
    """

    def __init__(
        self,
        model_id: str = "convaiinnovations/laya",
        min_confidence: float = 0.75,
        predictor: LayaPredictor | None = None,
    ) -> None:
        self.model_id = model_id
        self.min_confidence = min_confidence
        self._predictor = predictor

    def _get_predictor(self) -> LayaPredictor:
        if self._predictor is not None:
            return self._predictor
        try:
            import laya  # type: ignore[import-not-found]
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise ImportError(
                "The 'laya' package is required for gate.mode='laya'. "
                "Install it with `pip install laya` or switch gate.mode to 'passthrough'."
            ) from exc
        self._predictor = laya.load(self.model_id)
        return self._predictor

    def evaluate(self, context: GateContext) -> GateDecision:
        if not context.headlines:
            return GateDecision(
                allow=True,
                confidence=1.0,
                reason="No qualitative headlines supplied; allowing quantitative signal.",
            )

        predictor = self._get_predictor()
        state = {
            "underlying": context.chain.underlying_symbol,
            "proposed_strategy": context.signal.strategy_name,
            "proposed_bias": context.signal.bias.value,
            "headlines": list(context.headlines),
        }
        questions = {
            "event_risk_block": {
                "type": "noul",
                "instructions": (
                    "Do these headlines indicate an acute macro, regulatory, or systemic "
                    "shock that warrants blocking this options trade?"
                ),
            },
            "headline_sentiment": {
                "type": "choice",
                "instructions": "What is the overall market sentiment of these headlines?",
                "criteria": {
                    "BULLISH": "positive growth, supportive policy, strong rally cues",
                    "BEARISH": "rate shock, geopolitical escalation, sharp selloff cues",
                    "NEUTRAL": "routine commentary or mixed low-impact news",
                },
            },
        }
        result = predictor.predict(state, questions)

        risk_block = result.get("event_risk_block", {})
        block_flag = bool(risk_block.get("answer") in (True, "yes", "YES", 1))
        risk_conf = float(risk_block.get("confidence", risk_block.get("probability", 1.0)))

        sentiment = result.get("headline_sentiment", {})
        sentiment_label = str(sentiment.get("answer", "NEUTRAL")).upper()
        sentiment_conf = float(sentiment.get("confidence", sentiment.get("probability", 0.0)))

        if block_flag and risk_conf >= self.min_confidence:
            return GateDecision(
                allow=False,
                confidence=risk_conf,
                reason=f"Laya blocked trade due to event risk (confidence={risk_conf:.2f}).",
                raw_scores=result,
            )

        if sentiment_conf < self.min_confidence and sentiment_label != "NEUTRAL":
            return GateDecision(
                allow=False,
                confidence=sentiment_conf,
                reason=(
                    f"Laya confidence {sentiment_conf:.2f} below threshold "
                    f"{self.min_confidence:.2f}; skipping trade."
                ),
                raw_scores=result,
            )

        return GateDecision(
            allow=True,
            confidence=max(risk_conf, sentiment_conf),
            reason=f"Laya approved signal (sentiment={sentiment_label}, conf={sentiment_conf:.2f}).",
            raw_scores=result,
        )
