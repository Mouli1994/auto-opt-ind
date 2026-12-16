import inspect
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from codes.sandbox_harness import UpstoxSandboxHarness


class FakeResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}: {self.text}")


def _build_harness(log_path: Path) -> UpstoxSandboxHarness:
    sig = inspect.signature(UpstoxSandboxHarness.__init__)
    params = sig.parameters
    kwargs = {}

    for name in ("access_token", "token", "api_token"):
        if name in params:
            kwargs[name] = "dry-run-dummy-token"
    for name in ("log_path", "audit_log_path", "jsonl_path", "log_file"):
        if name in params:
            kwargs[name] = str(log_path)
    for name in ("dry_run", "sandbox"):
        if name in params:
            kwargs[name] = True
    for name in ("max_retries", "retries"):
        if name in params:
            kwargs[name] = 3
    for name in ("base_backoff", "backoff_seconds", "retry_delay"):
        if name in params:
            kwargs[name] = 0.05

    return UpstoxSandboxHarness(**kwargs)


def _submit_order(harness: UpstoxSandboxHarness, payload: dict):
    for method_name in ("place_order", "submit_order", "execute_order", "send_order"):
        method = getattr(harness, method_name, None)
        if callable(method):
            try:
                return method(**payload)
            except TypeError:
                return method(payload)
    raise AttributeError("Could not find order submission method on UpstoxSandboxHarness")


def run_verification() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        log_path = Path(tmpdir) / "sandbox_audit.jsonl"
        harness = _build_harness(log_path)

        # 1. Order validation: invalid quantity (0) must fail locally before any HTTP call
        with patch("requests.post") as mock_post:
            invalid_payload = {
                "instrument_token": "NSE_INDEX|Nifty 50",
                "quantity": 0,
                "transaction_type": "BUY",
                "order_type": "MARKET",
                "product": "I",
                "validity": "DAY",
                "client_order_id": "dryrun-invalid-001",
            }
            try:
                res = _submit_order(harness, invalid_payload)
                assert isinstance(res, dict) and not res.get("ok", True), (
                    f"Expected invalid order rejection, got: {res}"
                )
            except ValueError:
                pass
            assert mock_post.call_count == 0, "Invalid order should not trigger HTTP POST"
        print("[PASS] 1. Order validation blocked invalid payload locally.")

        # 2. Retry backoff: 429 -> 503 -> 200 success on third attempt
        responses = [
            FakeResponse(429, {"status": "error", "message": "Rate limit exceeded"}),
            FakeResponse(503, {"status": "error", "message": "Service temporarily unavailable"}),
            FakeResponse(200, {"status": "success", "data": {"order_id": "UPX-DRY-1001"}}),
        ]
        sleep_calls = []

        def fake_post(*args, **kwargs):
            return responses.pop(0)

        with patch("requests.post", side_effect=fake_post) as mock_post, patch(
            "time.sleep", side_effect=lambda s: sleep_calls.append(s)
        ):
            valid_payload = {
                "instrument_token": "NSE_INDEX|Nifty 50",
                "quantity": 1,
                "transaction_type": "BUY",
                "order_type": "MARKET",
                "product": "I",
                "validity": "DAY",
                "client_order_id": "dryrun-valid-001",
            }
            result = _submit_order(harness, valid_payload)
            assert mock_post.call_count == 3, f"Expected 3 attempts, got {mock_post.call_count}"
            assert len(sleep_calls) >= 2, f"Expected >=2 backoff sleeps, got {sleep_calls}"
            assert result is not None
        print(f"[PASS] 2. Retry backoff recovered after 429/503 (sleeps={sleep_calls}).")

        # 3. Duplicate-order blocking: re-submitting same client_order_id must not call HTTP POST
        with patch("requests.post") as mock_post:
            try:
                dup_res = _submit_order(harness, valid_payload)
                assert isinstance(dup_res, dict) and (
                    dup_res.get("duplicate") is True or not dup_res.get("ok", True)
                ), f"Expected duplicate order to be blocked, got: {dup_res}"
            except ValueError:
                pass
            assert mock_post.call_count == 0, "Duplicate order should be blocked before HTTP POST"
        print("[PASS] 3. Duplicate-order idempotency guard blocked re-submission.")

        # 4. JSONL audit log verification
        assert log_path.exists(), f"Expected audit log at {log_path}"
        lines = [line.strip() for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(lines) >= 3, f"Expected at least 3 JSONL audit records, found {len(lines)}"
        parsed = [json.loads(line) for line in lines]
        print(f"[PASS] 4. JSONL audit log verified ({len(parsed)} valid JSON records written).")


if __name__ == "__main__":
    run_verification()