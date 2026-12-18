import pandas as pd
import numpy as np

CSV_PATH = r".\trades_12m_ce.csv"
FIXED_CAPITAL = 100_000.0
DEFAULT_QTY = 65  # 1 NIFTY lot; override if you have a qty/lots column

# Map these to your actual CSV column names
COLS = {
    "entry_time": "entry_time",
    "net_pnl": "net_pnl_rs",
    "qty": "qty",                # optional; falls back to DEFAULT_QTY if absent
    "exit_reason": "exit_reason",# optional
    "expiry": "expiry",          # optional
}

def calc_pf(s: pd.Series) -> float:
    gp = s[s > 0].sum()
    gl = -s[s < 0].sum()
    return float(gp / gl) if gl > 0 else np.inf

def max_losing_streak(s: pd.Series) -> int:
    best = cur = 0
    for x in s:
        if x < 0:
            cur += 1
            best = max(best, cur)
        else:
            cur = 0
    return best

def summarize(label: str, s: pd.Series) -> None:
    if s.empty:
        print(f"{label}: 0 trades")
        return
    wins = s[s > 0]
    losses = s[s < 0]
    win_pct = len(wins) / len(s) * 100
    avg_win = wins.mean() if len(wins) else 0.0
    avg_loss = losses.mean() if len(losses) else 0.0
    payoff = abs(avg_win / avg_loss) if avg_loss < 0 else np.inf
    print(
        f"{label:24s} | n={len(s):4d} | Win={win_pct:5.1f}% | "
        f"PF={calc_pf(s):4.2f} | Net=Rs {s.sum():10.2f} | "
        f"Exp=Rs {s.mean():6.2f} | Payoff={payoff:4.2f}"
    )

df = pd.read_csv(CSV_PATH)
df["entry_dt"] = pd.to_datetime(df[COLS["entry_time"]])
df["pnl"] = pd.to_numeric(df[COLS["net_pnl"]], errors="coerce").fillna(0.0)
df["qty_eff"] = (
    pd.to_numeric(df[COLS["qty"]], errors="coerce").fillna(DEFAULT_QTY)
    if COLS["qty"] in df.columns
    else DEFAULT_QTY
)
df = df.sort_values("entry_dt").reset_index(drop=True)

pnl = df["pnl"]
equity = FIXED_CAPITAL + pnl.cumsum()
peak = equity.cummax()
dd_rs = equity - peak
max_dd_rs = float(dd_rs.min())
max_dd_pct_peak = float((dd_rs / peak * 100).min())
max_dd_pct_cap = max_dd_rs / FIXED_CAPITAL * 100

print("=== OVERALL ===")
summarize("All trades", pnl)
print(
    f"Max DD: Rs {max_dd_rs:,.2f} "
    f"({max_dd_pct_peak:.2f}% from peak | {max_dd_pct_cap:.2f}% of fixed capital) | "
    f"Return/|MaxDD|: {(pnl.sum() / abs(max_dd_rs)) if max_dd_rs < 0 else np.inf:.2f} | "
    f"Max losing streak: {max_losing_streak(pnl)}"
)

print("\n=== OUTLIER DEPENDENCY ===")
top_sorted = pnl.sort_values(ascending=False)
for k in (5, 10):
    trimmed = top_sorted.iloc[k:]
    share = (top_sorted.iloc[:k].sum() / pnl.sum() * 100) if pnl.sum() != 0 else np.nan
    summarize(f"Excl top {k} winners", trimmed)
    print(f"  -> Top {k} trades contribute {share:.1f}% of total net P&L")

print("\n=== EXTRA SLIPPAGE STRESS TEST (BOTH LEGS) ===")
for pts_per_leg in (0.0, 0.25, 0.50, 0.75, 1.00):
    stressed = pnl - (2.0 * pts_per_leg * df["qty_eff"])
    summarize(f"+{pts_per_leg:.2f} pt/leg", stressed)

print("\n=== MONTHLY BREAKDOWN ===")
monthly = df.groupby(df["entry_dt"].dt.to_period("M"))["pnl"]
pos_months = 0
for m, s in monthly:
    summarize(str(m), s)
    if s.sum() > 0:
        pos_months += 1
print(f"Profitable months: {pos_months}/{len(monthly)}")

print("\n=== CHRONOLOGICAL HALF SPLIT ===")
mid = len(df) // 2
summarize("First half", pnl.iloc[:mid])
summarize("Second half", pnl.iloc[mid:])

print("\n=== TIME OF DAY (IST) ===")
hhmm = df["entry_dt"].dt.hour * 100 + df["entry_dt"].dt.minute
tod = pd.cut(
    hhmm,
    bins=[0, 945, 1130, 1330, 2359],
    labels=["09:15-09:45", "09:45-11:30", "11:30-13:30", "13:30-15:15"],
)
for b, grp in df.groupby(tod, observed=False):
    summarize(str(b), grp["pnl"])

if COLS["exit_reason"] in df.columns:
    print("\n=== EXIT REASON ===")
    for r, grp in df.groupby(COLS["exit_reason"]):
        summarize(str(r), grp["pnl"])

if COLS["expiry"] in df.columns:
    print("\n=== DTE BUCKET ===")
    exp_d = pd.to_datetime(df[COLS["expiry"]]).dt.normalize()
    dte = (exp_d - df["entry_dt"].dt.normalize()).dt.days
    dte_b = pd.cut(dte, bins=[-1, 0, 2, 100], labels=["0DTE", "1-2 DTE", "3+ DTE"])
    for b, grp in df.groupby(dte_b, observed=False):
        summarize(str(b), grp["pnl"])