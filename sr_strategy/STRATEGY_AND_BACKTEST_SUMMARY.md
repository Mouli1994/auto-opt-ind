# NIFTY S/R Strategy & Backtest Summary

**Repository:** `auto-opt-ind` (`sr_strategy/`)  
**Generated:** 2026-12-25  
**Market & Data Source:** Upstox API (NIFTY 50 Spot `NSE_INDEX|Nifty 50`, 12 expired monthly NIFTY Futures contracts + active `NSE_FO|58875`, 1-minute bars)

---

## 1. Files Created & Updated

### New Files
| File | Purpose |
|---|---|
| `sr_strategy/run_1y_paper_backtest.py` | 1-year NIFTY Futures replay driver for `paper_runner.py` (`T25`, `T40`, `T55`, `T70`) with prior-day `1d` S/R carryover. |
| `sr_strategy/sr_spot_fut_ladder_backtest.py` | Standalone backtest using **NIFTY 50 Spot** for signals + **NIFTY Futures volume** for RVOL, 5m bar confirmation, `0.05` tick rounding, dynamic 8% trailing ladder (`SL`, `SL_TRAIL_T1`, `SL_TRAIL_T2`, `SL_TRAIL_T3`, `TARGET`, `SQUAREOFF`), `10:00–15:00` IST window, and `EMA9` proximity filter (`0.15%`). |
| `sr_strategy/compare_5_strategies_1y.py` | 1-year comparison runner testing 5 strategies (Futures EMA+RSI + 4 ATM Options variants with/without EMA & RSI). |
| `sr_strategy/live_5strat/auth_auto.py` | Automated Upstox token check + headless Playwright/TOTP token rotation adapted from `laya-trades/auth_auto.py`. |
| `sr_strategy/live_5strat/store.py` | SQLite persistence for live open positions, historical closed trades, and per-strategy stats. |
| `sr_strategy/live_5strat/engine.py` | Runs all 5 strategies simultaneously in live paper-trading mode against real Upstox spot, futures volume, and ATM weekly option chain LTP. |
| `sr_strategy/live_5strat/server.py` | Local HTTP server (default port `8780`) exposing `/api/state` and `/api/trades`. |
| `sr_strategy/live_5strat/dashboard.html` | Dark-theme live web dashboard showing market telemetry, 5 strategy KPI cards, open positions, and filterable historical trades. |

### Existing File Changes
- `sr_strategy/paper_runner.py`
  - Changed `allow_opening_bell: bool = True` → `False` (line 115).
  - Updated `hard_entry_cutoff` comparison on line 565 to enforce entries strictly after `09:45` IST.
- `manual input codes/find_nifty_keys.py`
  - Replaced `urllib.request.urlopen` with `requests.get` to fix Cloudflare `403 Forbidden`.
- `src/auto_opt_ind/cli.py`
  - Added `auto-opt-ind auth --listen` local callback server to capture `?code=...` and auto-update `.env`.

---

## 2. Backtest Results — `paper_runner.py` (1-Year NIFTY Futures)

**Window:** `2025-12-22` to `2026-12-22` (`248` trading days)  
**Rules:** `stop_pts=25`, `trail_activation_pts=40`, `trail_offset_pts=15`, `qty=65`, `fees≈₹145/trade`, `allow_opening_bell=False`

| Target (`target_pts`) | Trades | Wins | Win Rate | `TARGET` | `TRAIL` | `STOP` | `SQ` | Gross PnL | Fees | Net PnL |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **25** | 315 | 161 | **51.11%** | 160 | 0 | 152 | 3 | **₹+1,820.00** | ₹45,675.00 | **₹-43,855.00** |
| **40** | 294 | 114 | 38.78% | 110 | 0 | 177 | 7 | ₹-9,464.00 | ₹42,630.00 | ₹-52,094.00 |
| **55** | 238 | 92 | 38.66% | 27 | 64 | 145 | 2 | ₹-21,300.50 | ₹34,510.00 | ₹-55,810.50 |
| *70 (baseline)* | *220* | *84* | *38.18%* | *8* | *75* | *135* | *2* | *₹-24,563.50* | *₹31,900.00* | *₹-56,463.50* |

**Key Findings:**
- Tightening `target_pts` to `25` made gross PnL slightly positive (`₹+1,820.00`, `51.11%` win rate), but futures fees (`₹45,675.00`) turned net PnL negative.
- `T25` and `T40` never triggered trailing stops because `trail_activation_pts = 40`.
- **CSV Reports:** `sr_strategy/runs/backtest_1y/target_comparison_1y.csv`, `daily_report_1y_t{25,40,55}.csv`, `all_trades_1y_t{25,40,55}.csv`.

---

## 3. Backtest Progression — Spot + Futures Volume Ladder (`sr_spot_fut_ladder_backtest.py`)

**Window:** `2025-12-25` to `2026-12-25` (`247` trading days)  
**Scaled Futures Ladder:** `SL -0.10%` (~25 pts), `T1/T2/T3 +0.10%/+0.20%/+0.30%`, `pre_t1 +0.08%`, `98% of T3 → target +0.50%`, dynamic `0.08%` trail from peak, `0.05` tick rounding. Headroom cap disabled.

| Iteration | Trades | Win Rate | Gross PnL | Fees | Net PnL |
|---|---:|---:|---:|---:|---:|
| Baseline (`09:45–15:00`, no EMA filter) | 209 | 45.45% | ₹-32,695.00 | ₹30,305.00 | ₹-63,000.00 |
| Shift entry to `10:00–15:00` | 208 | 47.12% | ₹-22,714.25 | ₹30,160.00 | ₹-52,874.25 |
| **`10:00–15:00` + `EMA9` proximity filter (`0.15%`)** | **45** | **40.00%** | **₹-471.25** | **₹6,525.00** | **₹-6,996.25** |

**Why `SL` and `SL_TRAIL_T1` didn't cancel out:**
- `SL` loses the full `-0.10%` (`~25 pts`) + fees ≈ **`₹-1,761` avg**.
- `SL_TRAIL_T1` is a *trailing stop* (not a fixed target), exiting on average at `~+8.6 pts` gross ≈ **`₹+417` avg net**.

**Why shifting from `09:45` to `10:00` helped:**
- `09:45–09:59` produced `101` of `209` trades with a `48.51%` SL rate (`₹-44,463.75`, **70.6% of total loss**).

**Why the `EMA9` proximity filter (`0.15%`) had the biggest impact:**
- Cut choppy entries from `208` → `45` trades, reducing 1-year net loss by **86.8%** (`₹-52,874` → `₹-6,996`).

**CSV Reports:** `sr_strategy/runs/backtest_1y_v2/daily_report_1y_v2.csv`, `all_trades_1y_v2.csv`.

---

## 4. 5-Strategy Comparison — Futures vs. ATM Options (`compare_5_strategies_1y.py`)

**Window:** `2025-12-25` to `2026-12-25` (`247` trading days)  
**Fees Modeled:** Futures `₹145/trade`, Options `₹55/trade`  
**Options Ladder:** Full premium `%` ladder (`SL -10%`, `T1 +10%`, `pre_t1 +8% → SL 8% below peak`, `T2 +20%`, `T3 +30%`, `98% of T3 → target +50%`, dynamic `8%` trail).  
**Filters:** `EMA9` proximity `0.15%`; `RSI14` skips `LONG` at `RSI >= 70` and `SHORT` at `RSI <= 25`.

| Strategy | Mode | EMA Filter | RSI Filter | Trades | Win Rate | Gross PnL | Fees | Net PnL |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `1_fut_ema_rsi` | FUTURES | True | True | 16 | 31.25% | ₹-7,855.25 | ₹2,320.00 | ₹-10,175.25 |
| `2_opt_none` | OPTIONS | False | False | 210 | 41.90% | ₹-14,081.96 | ₹11,550.00 | ₹-25,631.96 |
| `3_opt_rsi_only` | OPTIONS | False | True | 200 | 43.00% | ₹-11,679.63 | ₹11,000.00 | ₹-22,679.63 |
| **`4_opt_ema_only`** | **OPTIONS** | **True** | **False** | **45** | **40.00%** | **₹+11,479.19** | **₹2,475.00** | **₹+9,004.19** |
| `5_opt_ema_rsi` | OPTIONS | True | True | 17 | 29.41% | ₹-3,095.17 | ₹935.00 | ₹-4,030.17 |

**Key Takeaways:**
1. **`4_opt_ema_only` is the only net-profitable strategy (`₹+9,004.19`).**
2. **EMA proximity filtering is essential** (flipped options from `₹-25,632` → `₹+9,004`).
3. **Blocking RSI extremes hurts breakout momentum** (`45` → `17` trades, turning `4_opt_ema_only` negative).
4. **Assumption note:** Historical ATM option premiums in this comparison were modeled via Black-Scholes (`IV = 14%`, `r = 6.5%`, Tuesday weekly expiry) from actual 1-minute NIFTY 50 spot bars. Live forward paper testing uses real Upstox option chain LTP.

**CSV Report:** `sr_strategy/runs/backtest_1y_v2/compare_5_strategies_1y.csv`.

---

## 5. Live 5-Strategy Paper Runner & Dashboard

### Start Command
```powershell
.\.venv\Scripts\python.exe sr_strategy\live_5strat\server.py --port 8780 --poll-seconds 10
```
Open **http://127.0.0.1:8780/** in your browser.

### Automated Token Rotation (Optional)
Add to `.env`:
```env
UPSTOX_USER_MOBILE=your_mobile
UPSTOX_USER_PIN=your_pin
UPSTOX_TOTP_KEY=your_totp_secret
```
Install optional dependencies:
```powershell
.\.venv\Scripts\python.exe -m pip install playwright pyotp
.\.venv\Scripts\python.exe -m playwright install chromium
```

### Live Verification Status
- Verified `/api/state` on `http://127.0.0.1:8780/api/state` returned `token_status: "VALID"`.
- Outside market hours / holidays (e.g., `2026-12-25` Christmas), `status` displays `ERROR` with `No intraday 1m candles returned yet.` and switches to `RUNNING` automatically when NSE opens at `09:15 IST`.
