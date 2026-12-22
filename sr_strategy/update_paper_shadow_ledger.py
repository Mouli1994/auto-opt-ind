import csv, json, sys
from pathlib import Path

shadow_root = Path(sys.argv[1])
ledger_path = Path(sys.argv[2])
loss_cap = -3750.0

existing = {}
if ledger_path.exists():
    with ledger_path.open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            key = (row.get("session_date", ""), row.get("source_file", ""))
            existing[key] = row

new_count = 0
if shadow_root.exists():
    for trades_file in sorted(shadow_root.rglob("paper_fut_trades.csv")):
        trades = list(csv.DictReader(trades_file.open(encoding="utf-8")))
        if not trades:
            continue
        session_date = trades[0].get("session_date") or trades_file.parent.name
        base_pnl = sum(float(t.get("net_pnl_inr") or 0.0) for t in trades)
        long_pnl = sum(float(t.get("net_pnl_inr") or 0.0) for t in trades if (t.get("side") or "").upper() == "LONG")
        short_pnl = base_pnl - long_pnl
        short_cnt = sum(1 for t in trades if (t.get("side") or "").upper() == "SHORT")

        state_file = trades_file.parent / "live_state.json"
        ks = ""
        state_pnl = base_pnl
        if state_file.exists():
            st = json.loads(state_file.read_text(encoding="utf-8"))
            ks = str(st.get("kill_switch_reason") or "")
            if st.get("realized_pnl_inr") is not None:
                state_pnl = float(st["realized_pnl_inr"])

        rel_src = str(trades_file.relative_to(shadow_root))
        key = (session_date, rel_src)
        existing[key] = {
            "session_date": session_date,
            "source_file": rel_src,
            "trades": str(len(trades)),
            "short_trades": str(short_cnt),
            "baseline_pnl": f"{base_pnl:.2f}",
            "shadow_long_pnl": f"{long_pnl:.2f}",
            "short_drag": f"{short_pnl:.2f}",
            "shadow_delta": f"{long_pnl - base_pnl:.2f}",
            "realized_state_pnl": f"{state_pnl:.2f}",
            "near_loss_cap": "YES" if min(base_pnl, state_pnl) <= (loss_cap + 250.0) else "NO",
            "kill_switch_reason": ks,
        }
        new_count += 1

fieldnames = [
    "session_date", "source_file", "trades", "short_trades",
    "baseline_pnl", "shadow_long_pnl", "short_drag", "shadow_delta",
    "realized_state_pnl", "near_loss_cap", "kill_switch_reason",
]
ledger_path.parent.mkdir(parents=True, exist_ok=True)
ordered = [existing[k] for k in sorted(existing.keys())]

if ordered:
    with ledger_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(ordered)
    total_base = sum(float(r["baseline_pnl"]) for r in ordered)
    total_long = sum(float(r["shadow_long_pnl"]) for r in ordered)
    print(f"Ledger updated ({len(ordered)} rows, {new_count} scanned) -> {ledger_path}")
    print(f"Cumulative Baseline: {total_base:+.2f} | Shadow LONG-only: {total_long:+.2f} | Delta: {total_long - total_base:+.2f}")
else:
    print(f"No trade rows found yet under {shadow_root}; ledger untouched.")