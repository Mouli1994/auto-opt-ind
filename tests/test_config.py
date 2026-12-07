"""Tests for  YAML configuration loading and environment settings."""

from pathlib import Path

from auto_opt_ind.config import load_config


def test_load_nifty_strategy_yaml() -> None:
    cfg_path = Path(__file__).resolve().parents[1] / "config" / "nifty_strategy.yaml"
    cfg = load_config(cfg_path)

    assert cfg.underlying.symbol == "NIFTY"
    assert cfg.underlying.instrument_key == "NSE_INDEX|Nifty 50"
    assert cfg.underlying.lot_size == 75
    assert cfg.risk.initial_capital == 500_000.0
    assert cfg.gate.mode == "passthrough"
