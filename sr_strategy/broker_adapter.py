from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Dict, List

from .config import UpstoxEnvConfig
from .models import OrderIntent


class BrokerAdapter(ABC):
    @abstractmethod
    def submit(self, intent: OrderIntent) -> str:
        """Executes ENTRY / PLACE_SL / PLACE_TARGET / MODIFY_SL / MODIFY_TARGET / EXIT."""


class ReplayAdapter(BrokerAdapter):
    """Offline backtest and dry-run adapter."""

    def __init__(self) -> None:
        self.history: List[OrderIntent] = []
        self.active_orders: Dict[str, str] = {}

    def submit(self, intent: OrderIntent) -> str:
        self.history.append(intent)
        order_id = self.active_orders.get(intent.order_role, f"SIM-{len(self.history)}")
        if intent.action in {"PLACE_SL", "PLACE_TARGET"}:
            self.active_orders[intent.order_role] = order_id
        elif intent.action == "EXIT":
            self.active_orders.clear()
        print(
            f"[{order_id}] {intent.action} {intent.transaction_type} {intent.quantity} "
            f"{intent.trading_symbol} {intent.order_type} @ {intent.price} "
            f"(trig={intent.trigger_price}) | {intent.reason}"
        )
        return order_id


class UpstoxBrokerAdapter(BrokerAdapter):
    """
    Upstox execution adapter driven strictly by UpstoxEnvConfig.
    Tracks SL and TARGET_3 order IDs so modifications hit the existing leg instead of canceling.
    """

    def __init__(self, env_cfg: UpstoxEnvConfig) -> None:
        self.env_cfg = env_cfg
        self.role_order_ids: Dict[str, str] = {}

    def _order_api(self):
        import upstox_client

        configuration = upstox_client.Configuration(sandbox=self.env_cfg.is_sandbox)
        configuration.access_token = self.env_cfg.access_token
        return upstox_client.OrderApiV3(upstox_client.ApiClient(configuration))

    def submit(self, intent: OrderIntent) -> str:
        import upstox_client
        from upstox_client.rest import ApiException

        api = self._order_api()
        try:
            if intent.action in {"MODIFY_SL", "MODIFY_TARGET"}:
                order_id = self.role_order_ids.get(intent.order_role)
                if not order_id:
                    raise RuntimeError(f"No tracked order ID for {intent.order_role} modification.")
                mod_body = upstox_client.ModifyOrderRequest(
                    quantity=intent.quantity,
                    validity="DAY",
                    price=float(intent.price),
                    order_id=order_id,
                    order_type=intent.order_type,
                    disclosed_quantity=0,
                    trigger_price=float(intent.trigger_price),
                )
                resp = api.modify_order(mod_body)
                return str(resp)

            body = upstox_client.PlaceOrderV3Request(
                quantity=intent.quantity,
                product=intent.product,
                validity="DAY",
                price=float(intent.price),
                tag="sr_strategy",
                instrument_token=intent.instrument_key,
                order_type=intent.order_type,
                transaction_type=intent.transaction_type,
                disclosed_quantity=0,
                trigger_price=float(intent.trigger_price),
                is_amo=False,
            )
            resp = api.place_order(body)
            order_id = getattr(getattr(resp, "data", None), "order_id", "") or str(resp)
            if intent.action in {"PLACE_SL", "PLACE_TARGET"}:
                self.role_order_ids[intent.order_role] = order_id
            elif intent.action == "EXIT":
                self.role_order_ids.clear()
            return order_id
        except ApiException as exc:
            raise RuntimeError(f"Upstox API error ({self.env_cfg.trading_env}): {exc}") from exc