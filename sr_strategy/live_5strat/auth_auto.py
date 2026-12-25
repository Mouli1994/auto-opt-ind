from __future__ import annotations

import os
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests

REPO_ROOT = Path(__file__).resolve().parents[2]
ENV_PATH = REPO_ROOT / ".env"


def _load_env(env_path: Path = ENV_PATH) -> None:
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _update_env_var(env_path: Path, key: str, value: str) -> None:
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    prefix = f"{key}="
    out: list[str] = []
    updated = False
    for line in lines:
        if line.startswith(prefix):
            out.append(f"{key}={value}")
            updated = True
        else:
            out.append(line)
    if not updated:
        out.append(f"{key}={value}")
    env_path.write_text("\n".join(out) + "\n", encoding="utf-8")


def is_token_valid(token: str) -> bool:
    if not token:
        return False
    try:
        r = requests.get(
            "https://api.upstox.com/v2/user/profile",
            headers={"Accept": "application/json", "Authorization": f"Bearer {token}"},
            timeout=10,
        )
        return r.status_code == 200
    except Exception:
        return False


def rotate_token_headless(env_path: Path = ENV_PATH, headless: bool = True) -> str | None:
    """Automated Upstox OAuth2 login using Playwright + TOTP (adapted from laya-trades)."""
    _load_env(env_path)
    api_key = (os.getenv("UPSTOX_API_KEY") or os.getenv("UPSTOX_LIVE_API_KEY") or "").strip()
    api_secret = (os.getenv("UPSTOX_API_SECRET") or os.getenv("UPSTOX_LIVE_API_SECRET") or "").strip()
    redirect_uri = os.getenv("UPSTOX_REDIRECT_URI", "http://127.0.0.1:8000/callback").strip()
    mobile = os.getenv("UPSTOX_USER_MOBILE", "").strip()
    pin = os.getenv("UPSTOX_USER_PIN", "").strip()
    totp_key = os.getenv("UPSTOX_TOTP_KEY", "").strip()

    if not all([api_key, api_secret, mobile, pin, totp_key]):
        print(
            "[AUTO-AUTH] Skipping headless login — missing one of "
            "UPSTOX_API_KEY, UPSTOX_API_SECRET, UPSTOX_USER_MOBILE, UPSTOX_USER_PIN, UPSTOX_TOTP_KEY in .env"
        )
        return None

    try:
        import pyotp  # type: ignore[import-not-found]
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except ImportError:
        print("[AUTO-AUTH] Optional deps missing. Install with: pip install playwright pyotp && playwright install chromium")
        return None

    auth_url = (
        f"https://api.upstox.com/v2/login/authorization/dialog"
        f"?response_type=code&client_id={api_key}&redirect_uri={redirect_uri}"
    )
    auth_code: str | None = None

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        context = browser.new_context(ignore_https_errors=True)
        page = context.new_page()

        def on_request(request) -> None:
            nonlocal auth_code
            if "code=" in request.url:
                code_val = parse_qs(urlparse(request.url).query).get("code", [None])[0]
                if code_val:
                    auth_code = code_val

        page.on("request", on_request)
        try:
            page.goto(auth_url, timeout=30000)
            page.wait_for_load_state("networkidle", timeout=15000)
            page.locator('input[type="tel"], input[name="mobileNum"], #mobileNum').first.fill(mobile)
            page.locator('#getOtp, button:has-text("Get OTP"), button:has-text("Continue"), button[type="submit"]').first.click()
            time.sleep(2.5)

            otp_val = pyotp.TOTP(totp_key.replace(" ", "")).now()
            page.locator('input[type="text"], input[type="tel"], input[name="otp"]').first.fill(otp_val)
            page.locator('#continueBtn, button:has-text("Continue"), button[type="submit"]').first.click()
            time.sleep(2.5)

            page.locator('input[type="password"], input[name="pin"], #pinCode').first.fill(pin)
            page.locator('#pinContinueBtn, button:has-text("Continue"), button[type="submit"]').first.click()
            time.sleep(4.0)
        finally:
            browser.close()

    if not auth_code:
        print("[AUTO-AUTH] Failed to capture authorization code.")
        return None

    resp = requests.post(
        "https://api.upstox.com/v2/login/authorization/token",
        headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"},
        data={
            "code": auth_code,
            "client_id": api_key,
            "client_secret": api_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
        timeout=15,
    )
    if resp.status_code != 200:
        print(f"[AUTO-AUTH] Token exchange failed ({resp.status_code}): {resp.text}")
        return None

    token = str(resp.json().get("access_token") or "").strip()
    if not token:
        return None

    _update_env_var(env_path, "UPSTOX_ACCESS_TOKEN", token)
    os.environ["UPSTOX_ACCESS_TOKEN"] = token
    print("[AUTO-AUTH] Rotated and saved UPSTOX_ACCESS_TOKEN to .env")
    return token


def ensure_valid_token(env_path: Path = ENV_PATH) -> str:
    """Return a valid UPSTOX_ACCESS_TOKEN, rotating headlessly if expired."""
    _load_env(env_path)
    tok = (
        os.getenv("UPSTOX_PAPER_TOKEN")
        or os.getenv("UPSTOX_LIVE_ACCESS_TOKEN")
        or os.getenv("UPSTOX_ACCESS_TOKEN")
        or ""
    ).strip()
    if is_token_valid(tok):
        return tok

    print("[AUTO-AUTH] Current token invalid/expired; attempting headless rotation...")
    rotated = rotate_token_headless(env_path=env_path, headless=True)
    if rotated:
        return rotated
    raise RuntimeError(
        "UPSTOX_ACCESS_TOKEN is expired/invalid and automatic rotation could not run. "
        "Refresh manually with `auto-opt-ind auth --listen` or set UPSTOX_USER_MOBILE / UPSTOX_USER_PIN / UPSTOX_TOTP_KEY in .env."
    )
