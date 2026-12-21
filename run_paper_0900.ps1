$ErrorActionPreference = "Stop"
Set-Location "C:\Users\sanja\.gemini\antigravity\scratch\auto-opt-ind"

if (-not $env:UPSTOX_PAPER_TOKEN -and (Test-Path ".env")) {
    Get-Content ".env" | ForEach-Object {
        if ($_ -match '^\s*([A-Z0-9_]+)\s*=\s*(.+)\s*$') {
            [Environment]::SetEnvironmentVariable($matches[1], $matches[2].Trim('"'), "Process")
        }
    }
}

python .\validate_fut_csv_ready.py --fut-csv .\data\nifty_fut_stitched_5m.csv --from-date 2026-11-19 --to-date 2026-12-18

Start-Process "http://127.0.0.1:8765"
python -m sr_strategy.paper_runner `
  --fut-csv .\data\nifty_fut_stitched_5m.csv `
  --out-dir .\sr_strategy\runs\paper_phase1 `
  --qty 65 `
  --stop-pts 25 `
  --target-pts 70 `
  --trail-activation-pts 40 `
  --trail-offset-pts 15 `
  --buf-pts 8 `
  --max-trades-per-zone 2 `
  --daily-trades-cap 5 `
  --daily-loss-cap-pct 1.5 `
  --entry-cutoff 15:00 `
  --hard-entry-cutoff 09:45 `
  --square-off 15:14 `
  --dashboard-port 8765 `
  --non-interactive