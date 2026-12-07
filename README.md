# auto-opt-ind

Autonomous quantitative **NIFTY** options paper-trading engine for **Upstox**, designed with a clean hybrid architecture:

- **Quantitative Rule Engine (Pure Python):** Deterministic evaluation of session windows, DTE, Open Interest / volume / bid-ask spread liquidity, ATM IV bounds, PCR-driven directional/neutral bias, delta-based strike selection (`bull_call_spread`, `bear_put_spread`, `iron_condor`, `short_strangle`, `long_ce`, `long_pe`), and stop-loss / target / trailing-stop / daily kill-switch exits.
- **Local Paper Broker (`PaperBroker` + SQLite):** Simulates bid/ask fills with configurable slippage and Indian F&O charges (brokerage, STT, exchange fees, GST), tracks live MTM PnL, and persists positions and orders to SQLite.
- **Upstox API Integration:** Fetches NIFTY option contracts and live option chains (spot, LTP, OI, IV, Greeks) via Upstox REST API v2, with an optional `UpstoxSandboxBroker` for order-payload testing and a guarded `UpstoxLiveBroker` placeholder disabled by default.
- **Pluggable Qualitative Gate (Laya-Ready):** Runs with `PassThroughGate` in Phase 1 (pure quantitative), and includes `LayaGate` for Phase 2 when you want to filter trades against unstructured news/macro headlines using `convaiinnovations/laya`.

## Quickstart (Offline Mock Paper Trading)

1. Create and activate a virtual environment:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -e ".[dev]"
   ```

2. Run a simulated NIFTY paper-trading session (no Upstox token required):
   ```powershell
   auto-opt-ind run --mode mock --cycles 5 --spot 24500 --pcr 1.25
   ```

3. Inspect your persisted paper portfolio and trade ledger:
   ```powershell
   auto-opt-ind status
   ```

## Live-Data Paper Trading with Upstox

1. Copy `.env.example` to `.env` and fill in your Upstox app credentials:
   ```powershell
   Copy-Item .env.example .env
   ```

2. Generate an OAuth login URL and exchange the callback code for your daily `UPSTOX_ACCESS_TOKEN`:
   ```powershell
   auto-opt-ind auth
   auto-opt-ind auth --code YOUR_CALLBACK_CODE
   ```

3. Verify live NIFTY option chain retrieval:
   ```powershell
   auto-opt-ind check-chain
   ```

4. Run paper trading against live Upstox option chain data:
   ```powershell
   auto-opt-ind run --mode paper --cycles 20 --interval 15
   ```

## Configuration

Edit [config/nifty_strategy.yaml](config/nifty_strategy.yaml) to customize:
- **Session rules:** IST entry window, intraday square-off time
- **Liquidity filters:** DTE window, minimum OI, volume, max bid-ask spread %, LTP bounds
- **Signal & strike selection:** PCR thresholds, target long/short deltas, wing width, strategy per bias
- **Risk limits:** initial paper capital, lots per trade, max daily loss kill switch, stop-loss %, target %, trailing stop %, slippage, and charges
- **Qualitative gate:** `gate.mode: passthrough` (Phase 1) or `gate.mode: laya` (Phase 2)

## Running Tests

```powershell
pytest
```
