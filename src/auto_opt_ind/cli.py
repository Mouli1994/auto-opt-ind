"""Command-line interface for running NIFTY paper trading and checking portfolio status."""

from __future__ import annotations

import argparse
import logging
from dataclasses import replace
from datetime import date
from pathlib import Path

from auto_opt_ind.brokers.paper_broker import PaperBroker
from auto_opt_ind.brokers.storage import PaperLedgerStore
from auto_opt_ind.config import AppConfig, load_config, load_env_settings
from auto_opt_ind.data.mock_feed import MockNiftyDataProvider
from auto_opt_ind.data.upstox_client import (
    UpstoxDataProvider,
    build_login_url,
    exchange_code_for_token,
)
from auto_opt_ind.engine import CycleReport, TradingEngine
from auto_opt_ind.gates.base import PassThroughGate, SignalGate
from auto_opt_ind.gates.laya_gate import LayaGate


def _build_gate(cfg: AppConfig) -> SignalGate:
    if cfg.gate.mode.strip().lower() == "laya":
        return LayaGate(
            model_id=cfg.gate.model_id,
            min_confidence=cfg.gate.min_confidence,
        )
    return PassThroughGate()


def _print_report(idx: int, report: CycleReport) -> None:
    iv_str = f"{report.atm_iv:.2f}%" if report.atm_iv is not None else "N/A"
    print(
        f"[Cycle {idx}] {report.timestamp.strftime('%Y-%m-%d %H:%M:%S')} | "
        f"Expiry={report.expiry_date} | Spot={report.spot_price:.2f} | "
        f"PCR={report.pcr_oi:.2f} | ATM_IV={iv_str}"
    )
    print(f"  Entry: {report.entry_status}")
    for closed in report.closed_positions:
        net = closed.realized_pnl - closed.total_charges
        print(
            f"  Closed {closed.strategy_id} ({closed.strategy_name}) -> "
            f"Net PnL: INR {net:,.2f} | Reason: {closed.close_reason}"
        )
    if report.account is not None:
        acc = report.account
        print(
            f"  Account: Equity=INR {acc.equity:,.2f} | Realized={acc.realized_pnl:,.2f} | "
            f"Unrealized={acc.unrealized_pnl:,.2f} | Charges={acc.total_charges:,.2f} | "
            f"Open={acc.open_positions_count} | TradesToday={acc.trades_today}"
        )


def _cmd_run(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.ignore_hours:
        cfg = replace(cfg, session=replace(cfg.session, enforce_market_hours=False))

    env = load_env_settings()
    db_path = args.db or env.paper_db_path
    store = PaperLedgerStore(db_path=db_path, initial_capital=cfg.risk.initial_capital)

    try:
        broker = PaperBroker(risk_config=cfg.risk, store=store)
        if args.mode == "mock":
            # Build a multi-step synthetic spot path so mock sessions exercise entry & MTM.
            base = args.spot
            spot_steps = [
                base,
                base + 45.0,
                base + 95.0,
                base + 140.0,
                base + 175.0,
                base + 120.0,
            ]
            data_provider = MockNiftyDataProvider(
                initial_spot=base,
                spot_steps=spot_steps,
                pcr_bias=args.pcr,
                lot_size=cfg.underlying.lot_size,
                strike_step=cfg.underlying.strike_step,
            )
            if args.ignore_hours is False and args.mode == "mock":
                cfg = replace(cfg, session=replace(cfg.session, enforce_market_hours=False))
        else:
            data_provider = UpstoxDataProvider(
                access_token=env.upstox_access_token,
                underlying_symbol=cfg.underlying.symbol,
                default_lot_size=cfg.underlying.lot_size,
            )

        engine = TradingEngine(
            config=cfg,
            data_provider=data_provider,
            broker=broker,
            gate=_build_gate(cfg),
        )
        expiry = date.fromisoformat(args.expiry) if args.expiry else None
        reports = engine.run_loop(
            cycles=args.cycles,
            interval_seconds=args.interval,
            expiry_date=expiry,
        )
        for idx, report in enumerate(reports, start=1):
            _print_report(idx, report)
    finally:
        store.close()
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    env = load_env_settings()
    db_path = args.db or env.paper_db_path
    if not Path(db_path).exists():
        print(f"No paper trading database found at {db_path}. Run a session first.")
        return 0

    store = PaperLedgerStore(db_path=db_path, initial_capital=cfg.risk.initial_capital)
    try:
        acc = store.get_account_summary()
        print("=== Paper Trading Account ===")
        print(f"Initial Capital : INR {acc.initial_capital:,.2f}")
        print(f"Equity          : INR {acc.equity:,.2f}")
        print(f"Realized PnL    : INR {acc.realized_pnl:,.2f}")
        print(f"Unrealized PnL  : INR {acc.unrealized_pnl:,.2f}")
        print(f"Total Charges   : INR {acc.total_charges:,.2f}")
        print(f"Open Strategies : {acc.open_positions_count}")
        print(f"Trades Today    : {acc.trades_today}")

        open_strats = store.load_strategies(status="OPEN")
        if open_strats:
            print("\n=== Open Strategies ===")
            for s in open_strats:
                print(
                    f"- {s.strategy_id} | {s.strategy_name} | Exp={s.expiry_date} | "
                    f"Net U-PnL=INR {s.net_unrealized_pnl:,.2f}"
                )
                for leg in s.legs:
                    print(
                        f"    {leg.side.value:4s} {leg.quantity:4d} {leg.trading_symbol} "
                        f"@ {leg.entry_price:.2f} (LTP {leg.current_price:.2f})"
                    )

        closed_strats = store.load_strategies(status="CLOSED")
        if closed_strats:
            print("\n=== Recent Closed Strategies ===")
            for s in closed_strats[:10]:
                net = s.realized_pnl - s.total_charges
                print(
                    f"- {s.strategy_id} | {s.strategy_name} | Net PnL=INR {net:,.2f} | "
                    f"Reason={s.close_reason}"
                )
    finally:
        store.close()
    return 0


def _cmd_check_chain(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    env = load_env_settings()
    provider = UpstoxDataProvider(
        access_token=env.upstox_access_token,
        underlying_symbol=cfg.underlying.symbol,
        default_lot_size=cfg.underlying.lot_size,
    )
    expiries = provider.list_expiries(cfg.underlying.instrument_key)
    target_expiry = date.fromisoformat(args.expiry) if args.expiry else expiries[0]
    chain = provider.get_option_chain(cfg.underlying.instrument_key, target_expiry)
    atm = chain.atm_strike or chain.spot_price
    print(
        f"NIFTY Spot={chain.spot_price:.2f} | Expiry={chain.expiry_date} | "
        f"ATM={atm} | PCR(OI)={chain.pcr_oi:.2f}"
    )
    print(f"{'Strike':>8} | {'CE LTP':>8} {'CE OI':>10} {'CE d':>7} | {'PE LTP':>8} {'PE OI':>10} {'PE d':>7}")
    print("-" * 74)
    for row in chain.strikes:
        if abs(row.strike_price - atm) <= args.range_points:
            ce_ltp = f"{row.call.ltp:.2f}" if row.call else "-"
            ce_oi = f"{row.call.oi:,}" if row.call else "-"
            ce_d = f"{row.call.greeks.delta:.2f}" if row.call else "-"
            pe_ltp = f"{row.put.ltp:.2f}" if row.put else "-"
            pe_oi = f"{row.put.oi:,}" if row.put else "-"
            pe_d = f"{row.put.greeks.delta:.2f}" if row.put else "-"
            print(
                f"{row.strike_price:8.0f} | {ce_ltp:>8} {ce_oi:>10} {ce_d:>7} | "
                f"{pe_ltp:>8} {pe_oi:>10} {pe_d:>7}"
            )
    return 0


def _update_env_var(env_path: Path, key: str, value: str) -> None:
    """Insert or update KEY=VALUE in a .env file while preserving other lines."""
    lines: list[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()

    prefix = f"{key}="
    updated = False
    new_lines: list[str] = []
    for line in lines:
        if line.startswith(prefix):
            new_lines.append(f"{key}={value}")
            updated = True
        else:
            new_lines.append(line)
    if not updated:
        new_lines.append(f"{key}={value}")

    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def _wait_for_oauth_code(redirect_uri: str, timeout_seconds: int = 180) -> str:
    """Start a one-shot local HTTP server to capture Upstox's OAuth ?code= callback."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs, urlparse

    parsed = urlparse(redirect_uri)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8000
    captured: dict[str, str] = {}

    class _CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            qs = parse_qs(urlparse(self.path).query)
            code_vals = qs.get("code")
            if code_vals:
                captured["code"] = code_vals[0]
                body = b"Upstox login successful! You can close this tab."
                self.send_response(200)
            else:
                body = b"Missing ?code= parameter in callback."
                self.send_response(400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = HTTPServer((host, port), _CallbackHandler)
    server.timeout = timeout_seconds
    try:
        server.handle_request()
    finally:
        server.server_close()

    if "code" not in captured:
        raise SystemExit(f"Timed out or did not receive ?code= on {redirect_uri}.")
    return captured["code"]


def _cmd_auth(args: argparse.Namespace) -> int:
    env = load_env_settings()
    if not env.upstox_api_key:
        raise SystemExit("Set UPSTOX_API_KEY in .env first.")

    code = args.code
    if args.listen:
        import webbrowser

        url = build_login_url(api_key=env.upstox_api_key, redirect_uri=env.upstox_redirect_uri)
        print("Opening browser for Upstox login (waiting for callback)...")
        print(url)
        webbrowser.open(url)
        code = _wait_for_oauth_code(env.upstox_redirect_uri)

    if code:
        if not env.upstox_api_secret:
            raise SystemExit("Set UPSTOX_API_SECRET in .env to exchange an auth code.")
        payload = exchange_code_for_token(
            code=code,
            api_key=env.upstox_api_key,
            api_secret=env.upstox_api_secret,
            redirect_uri=env.upstox_redirect_uri,
        )
        token = payload.get("access_token")
        if token:
            env_path = Path(args.env_file)
            _update_env_var(env_path, "UPSTOX_ACCESS_TOKEN", str(token))
            print(f"Updated UPSTOX_ACCESS_TOKEN in {env_path}.")
        else:
            print("Access Token Response:")
            print(payload)
        return 0

    url = build_login_url(api_key=env.upstox_api_key, redirect_uri=env.upstox_redirect_uri)
    print("Open this URL in your browser to authorize Upstox:")
    print(url)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="auto-opt-ind",
        description="Autonomous quantitative NIFTY options paper-trading engine for Upstox.",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable info logging.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_p = subparsers.add_parser("run", help="Run paper-trading evaluation cycles.")
    run_p.add_argument("--mode", choices=("mock", "paper"), default="mock")
    run_p.add_argument("--config", default="config/nifty_strategy.yaml")
    run_p.add_argument("--db", default=None, help="Override SQLite paper DB path.")
    run_p.add_argument("--cycles", type=int, default=3)
    run_p.add_argument("--interval", type=float, default=0.0, help="Seconds between cycles.")
    run_p.add_argument("--expiry", default=None, help="Target expiry YYYY-MM-DD.")
    run_p.add_argument("--ignore-hours", action="store_true", help="Bypass IST session window checks.")
    run_p.add_argument("--spot", type=float, default=24500.0, help="Initial NIFTY spot for mock mode.")
    run_p.add_argument("--pcr", type=float, default=1.25, help="Synthetic PCR bias for mock mode.")
    run_p.set_defaults(func=_cmd_run)

    status_p = subparsers.add_parser("status", help="Show paper portfolio and trade ledger.")
    status_p.add_argument("--config", default="config/nifty_strategy.yaml")
    status_p.add_argument("--db", default=None)
    status_p.set_defaults(func=_cmd_status)

    chain_p = subparsers.add_parser("check-chain", help="Fetch and display live Upstox NIFTY chain.")
    chain_p.add_argument("--config", default="config/nifty_strategy.yaml")
    chain_p.add_argument("--expiry", default=None, help="Expiry date YYYY-MM-DD.")
    chain_p.add_argument("--range-points", type=int, default=300, help="Strike range around ATM.")
    chain_p.set_defaults(func=_cmd_check_chain)

    auth_p = subparsers.add_parser("auth", help="Generate Upstox OAuth login URL or exchange code.")
    auth_p.add_argument("--code", default=None, help="Authorization code from redirect callback.")
    auth_p.add_argument(
        "--listen",
        action="store_true",
        help="Start local callback server, capture ?code= automatically, and save token to .env.",
    )
    auth_p.add_argument("--env-file", default=".env", help="Path to .env file to update.")
    auth_p.set_defaults(func=_cmd_auth)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
