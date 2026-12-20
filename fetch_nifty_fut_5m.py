import csv
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

token = os.getenv("UPSTOX_LIVE_ACCESS_TOKEN") or os.getenv("UPSTOX_ACCESS_TOKEN")
if not token:
    raise RuntimeError("Set UPSTOX_LIVE_ACCESS_TOKEN or UPSTOX_ACCESS_TOKEN first.")

instrument_key = "NSE_FO|58875"
from_date = "2026-11-19"
to_date = "2026-12-19"

enc_key = urllib.parse.quote(instrument_key, safe="")
url = f"https://api.upstox.com/v3/historical-candle/{enc_key}/minutes/5/{to_date}/{from_date}"

req = urllib.request.Request(
    url,
    headers={
        "Accept": "application/json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    },
    method="GET",
)

try:
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
except urllib.error.HTTPError as e:
    body = e.read().decode("utf-8", errors="replace")
    print(f"HTTP {e.code} {e.reason}")
    print("Headers:", dict(e.headers))
    print("Body preview:", body[:500])
    raise

if payload.get("status") != "success":
    raise RuntimeError(f"Unexpected Upstox response: {payload}")

candles = (payload.get("data") or {}).get("candles") or []
if not candles:
    raise RuntimeError("No candles returned.")

by_ts = {}
for row in candles:
    ts = str(row[0])
    vol = int(row[5]) if row[5] is not None else 0
    oi = int(row[6]) if len(row) > 6 and row[6] is not None else 0
    by_ts[ts] = (ts, vol, oi)

rows = [by_ts[ts] for ts in sorted(by_ts.keys())]

out_path = Path("data/nifty_fut_5m.csv")
out_path.parent.mkdir(parents=True, exist_ok=True)

with out_path.open("w", newline="", encoding="utf-8") as f:
    writer = csv.writer(f)
    writer.writerow(["timestamp", "volume", "oi"])
    writer.writerows(rows)

zero_vol = sum(1 for _, v, _ in rows if v == 0)
print(f"Wrote {len(rows)} rows to {out_path}")
print(f"Range: {rows[0][0]} -> {rows[-1][0]} | zero_volume_bars={zero_vol}")