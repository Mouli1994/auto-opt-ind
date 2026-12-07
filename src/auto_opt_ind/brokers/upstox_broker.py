"""Upstox Sandbox API adapter and guarded live-trading stub."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from auto_opt_ind.brokers.base import BrokerAdapter
from auto_opt_ind.models import (
    AccountSummary,
    OptionChainSnapshot,
    OrderFill,
    OrderStatus,
    StrategyPosition,
    TradeSignal,
)


class UpstoxSandboxBroker:
    """Submits test orders to Upstox Sandbox API (for payload/lifecycle validation)."""

    def __init__(self, sandbox_access_token: str) -> None:
        if not sandbox_access_token:
            raise ValueError("UPSTOX_SANDBOX_ACCESS_TOKEN is required for UpstoxSandboxBroker.")
        self.sandbox_access_token = sandbox_access_token

    def validate_signal_orders(self, signal: TradeSignal) -> list[dict[str, Any]]:
        """Send each leg of a TradeSignal to Upstox Sandbox OrderApiV3."""
        import upstox_client  # type: ignore[import-not-found]

        configuration = upstox_client.Configuration(sandbox=True)
        configuration.access_token = self.sandbox_access_token
        api_client = upstox_client.ApiClient(configuration)
        order_api = upstox_client.OrderApiV3(api_client)

        responses: list[dict[str, Any]] = []
        for leg in signal.legs:
            body = upstox_client.PlaceOrderV3Request(
                quantity=leg.quantity,
                product="I",
                validity="DAY",
                price=0.0,
                tag=f"paper_sandbox_{signal.strategy_name[:12]}",
                instrument_token=leg.quote.instrument_key,
                order_type="MARKET",
                transaction_type=leg.side.value,
                disclosed_quantity=0,
                trigger_price=0.0,
                is_amo=False,
            )
            res = order_api.place_order(body)
            responses.append(res.to_dict() if hasattr(res, "to_dict") else {"raw": str(res)})
        return responses


class UpstoxLiveBroker(BrokerAdapter):
    """Guarded placeholder for live Upstox execution (disabled during paper trading)."""

    def __init__(self, access_token: str, allow_live_trading: bool = False) -> None:
        if not allow_live_trading:
            raise PermissionError(
                "Live trading is disabled. Set ALLOW_LIVE_TRADING=true only after "
                "thorough paper trading and explicit risk review."
            )
        if not access_token:
            raise ValueError("UPSTOX_ACCESS_TOKEN is required for live trading.")
        self.access_token = access_token

    def execute_signal(self, signal: TradeSignal) -> tuple[StrategyPosition, list[OrderFill]]:
        raise NotImplementedError(
            "Live order routing is intentionally unimplemented until paper validation completes."
        )

    def mark_to_market(self, chain: OptionChainSnapshot) -> None:
        raise NotImplementedError("Live MTM tracking is not enabled.")

    def close_strategy(
        self,
        strategy_id: str,
        chain: OptionChainSnapshot,
        reason: str,
        timestamp: datetime | None = None,
    ) -> tuple[StrategyPosition, list[OrderFill]]:
        raise NotImplementedError("Live position closing is not enabled.")

    def get_open_positions(self) -> list[StrategyPosition]:
        return []

    def get_account_summary(self) -> AccountSummary:
        raise NotImplementedError("Live account summary is not enabled.")
