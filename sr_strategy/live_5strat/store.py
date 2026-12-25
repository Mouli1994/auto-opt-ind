from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any


class Live5StratStore:
    """SQLite persistence for live open positions and historical closed trades."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS open_positions (
                strategy_id TEXT PRIMARY KEY,
                mode TEXT NOT NULL,
                side TEXT NOT NULL,
                symbol TEXT NOT NULL,
                instrument_key TEXT NOT NULL,
                zone TEXT NOT NULL,
                entry_ts TEXT NOT NULL,
                entry_px REAL NOT NULL,
                current_px REAL NOT NULL,
                stop_px REAL NOT NULL,
                target_px REAL NOT NULL,
                stage TEXT NOT NULL,
                qty INTEGER NOT NULL,
                unrealized_pnl REAL NOT NULL,
                peak_px REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS trades (
                trade_id TEXT PRIMARY KEY,
                session_date TEXT NOT NULL,
                strategy_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                side TEXT NOT NULL,
                symbol TEXT NOT NULL,
                zone TEXT NOT NULL,
                entry_ts TEXT NOT NULL,
                exit_ts TEXT NOT NULL,
                entry_px REAL NOT NULL,
                exit_px REAL NOT NULL,
                qty INTEGER NOT NULL,
                exit_reason TEXT NOT NULL,
                gross_pnl_inr REAL NOT NULL,
                est_fees_inr REAL NOT NULL,
                net_pnl_inr REAL NOT NULL
            );
            """
        )
        self._conn.commit()

    def upsert_open_position(self, row: dict[str, Any]) -> None:
        self._conn.execute(
            """
            INSERT INTO open_positions (
                strategy_id, mode, side, symbol, instrument_key, zone,
                entry_ts, entry_px, current_px, stop_px, target_px,
                stage, qty, unrealized_pnl, peak_px
            ) VALUES (
                :strategy_id, :mode, :side, :symbol, :instrument_key, :zone,
                :entry_ts, :entry_px, :current_px, :stop_px, :target_px,
                :stage, :qty, :unrealized_pnl, :peak_px
            )
            ON CONFLICT(strategy_id) DO UPDATE SET
                current_px=excluded.current_px,
                stop_px=excluded.stop_px,
                target_px=excluded.target_px,
                stage=excluded.stage,
                unrealized_pnl=excluded.unrealized_pnl,
                peak_px=excluded.peak_px
            """,
            row,
        )
        self._conn.commit()

    def delete_open_position(self, strategy_id: str) -> None:
        self._conn.execute("DELETE FROM open_positions WHERE strategy_id = ?", (strategy_id,))
        self._conn.commit()

    def record_trade(self, row: dict[str, Any]) -> None:
        self._conn.execute(
            """
            INSERT OR REPLACE INTO trades (
                trade_id, session_date, strategy_id, mode, side, symbol, zone,
                entry_ts, exit_ts, entry_px, exit_px, qty, exit_reason,
                gross_pnl_inr, est_fees_inr, net_pnl_inr
            ) VALUES (
                :trade_id, :session_date, :strategy_id, :mode, :side, :symbol, :zone,
                :entry_ts, :exit_ts, :entry_px, :exit_px, :qty, :exit_reason,
                :gross_pnl_inr, :est_fees_inr, :net_pnl_inr
            )
            """,
            row,
        )
        self._conn.commit()

    def get_open_positions(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM open_positions ORDER BY entry_ts DESC").fetchall()
        return [dict(r) for r in rows]

    def get_trades(self, strategy_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        if strategy_id and strategy_id != "ALL":
            rows = self._conn.execute(
                "SELECT * FROM trades WHERE strategy_id = ? ORDER BY exit_ts DESC LIMIT ?",
                (strategy_id, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM trades ORDER BY exit_ts DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_strategy_stats(self, strategy_ids: list[str]) -> list[dict[str, Any]]:
        stats: list[dict[str, Any]] = []
        for sid in strategy_ids:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS trades,
                    SUM(CASE WHEN net_pnl_inr > 0 THEN 1 ELSE 0 END) AS wins,
                    COALESCE(SUM(gross_pnl_inr), 0.0) AS gross_pnl,
                    COALESCE(SUM(est_fees_inr), 0.0) AS fees,
                    COALESCE(SUM(net_pnl_inr), 0.0) AS net_pnl
                FROM trades WHERE strategy_id = ?
                """,
                (sid,),
            ).fetchone()
            t = int(row["trades"] or 0)
            w = int(row["wins"] or 0)
            stats.append(
                {
                    "strategy_id": sid,
                    "trades": t,
                    "wins": w,
                    "win_rate_pct": round((w / t) * 100.0, 2) if t else 0.0,
                    "gross_pnl": round(float(row["gross_pnl"] or 0.0), 2),
                    "fees": round(float(row["fees"] or 0.0), 2),
                    "net_pnl": round(float(row["net_pnl"] or 0.0), 2),
                }
            )
        return stats
