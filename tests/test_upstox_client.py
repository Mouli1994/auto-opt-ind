"""Tests for UpstoxDataProvider option contract & chain parsing using mock HTTP responses."""

from datetime import date

from auto_opt_ind.data.upstox_client import UpstoxDataProvider


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self) -> dict:
        return self._payload


class _FakeSession:
    def get(self, url: str, headers: dict, params: dict, timeout: float) -> _FakeResponse:
        assert "Bearer test-token" == headers["Authorization"]
        if url.endswith("/option/contract"):
            return _FakeResponse(
                200,
                {
                    "status": "success",
                    "data": [
                        {
                            "instrument_key": "NSE_FO|111",
                            "trading_symbol": "NIFTY26DEC24500CE",
                            "expiry": "2026-12-10",
                            "lot_size": 75,
                        },
                        {
                            "instrument_key": "NSE_FO|222",
                            "trading_symbol": "NIFTY26DEC24500PE",
                            "expiry": "2026-12-10",
                            "lot_size": 75,
                        },
                    ],
                },
            )
        if url.endswith("/option/chain"):
            return _FakeResponse(
                200,
                {
                    "status": "success",
                    "data": [
                        {
                            "strike_price": 24500,
                            "underlying_spot_price": 24512.4,
                            "call_options": {
                                "instrument_key": "NSE_FO|111",
                                "market_data": {
                                    "ltp": 145.5,
                                    "bid_price": 145.0,
                                    "ask_price": 146.0,
                                    "volume": 50000,
                                    "oi": 1200000,
                                    "prev_oi": 1100000,
                                },
                                "option_greeks": {
                                    "iv": 13.8,
                                    "delta": 0.51,
                                    "theta": -12.4,
                                    "gamma": 0.0012,
                                    "vega": 9.8,
                                },
                            },
                            "put_options": {
                                "instrument_key": "NSE_FO|222",
                                "market_data": {
                                    "ltp": 128.0,
                                    "bid_price": 127.5,
                                    "ask_price": 128.5,
                                    "volume": 60000,
                                    "oi": 1500000,
                                    "prev_oi": 1400000,
                                },
                                "option_greeks": {
                                    "iv": 14.1,
                                    "delta": -0.49,
                                    "theta": -11.9,
                                    "gamma": 0.0012,
                                    "vega": 9.8,
                                },
                            },
                        }
                    ],
                },
            )
        raise AssertionError(f"Unexpected URL: {url}")


def test_upstox_data_provider_parses_expiries_and_chain() -> None:
    provider = UpstoxDataProvider(access_token="test-token", session=_FakeSession())  # type: ignore[arg-type]
    expiries = provider.list_expiries("NSE_INDEX|Nifty 50")
    assert expiries == [date(2026, 12, 10)]

    chain = provider.get_option_chain("NSE_INDEX|Nifty 50", date(2026, 12, 10))
    assert chain.spot_price == 24512.4
    assert len(chain.strikes) == 1
    row = chain.strikes[0]
    assert row.call is not None and row.call.trading_symbol == "NIFTY26DEC24500CE"
    assert row.call.greeks.delta == 0.51
    assert row.put is not None and row.put.oi == 1_500_000
    assert chain.pcr_oi == 1.25
