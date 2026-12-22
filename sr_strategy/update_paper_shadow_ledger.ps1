param(
    [string]$RepoRoot = "C:\Users\sanja\.gemini\antigravity\scratch\auto-opt-ind",
    [string]$ShadowDir = "sr_strategy\runs\live_shadow_check",
    [string]$LedgerPath = "sr_strategy\runs\backtest_30d\paper_shadow_ledger.csv"
)
Set-Location $RepoRoot
python ".\sr_strategy\update_paper_shadow_ledger.py" $ShadowDir $LedgerPath