"""End-to-end simulation test for TradingEngine in mock paper-trading mode."""

from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from auto_opt_ind.brokers.paper_broker import PaperBroker
from auto_opt_ind.brokers.storage import PaperLedgerStore
from auto_opt_ind.config import AppConfig
from auto_opt_ind.data.mock_feed import MockNiftyDataProvider
from auto_opt_ind.engine import TradingEngine

IST = ZoneInfo("Asia/Kolkata")


def test_trading_engine_e2e_entry_and_target_exit(tmp_path: Path) -> None:
    cfg = AppConfig()
    # Tighten target slightly so a sharp rally triggers profit-booking inside the test loop.
    cfg = replace(cfg, risk=replace(cfg.risk, target_profit_pct=20.0))

    store = PaperLedgerStore(db_path=tmp_path / "e2e.db", initial_capital=cfg.risk.initial_capital)
    try:
        broker = PaperBroker(risk_config=cfg.risk, store=store)
        provider = MockNiftyDataProvider(
            spot_steps=[24500.0, 24540.0, 24800.0],
            pcr_bias=1.35,
            expiry_date=date(2026, 12, 10),
            start_time=datetime(2026, 12, 7, 10, 0, tzinfo=IST),
        )
        engine = TradingEngine(config=cfg, data_provider=provider, broker=broker)

        reports = engine.run_loop(cycles=3, interval_seconds=0.0, expiry_date=date(2026, 12, 10))
        assert len(reports) == 3
        assert reports[0].opened_position is not None

        # By cycle 3, spot jumped +300 pts -> target profit should trigger exit.
        closed_any = any(len(r.closed_positions) > 0 for r in reports)
        assert closed_any is True

        final_acc = broker.get_account_summary()
        assert final_acc.realized_pnl > 0
    finally:
        store.close()
