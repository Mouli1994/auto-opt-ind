"""Tests for  YAML configuration loading and environment settings."""

from pathlib import Path

from auto_opt_ind.cli import _update_env_var
from auto_opt_ind.config import load_config


def test_load_nifty_strategy_yaml() -> None:
    cfg_path = Path(__file__).resolve().parents[1] / "config" / "nifty_strategy.yaml"
    cfg = load_config(cfg_path)

    assert cfg.underlying.symbol == "NIFTY"
    assert cfg.underlying.instrument_key == "NSE_INDEX|Nifty 50"
    assert cfg.underlying.lot_size == 75
    assert cfg.risk.initial_capital == 500_000.0
    assert cfg.gate.mode == "passthrough"


def test_update_env_var(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("UPSTOX_API_KEY=abc\nUPSTOX_ACCESS_TOKEN=old\n", encoding="utf-8")

    _update_env_var(env_file, "UPSTOX_ACCESS_TOKEN", "new_token")
    _update_env_var(env_file, "EXTRA_KEY", "123")

    content = env_file.read_text(encoding="utf-8")
    assert "UPSTOX_API_KEY=abc" in content
    assert "UPSTOX_ACCESS_TOKEN=new_token" in content
    assert "UPSTOX_ACCESS_TOKEN=old" not in content
    assert "EXTRA_KEY=123" in content
