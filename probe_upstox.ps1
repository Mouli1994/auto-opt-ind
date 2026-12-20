param(
    [string]$FutKey = $env:NIFTY_FUT_KEY,
    [string]$ExpiredFutKey = $env:NIFTY_EXPIRED_FUT_KEY,
    [string]$FromDate = "2026-11-19",
    [string]$ToDate = "2026-12-19"
)

$Token = if ($env:UPSTOX_LIVE_ACCESS_TOKEN) { $env:UPSTOX_LIVE_ACCESS_TOKEN } else { $env:UPSTOX_ACCESS_TOKEN }
if ([string]::IsNullOrWhiteSpace($Token)) {
    throw "Set UPSTOX_LIVE_ACCESS_TOKEN or UPSTOX_ACCESS_TOKEN first."
}

function Invoke-UpstoxProbe {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string]$Uri
    )
    Write-Host "`n=== $Name ===" -ForegroundColor Cyan
    Write-Host "URI: $Uri"

    $tmpBody = [System.IO.Path]::GetTempFileName()
    $tmpHdr  = [System.IO.Path]::GetTempFileName()
    try {
        $statusStr = & curl.exe -sS -D $tmpHdr -o $tmpBody -w "%{http_code}" `
            -H "Accept: application/json" `
            -H "Authorization: Bearer $Token" `
            "$Uri"

        $ct = (Get-Content $tmpHdr -ErrorAction SilentlyContinue | Where-Object { $_ -match "^Content-Type:" } | Select-Object -First 1)
        $body = Get-Content $tmpBody -Raw -ErrorAction SilentlyContinue
        if ($null -eq $body) { $body = "" }

        $isHtml = ($ct -match "text/html") -or ($body -match "<!DOCTYPE html|<html|Cloudflare|cf-ray")
        $preview = ($body.Substring(0, [Math]::Min(260, $body.Length)) -replace "\s+", " ")

        [PSCustomObject]@{
            Probe       = $Name
            Status      = $statusStr
            ContentType = $ct
            IsHtmlOrWaf = [bool]$isHtml
            BodyPreview = $preview
        } | Format-List
    }
    finally {
        Remove-Item $tmpBody, $tmpHdr -ErrorAction SilentlyContinue
    }
}

$encSpot = [Uri]::EscapeDataString("NSE_INDEX|Nifty 50")
Invoke-UpstoxProbe -Name "Spot V3 Historical (5m)" `
    -Uri "https://api.upstox.com/v3/historical-candle/$encSpot/minutes/5/$ToDate/$FromDate"

if (-not [string]::IsNullOrWhiteSpace($FutKey)) {
    $encFut = [Uri]::EscapeDataString($FutKey)
    Invoke-UpstoxProbe -Name "Futures V3 Historical (5m)" `
        -Uri "https://api.upstox.com/v3/historical-candle/$encFut/minutes/5/$ToDate/$FromDate"

    Invoke-UpstoxProbe -Name "Futures v2 Market Quote" `
        -Uri "https://api.upstox.com/v2/market-quote/quotes?instrument_key=$encFut"
} else {
    Write-Host "`n[SKIP] NIFTY_FUT_KEY not set." -ForegroundColor Yellow
}

if (-not [string]::IsNullOrWhiteSpace($ExpiredFutKey)) {
    $encExp = [Uri]::EscapeDataString($ExpiredFutKey)
    Invoke-UpstoxProbe -Name "Expired Futures v2 Historical" `
        -Uri "https://api.upstox.com/v2/expired-instruments/historical-candle/$encExp/1minute/2026-11-26/2026-11-19"
} else {
    Write-Host "`n[SKIP] NIFTY_EXPIRED_FUT_KEY not set." -ForegroundColor Yellow
}