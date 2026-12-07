"""Tests for PaperBroker fill simulation, MTM updates, and SQLite persistence."""

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from auto_opt_ind.brokers.paper_broker import PaperBroker
from auto_opt_ind.brokers.storage import PaperLedgerStore
from auto_opt_ind.config import AppConfig
from auto_opt_ind.data.mock_feed import MockNiftyDataProvider
from auto_opt_ind.models import AccountSummary
from auto_opt_ind.rules.engine import QuantitativeRuleEngine

IST = ZoneInfo("Asia/Kolkata")


def test_paper_broker_execute_mtm_and_close(tmp_path: Path) -> None:
    cfg = AppConfig()
    db_path = tmp_path / "paper.db"
    store = PaperLedgerStore(db_path=db_path, initial_capital=cfg.risk.initial_capital)

    try:
        broker = PaperBroker(risk_config=cfg.risk, store=store)
        provider = MockNiftyDataProvider(
            spot_steps=[24500.0, 24750.0],
            pcr_bias=1.35,
            start_time=datetime(2026, 12, 7, 10, 15, tzinfo=IST),
        )
        expiry = provider.list_expiries(cfg.underlying.instrument_key)[0]

        chain_t0 = provider.get_option_chain(cfg.underlying.instrument_key, expiry)
        engine = QuantitativeRuleEngine(cfg)
        eval_res = engine.evaluate_entry(chain_t0, broker.get_account_summary())
        assert eval_res.allowed and eval_res.signal is not None

        opened_pos, entry_fills = broker.execute_signal(eval_res.signal)
        assert len(entry_fills) == 2
        assert opened_pos.total_charges > 0

        acc_open = broker.get_account_summary()
        assert acc_open.open_positions_count == 1
        assert acc_open.trades_today == 1

        # Spot rallies +250 pts -> bull call spread MTM should turn positive
        chain_t1 = provider.get_option_chain(cfg.underlying.instrument_key, expiry)
        broker.mark_to_market(chain_t1)
        reloaded = broker.get_open_positions()[0]
        assert reloaded.unrealized_pnl > 0
        assert reloaded.peak_pnl > 0

        closed_pos, exit_fills = broker.close_strategy(
            strategy_id=opened_pos.strategy_id,
            chain=chain_t1,
            reason="Target test",
        )
        assert len(exit_fills) == 2
        assert closed_pos.status == "CLOSED"
        assert closed_pos.realized_pnl > 0

        acc_final: AccountSummary = broker.get_account_summary()
        assert acc_final.open_positions_count == 0
        assert acc_final.realized_pnl == closed_pos.realized_pnl
        assert acc_final.equity > cfg.risk.initial_capital
    finally:
        store.close()
