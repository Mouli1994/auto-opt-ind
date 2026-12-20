@'
import datetime, gzip, json, urllib.request

url = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
raw = urllib.request.urlopen(url, timeout=30).read()
data = json.loads(gzip.decompress(raw))

futs = [
    x for x in data
    if x.get("segment") == "NSE_FO"
    and x.get("instrument_type") == "FUT"
    and (x.get("underlying_symbol") == "NIFTY" or x.get("name") == "NIFTY")
]
futs.sort(key=lambda x: x.get("expiry") or 0)

for x in futs[:5]:
    exp_ms = x.get("expiry") or 0
    exp = datetime.datetime.fromtimestamp(exp_ms / 1000).strftime("%Y-%m-%d") if exp_ms else "?"
    print(f"{x.get('instrument_key')} | {x.get('trading_symbol')} | exp={exp}")
'@ | Set-Content -Path .\get_nifty_fut_keys.py -Encoding UTF8

python .\get_nifty_fut_keys.py