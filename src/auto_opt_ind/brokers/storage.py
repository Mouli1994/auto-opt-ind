"""SQLite persistence layer for paper-trading orders, positions, and PnL."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime
from pathlib import Path

from auto_opt_ind.models import (
    AccountSummary,
    OpenLegPosition,
    OptionType,
    OrderFill,
    OrderStatus,
    Side,
    StrategyPosition,
)


class PaperLedgerStore:
    """Persists paper strategies, legs, simulated fills, and account state in SQLite."""

    def __init__(self, db_path: str | Path, initial_capital: float = 500_000.0) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.initial_capital = initial_capital
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        self._conn.close()

    def _init_schema(self) -> None:
        cur = self._conn.cursor()
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS account_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                initial_capital REAL NOT NULL,
                realized_pnl REAL NOT NULL DEFAULT 0.0,
                total_charges REAL NOT NULL DEFAULT 0.0,
                trades_today INTEGER NOT NULL DEFAULT 0,
                last_trade_date TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS strategies (
                strategy_id TEXT PRIMARY KEY,
                strategy_name TEXT NOT NULL,
                expiry_date TEXT NOT NULL,
                opened_at TEXT NOT NULL,
                capital_at_risk REAL NOT NULL,
                peak_pnl REAL NOT NULL DEFAULT 0.0,
                status TEXT NOT NULL,
                closed_at TEXT,
                close_reason TEXT DEFAULT '',
                realized_pnl REAL NOT NULL DEFAULT 0.0,
                total_charges REAL NOT NULL DEFAULT 0.0
            );

            CREATE TABLE IF NOT EXISTS strategy_legs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                strategy_id TEXT NOT NULL,
                instrument_key TEXT NOT NULL,
                trading_symbol TEXT NOT NULL,
                option_type TEXT NOT NULL,
                strike_price REAL NOT NULL,
                expiry_date TEXT NOT NULL,
                side TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                entry_price REAL NOT NULL,
                current_price REAL NOT NULL,
                entry_charges REAL NOT NULL DEFAULT 0.0,
                FOREIGN KEY (strategy_id) REFERENCES strategies (strategy_id)
            );

            CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY,
                strategy_id TEXT NOT NULL,
                instrument_key TEXT NOT NULL,
                trading_symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                fill_price REAL NOT NULL,
                charges REAL NOT NULL,
                status TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                message TEXT DEFAULT ''
            );
            """
        )
        row = cur.execute("SELECT id FROM account_state WHERE id = 1").fetchone()
        if row is None:
            cur.execute(
                """
                INSERT INTO account_state (id, initial_capital, realized_pnl, total_charges, trades_today, last_trade_date)
                VALUES (1, ?, 0.0, 0.0, 0, '')
                """,
                (self.initial_capital,),
            )
        self._conn.commit()

    def _ensure_trade_day(self, trade_day: date) -> None:
        day_str = trade_day.isoformat()
        row = self._conn.execute(
            "SELECT last_trade_date FROM account_state WHERE id = 1"
        ).fetchone()
        if row and row["last_trade_date"] != day_str:
            self._conn.execute(
                "UPDATE account_state SET trades_today = 0, last_trade_date = ? WHERE id = 1",
                (day_str,),
            )
            self._conn.commit()

    def save_opened_strategy(
        self,
        position: StrategyPosition,
        fills: list[OrderFill],
        trade_date: date,
    ) -> None:
        self._ensure_trade_day(trade_date)
        cur = self._conn.cursor()
        cur.execute(
            """
            INSERT INTO strategies (
                strategy_id, strategy_name, expiry_date, opened_at,
                capital_at_risk, peak_pnl, status, total_charges
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                position.strategy_id,
                position.strategy_name,
                position.expiry_date.isoformat(),
                position.opened_at.isoformat(),
                position.capital_at_risk,
                position.peak_pnl,
                position.status,
                position.total_charges,
            ),
        )
        for leg in position.legs:
            cur.execute(
                """
                INSERT INTO strategy_legs (
                    strategy_id, instrument_key, trading_symbol, option_type,
                    strike_price, expiry_date, side, quantity, entry_price,
                    current_price, entry_charges
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    position.strategy_id,
                    leg.instrument_key,
                    leg.trading_symbol,
                    leg.option_type.value,
                    leg.strike_price,
                    leg.expiry_date.isoformat(),
                    leg.side.value,
                    leg.quantity,
                    leg.entry_price,
                    leg.current_price,
                    leg.entry_charges,
                ),
            )
        for fill in fills:
            self._insert_fill(cur, fill)

        cur.execute(
            """
            UPDATE account_state
            SET total_charges = total_charges + ?,
                trades_today = trades_today + 1,
                last_trade_date = ?
            WHERE id = 1
            """,
            (position.total_charges, trade_date.isoformat()),
        )
        self._conn.commit()

    def _insert_fill(self, cur: sqlite3.Cursor, fill: OrderFill) -> None:
        cur.execute(
            """
            INSERT INTO orders (
                order_id, strategy_id, instrument_key, trading_symbol,
                side, quantity, fill_price, charges, status, timestamp, message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                fill.order_id,
                fill.strategy_id,
                fill.instrument_key,
                fill.trading_symbol,
                fill.side.value,
                fill.quantity,
                fill.fill_price,
                fill.charges,
                fill.status.value,
                fill.timestamp.isoformat(),
                fill.message,
            ),
        )

    def update_mtm(self, position: StrategyPosition) -> None:
        cur = self._conn.cursor()
        cur.execute(
            "UPDATE strategies SET peak_pnl = ? WHERE strategy_id = ?",
            (position.peak_pnl, position.strategy_id),
        )
        for leg in position.legs:
            cur.execute(
                """
                UPDATE strategy_legs
                SET current_price = ?
                WHERE strategy_id = ? AND instrument_key = ? AND side = ?
                """,
                (leg.current_price, position.strategy_id, leg.instrument_key, leg.side.value),
            )
        self._conn.commit()

    def save_closed_strategy(
        self,
        position: StrategyPosition,
        exit_fills: list[OrderFill],
        exit_charges: float,
    ) -> None:
        cur = self._conn.cursor()
        cur.execute(
            """
            UPDATE strategies
            SET status = 'CLOSED',
                closed_at = ?,
                close_reason = ?,
                realized_pnl = ?,
                total_charges = ?
            WHERE strategy_id = ?
            """,
            (
                position.closed_at.isoformat() if position.closed_at else "",
                position.close_reason,
                position.realized_pnl,
                position.total_charges,
                position.strategy_id,
            ),
        )
        for leg in position.legs:
            cur.execute(
                """
                UPDATE strategy_legs
                SET current_price = ?
                WHERE strategy_id = ? AND instrument_key = ? AND side = ?
                """,
                (leg.current_price, position.strategy_id, leg.instrument_key, leg.side.value),
            )
        for fill in exit_fills:
            self._insert_fill(cur, fill)

        cur.execute(
            """
            UPDATE account_state
            SET realized_pnl = realized_pnl + ?,
                total_charges = total_charges + ?
            WHERE id = 1
            """,
            (position.realized_pnl, exit_charges),
        )
        self._conn.commit()

    def load_strategies(self, status: str | None = None) -> list[StrategyPosition]:
        query = "SELECT * FROM strategies"
        params: tuple[str, ...] = ()
        if status is not None:
            query += " WHERE status = ?"
            params = (status,)
        query += " ORDER BY opened_at DESC"

        rows = self._conn.execute(query, params).fetchall()
        strategies: list[StrategyPosition] = []
        for row in rows:
            leg_rows = self._conn.execute(
                "SELECT * FROM strategy_legs WHERE strategy_id = ? ORDER BY id ASC",
                (row["strategy_id"],),
            ).fetchall()
            legs = [
                OpenLegPosition(
                    instrument_key=lr["instrument_key"],
                    trading_symbol=lr["trading_symbol"],
                    option_type=OptionType(lr["option_type"]),
                    strike_price=float(lr["strike_price"]),
                    expiry_date=date.fromisoformat(lr["expiry_date"]),
                    side=Side(lr["side"]),
                    quantity=int(lr["quantity"]),
                    entry_price=float(lr["entry_price"]),
                    current_price=float(lr["current_price"]),
                    entry_charges=float(lr["entry_charges"]),
                )
                for lr in leg_rows
            ]
            strategies.append(
                StrategyPosition(
                    strategy_id=row["strategy_id"],
                    strategy_name=row["strategy_name"],
                    expiry_date=date.fromisoformat(row["expiry_date"]),
                    opened_at=datetime.fromisoformat(row["opened_at"]),
                    legs=legs,
                    capital_at_risk=float(row["capital_at_risk"]),
                    peak_pnl=float(row["peak_pnl"]),
                    status=row["status"],
                    closed_at=datetime.fromisoformat(row["closed_at"]) if row["closed_at"] else None,
                    close_reason=row["close_reason"] or "",
                    realized_pnl=float(row["realized_pnl"]),
                    total_charges=float(row["total_charges"]),
                )
            )
        return strategies

    def load_recent_orders(self, limit: int = 20) -> list[OrderFill]:
        rows = self._conn.execute(
            "SELECT * FROM orders ORDER BY timestamp DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            OrderFill(
                order_id=r["order_id"],
                instrument_key=r["instrument_key"],
                trading_symbol=r["trading_symbol"],
                side=Side(r["side"]),
                quantity=int(r["quantity"]),
                fill_price=float(r["fill_price"]),
                charges=float(r["charges"]),
                status=OrderStatus(r["status"]),
                timestamp=datetime.fromisoformat(r["timestamp"]),
                strategy_id=r["strategy_id"],
                message=r["message"] or "",
            )
            for r in rows
        ]

    def get_account_summary(self, as_of_date: date | None = None) -> AccountSummary:
        if as_of_date is not None:
            self._ensure_trade_day(as_of_date)

        acc = self._conn.execute("SELECT * FROM account_state WHERE id = 1").fetchone()
        open_positions = self.load_strategies(status="OPEN")
        unrealized = sum(p.unrealized_pnl for p in open_positions)
        initial = float(acc["initial_capital"])
        realized = float(acc["realized_pnl"])
        charges = float(acc["total_charges"])
        available_cash = initial + realized - charges

        return AccountSummary(
            initial_capital=initial,
            available_cash=available_cash,
            realized_pnl=realized,
            unrealized_pnl=unrealized,
            total_charges=charges,
            open_positions_count=len(open_positions),
            trades_today=int(acc["trades_today"]),
        )
