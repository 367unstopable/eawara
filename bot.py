"""
AllKey.ai Bot - Python 3.12
Features:
  1. Create Account  - generate temp mail (mail.tm) -> register allkey.ai -> save JWT
  2. Panel           - GUI dashboard via Abyss API server

Check-in dùng API trực tiếp (không cần Selenium).
Selenium chỉ dùng cho: tạo account + nút Login thủ công trong panel.
"""

import sys
import json
import time
import base64
import random
import re
import string
import logging
import threading
import tkinter as tk
from tkinter import ttk, messagebox
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import requests
from pathlib import Path
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException

# ──────────────────────────────────────────────
# Config
# ──────────────────────────────────────────────
ACCOUNTS_FILE = Path("accounts.json")
ALLKEY_URL    = "https://allkey.ai"
ALLKEY_API    = "https://api.allkey.ai"
MAILTM_API    = "https://api.mail.tm"
ABYSS_BASE    = "http://ofjp1.stacloudnodes.eu.cc:36666"
ABYSS_API_KEY = "abyss"
ABYSS_HEADERS = {"X-API-Key": ABYSS_API_KEY, "Content-Type": "application/json"}
CONFIG_FILE   = Path("panel_config.json")

# Force UTF-8 output on Windows
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
    handlers=[
        logging.StreamHandler(
            stream=open(sys.stdout.fileno(), mode="w",
                        encoding="utf-8", errors="replace", closefd=False)
        )
    ],
)
log = logging.getLogger("AllKeyBot")


# ══════════════════════════════════════════════
# Allkey API - Direct HTTP (no browser needed)
# ══════════════════════════════════════════════

API_HEADERS_BASE = {
    "Content-Type": "application/json",
    "Accept":       "application/json",
    "Origin":       "https://allkey.ai",
    "Referer":      "https://allkey.ai/",
    "User-Agent":   (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
}


def _api_headers(jwt: str) -> dict:
    return {**API_HEADERS_BASE, "Authorization": f"Bearer {jwt}"}


def api_get_credits(jwt: str) -> int | None:
    """GET /api/user/credits → int hoặc None."""
    try:
        r = requests.get(
            f"{ALLKEY_API}/api/user/credits",
            headers=_api_headers(jwt),
            timeout=10,
        )
        d = r.json()
        if d.get("code") == 200:
            return int(d["data"]["credits"])
    except Exception as e:
        log.warning(f"[API] get_credits error: {e}")
    return None


def api_checkin_status(jwt: str) -> dict | None:
    """
    GET /api/user/check-in
    → {"checkedInToday": bool, "nextReward": int, "today": "YYYY-MM-DD", ...}
    """
    try:
        r = requests.get(
            f"{ALLKEY_API}/api/user/check-in",
            headers=_api_headers(jwt),
            timeout=10,
        )
        d = r.json()
        if d.get("code") == 200:
            return d["data"]
    except Exception as e:
        log.warning(f"[API] checkin_status error: {e}")
    return None


def api_do_checkin(jwt: str) -> dict | None:
    """
    POST /api/user/check-in
    → {"code": 200, "data": {"credits": N}} hoặc lỗi
    """
    try:
        r = requests.post(
            f"{ALLKEY_API}/api/user/check-in",
            headers=_api_headers(jwt),
            json={},
            timeout=10,
        )
        d = r.json()
        log.info(f"[API] do_checkin HTTP {r.status_code} → {d}")
        return d
    except Exception as e:
        log.warning(f"[API] do_checkin error: {e}")
    return None


def api_get_email(jwt: str) -> str | None:
    """Decode email từ JWT payload (không cần gọi API)."""
    try:
        payload = jwt.split(".")[1]
        payload += "=" * (4 - len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload))
        email = data.get("email") or data.get("user_email")
        if not email:
            sub = data.get("sub", "")
            email = sub if "@" in str(sub) else None
        return email
    except Exception:
        return None


# ══════════════════════════════════════════════
# Check-in via API (thay thế Selenium hoàn toàn)
# ══════════════════════════════════════════════

def api_checkin(jwt: str, email: str, max_retries: int = 3) -> bool:
    """
    Thực hiện check-in qua API.
    1. Kiểm tra đã checkin chưa
    2. Nếu chưa → POST check-in
    3. Cập nhật credit vào accounts.json + sync Abyss
    Trả về True nếu thành công hoặc đã checkin rồi.
    """
    log.info(f"[CHECKIN] API check-in: {email}")

    # Bước 1: lấy credit hiện tại
    credit_before = api_get_credits(jwt)
    log.info(f"[CHECKIN] Credit hiện tại: {credit_before}")

    # Bước 2: kiểm tra trạng thái
    status = api_checkin_status(jwt)
    if status is None:
        log.warning(f"[CHECKIN] Không lấy được status cho {email}")
        # Thử checkin luôn
    else:
        today      = status.get("today", "?")
        next_rew   = status.get("nextReward", "?")
        checked    = status.get("checkedInToday", False)
        log.info(f"[CHECKIN] today={today}, checkedInToday={checked}, nextReward=+{next_rew}")

        if checked:
            log.info(f"[CHECKIN] Đã checkin hôm nay ({today}) — cập nhật credit")
            _update_credit(email, credit_before)
            return True

    # Bước 3: thực hiện checkin
    for attempt in range(1, max_retries + 1):
        log.info(f"[CHECKIN] Attempt #{attempt} — POST check-in...")
        result = api_do_checkin(jwt)

        if result is None:
            log.warning(f"[CHECKIN] Attempt #{attempt} — no response")
        elif result.get("code") == 200:
            earned = (result.get("data") or {}).get("credits", "?")
            credit_after = api_get_credits(jwt)
            log.info(f"[CHECKIN] ✓ Thành công! +{earned} credit. {credit_before} → {credit_after}")
            _update_credit(email, credit_after)
            return True
        else:
            msg = result.get("message", str(result))
            log.warning(f"[CHECKIN] Attempt #{attempt} — {msg}")
            # Nếu đã checkin rồi → không retry
            if any(k in msg.lower() for k in ["already", "today", "checked"]):
                log.info(f"[CHECKIN] Đã checkin rồi — cập nhật credit")
                _update_credit(email, credit_before)
                return True

        if attempt < max_retries:
            log.info(f"[CHECKIN] Thử lại sau 30s...")
            time.sleep(30)

    log.error(f"[CHECKIN] Thất bại sau {max_retries} lần thử: {email}")
    # Vẫn cập nhật credit dù checkin fail
    if credit_before is not None:
        _update_credit(email, credit_before)
    return False


def run_checkin_all() -> None:
    """Chạy API check-in cho tất cả accounts."""
    accounts = load_accounts()
    if not accounts:
        log.error("[ERROR] No accounts. Run feature 1 first.")
        return
    valid = [a for a in accounts if a.get("jwt") and len(a.get("jwt", "")) > 20]
    log.info(f"[CHECKIN] Running for {len(valid)} account(s)")
    for acc in valid:
        try:
            api_checkin(acc["jwt"], acc.get("email", "?"))
        except Exception as e:
            log.error(f"[CHECKIN] Error for {acc.get('email')}: {e}")


# ══════════════════════════════════════════════
# Utilities
# ══════════════════════════════════════════════

def load_accounts() -> list:
    if ACCOUNTS_FILE.exists():
        with open(ACCOUNTS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


def save_accounts(accounts: list) -> None:
    with open(ACCOUNTS_FILE, "w", encoding="utf-8") as f:
        json.dump(accounts, f, indent=2, ensure_ascii=False)
    log.info(f"[SAVED] {len(accounts)} account(s) -> {ACCOUNTS_FILE}")


def _load_config() -> dict:
    if CONFIG_FILE.exists():
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"default_email": None}


def _save_config(cfg: dict) -> None:
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def _update_credit(email: str, credit) -> None:
    if credit is None:
        return
    accounts = load_accounts()
    for acc in accounts:
        if acc.get("email") == email:
            acc["last_credit"]  = credit
            acc["last_checkin"] = time.strftime("%Y-%m-%d %H:%M:%S")
    save_accounts(accounts)
    threading.Thread(target=_push_updated_account, args=(email,), daemon=True).start()


# ══════════════════════════════════════════════
# Chrome driver (chỉ dùng cho tạo account + Login thủ công)
# ══════════════════════════════════════════════

def make_driver(headless: bool = False) -> webdriver.Chrome:
    opts = Options()
    prefs = {
        "profile.default_content_setting_values": {
            "images": 2, "plugins": 2, "popups": 2,
            "geolocation": 2, "notifications": 2, "media_stream": 2,
        },
    }
    opts.add_experimental_option("prefs", prefs)
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--disable-software-rasterizer")
    opts.add_argument("--disable-extensions")
    opts.add_argument("--blink-settings=imagesEnabled=false")
    opts.add_argument("--disable-web-security")
    opts.add_argument("--window-size=1280,900")
    opts.add_argument("--mute-audio")
    if headless:
        opts.add_argument("--headless=new")
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)
    driver = webdriver.Chrome(options=opts)
    driver.execute_cdp_cmd(
        "Page.addScriptToEvaluateOnNewDocument",
        {"source": "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})"}
    )
    driver.set_page_load_timeout(60)
    return driver


def make_driver_full() -> webdriver.Chrome:
    """Full Chrome cho Login thủ công — ảnh/video/audio bật hết."""
    opts = Options()
    opts.add_experimental_option("prefs", {
        "profile.default_content_setting_values": {"popups": 2, "notifications": 2},
    })
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--window-size=1366,768")
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)
    driver = webdriver.Chrome(options=opts)
    driver.execute_cdp_cmd(
        "Page.addScriptToEvaluateOnNewDocument",
        {"source": "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})"}
    )
    driver.set_page_load_timeout(60)
    return driver


def click_js(driver, el) -> None:
    driver.execute_script("arguments[0].click();", el)


def dismiss_continue(driver, wait: int = 5) -> None:
    try:
        btn = WebDriverWait(driver, wait).until(
            EC.element_to_be_clickable((By.XPATH,
                "//button[normalize-space(text())='Continue']"
            ))
        )
        click_js(driver, btn)
        log.info("[OK] Clicked Continue")
        time.sleep(1)
    except TimeoutException:
        pass


# ══════════════════════════════════════════════
# Mail.tm - temporary mailbox
# ══════════════════════════════════════════════

class MailTM:

    def __init__(self):
        self.session = requests.Session()
        self.session.headers["Content-Type"] = "application/json"
        self.session.headers["User-Agent"] = API_HEADERS_BASE["User-Agent"]
        self.address  = None
        self.password = None
        self._token   = None

    def _rand_pass(self, n: int = 16) -> str:
        return "".join(random.choices(string.ascii_letters + string.digits + "!@#$", k=n))

    def _request(self, method: str, url: str, **kwargs):
        max_retries, wait = 6, 10
        for attempt in range(1, max_retries + 1):
            try:
                r = self.session.request(method, url, timeout=20, **kwargs)
                if r.status_code == 429:
                    retry_after = int(r.headers.get("Retry-After", wait))
                    actual_wait = max(retry_after, wait)
                    log.warning(f"[429] Rate limited — waiting {actual_wait}s")
                    time.sleep(actual_wait)
                    wait = min(wait * 2, 120)
                    continue
                r.raise_for_status()
                return r
            except requests.exceptions.ConnectionError:
                if attempt == max_retries:
                    raise
                log.warning(f"[NET] Connection error — retry in {wait}s")
                time.sleep(wait)
                wait = min(wait * 2, 120)
        raise RuntimeError(f"Still rate limited after {max_retries} attempts")

    def get_domain(self) -> str:
        r = self._request("GET", f"{MAILTM_API}/domains")
        members = r.json().get("hydra:member", [])
        if not members:
            raise RuntimeError("Could not fetch domain from mail.tm")
        active = [d["domain"] for d in members if d.get("isActive", True)]
        return active[0] if active else members[0]["domain"]

    def create_account(self) -> dict:
        domain = self.get_domain()
        user   = "".join(random.choices(string.ascii_lowercase, k=8)) + str(random.randint(100, 999))
        self.address  = f"{user}@{domain}"
        self.password = self._rand_pass()
        log.info(f"[MAIL] Creating temp mailbox: {self.address}")
        self._request("POST", f"{MAILTM_API}/accounts",
                      json={"address": self.address, "password": self.password})
        log.info("[MAIL] Mailbox created OK")
        time.sleep(3)
        self._auth()
        return {"address": self.address, "password": self.password}

    def _auth(self) -> None:
        r = self._request("POST", f"{MAILTM_API}/token",
                          json={"address": self.address, "password": self.password})
        self._token = r.json()["token"]
        self.session.headers["Authorization"] = f"Bearer {self._token}"
        log.info("[MAIL] Auth OK")

    def wait_for_otp(self, timeout: int = 180) -> str:
        log.info("[OTP] Waiting for OTP (polling every 10s)...")
        deadline = time.time() + timeout
        seen: set = set()
        while time.time() < deadline:
            try:
                r = self._request("GET", f"{MAILTM_API}/messages")
                for msg in r.json().get("hydra:member", []):
                    mid = msg["id"]
                    if mid in seen:
                        continue
                    seen.add(mid)
                    detail = self._request("GET", f"{MAILTM_API}/messages/{mid}").json()
                    body   = detail.get("text", "") or detail.get("html", "") or ""
                    hits   = re.findall(r"\b(\d{6})\b", body)
                    if hits:
                        log.info(f"[OTP] Received: {hits[0]}")
                        return hits[0]
            except Exception as e:
                log.warning(f"[OTP] Poll error: {e}")
            remaining = int(deadline - time.time())
            log.info(f"[OTP] No mail yet — {remaining}s remaining")
            time.sleep(10)
        raise TimeoutError("OTP wait timeout")


# ══════════════════════════════════════════════
# Feature 1 - Create Account (Selenium)
# ══════════════════════════════════════════════

def create_account() -> None:
    log.info("=" * 50)
    log.info("NEW ACCOUNT - allkey.ai")
    log.info("=" * 50)

    mailtm    = MailTM()
    mail_info = mailtm.create_account()
    email     = mail_info["address"]
    driver    = make_driver(headless=False)
    jwt_token = None

    try:
        driver.get(ALLKEY_URL)
        time.sleep(2)
        dismiss_continue(driver)

        sign_in_btn = WebDriverWait(driver, 20).until(
            EC.element_to_be_clickable((By.XPATH,
                "//button[contains(@class,'bg-primary') and contains(.,'Sign In')]"
                " | //button[contains(@class,'border-primary') and contains(.,'Sign In')]"
            ))
        )
        click_js(driver, sign_in_btn)
        time.sleep(1.5)

        email_input = WebDriverWait(driver, 15).until(
            EC.visibility_of_element_located((By.CSS_SELECTOR, "input[type='email']"))
        )
        email_input.clear()
        email_input.send_keys(email)
        time.sleep(0.5)

        send_btn = WebDriverWait(driver, 10).until(
            EC.element_to_be_clickable((By.XPATH, "//button[contains(.,'Send Code')]"))
        )
        click_js(driver, send_btn)
        time.sleep(2)

        otp_result = {"value": None, "error": None}
        def fetch_otp():
            try:
                otp_result["value"] = mailtm.wait_for_otp(timeout=120)
            except Exception as e:
                otp_result["error"] = str(e)
        t = threading.Thread(target=fetch_otp, daemon=True)
        t.start()
        t.join(timeout=130)

        if not otp_result["value"]:
            raise RuntimeError(f"Failed to get OTP: {otp_result['error']}")

        otp = otp_result["value"]
        otp_input = WebDriverWait(driver, 15).until(
            EC.visibility_of_element_located((By.CSS_SELECTOR, "input[placeholder='Verification Code']"))
        )
        otp_input.clear()
        for ch in otp:
            otp_input.send_keys(ch)
            time.sleep(0.08)
        time.sleep(1)

        try:
            signin_btn = WebDriverWait(driver, 10).until(
                EC.element_to_be_clickable((By.XPATH,
                    "//button[contains(@class,'bg-primary') and contains(@class,'rounded-xl') and "
                    "(contains(.,'Sign In') or contains(.,'Verify') or contains(.,'Continue'))]"
                ))
            )
            for _ in range(20):
                if not driver.execute_script("return arguments[0].disabled;", signin_btn):
                    break
                time.sleep(0.3)
            click_js(driver, signin_btn)
        except TimeoutException:
            pass

        time.sleep(3)

        # Lấy JWT từ localStorage
        for _ in range(12):
            jwt_token = driver.execute_script("return localStorage.getItem('session_token');")
            if jwt_token:
                break
            time.sleep(2)

        if not jwt_token:
            raise RuntimeError("session_token not found in localStorage")

        log.info(f"[AUTH] JWT: {jwt_token[:50]}...")

        accounts = load_accounts()
        accounts = [a for a in accounts if a.get("email") != email]
        accounts.append({
            "email":    email,
            "password": mail_info["password"],
            "jwt":      jwt_token,
            "created":  time.strftime("%Y-%m-%d %H:%M:%S"),
        })
        save_accounts(accounts)
        log.info(f"[SAVED] Account saved: {email}")

        # Auto check-in ngay sau tạo account (API)
        api_checkin(jwt_token, email)

    finally:
        driver.quit()
        log.info("[DONE] Account creation finished\n")


# ══════════════════════════════════════════════
# Abyss / Stacloud sync helpers
# ══════════════════════════════════════════════

def _abyss_get_existing_emails() -> set:
    try:
        r = requests.get(
            f"{ABYSS_BASE}/api/dashboard/accounts",
            headers={"X-API-Key": ABYSS_API_KEY},
            params={"page_size": 500},
            timeout=10,
        )
        r.raise_for_status()
        return {a["email"] for a in r.json().get("accounts", [])}
    except Exception:
        return set()


def _fetch_all_jwts_from_server() -> list:
    """Kéo toàn bộ accounts + JWT từ server về, lưu vào accounts.json local."""
    try:
        # Lấy danh sách email từ dashboard
        r = requests.get(
            f"{ABYSS_BASE}/api/dashboard/accounts",
            headers={"X-API-Key": ABYSS_API_KEY},
            params={"page_size": 500},
            timeout=10,
        )
        r.raise_for_status()
        server_accounts = r.json().get("accounts", [])
    except Exception as e:
        log.warning(f"[PULL] Không lấy được danh sách server: {e}")
        return []

    pulled = []
    for sa in server_accounts:
        email = sa.get("email", "")
        if not email:
            continue
        try:
            r2 = requests.get(
                f"{ABYSS_BASE}/api/accounts/{requests.utils.quote(email, safe='')}/jwt",
                headers={"X-API-Key": ABYSS_API_KEY},
                timeout=10,
            )
            if r2.status_code == 200:
                jwt = r2.json().get("jwt", "")
                if jwt and len(jwt) > 20:
                    pulled.append({
                        "email":        email,
                        "password":     "",
                        "jwt":          jwt,
                        "created":      sa.get("created", ""),
                        "last_credit":  sa.get("last_credit"),
                        "last_checkin": sa.get("last_checkin"),
                    })
        except Exception as e:
            log.warning(f"[PULL] JWT cho {email}: {e}")

    if pulled:
        # Merge vào local — không xóa account local có thêm thông tin
        local = load_accounts()
        local_map = {a.get("email", ""): a for a in local}
        for pa in pulled:
            if pa["email"] not in local_map:
                local_map[pa["email"]] = pa
            else:
                # Cập nhật JWT nếu local không có hoặc rỗng
                if not local_map[pa["email"]].get("jwt") or \
                   len(local_map[pa["email"]].get("jwt", "")) < 21:
                    local_map[pa["email"]]["jwt"] = pa["jwt"]
        save_accounts(list(local_map.values()))
        log.info(f"[PULL] Đã kéo {len(pulled)} JWT từ server về local")
    return pulled


def auto_sync_accounts() -> None:
    local = load_accounts()

    # Nếu không có JWT local nào → kéo từ server về trước
    has_local_jwt = any(a.get("jwt") and len(a.get("jwt", "")) > 20 for a in local)
    if not has_local_jwt:
        log.info("[SYNC] Không có JWT local — kéo từ server...")
        pulled = _fetch_all_jwts_from_server()
        if pulled:
            log.info(f"[SYNC] Kéo về {len(pulled)} account(s) từ server")
        else:
            log.info("[SYNC] Server không có account nào để kéo")
        return

    if not local:
        return

    seen: dict = {}
    for acc in local:
        e = acc.get("email", "")
        if e:
            seen[e] = acc
    deduped = list(seen.values())
    if len(deduped) != len(local):
        log.info(f"[SYNC] Deduped: {len(local)} → {len(deduped)}")
        save_accounts(deduped)
        local = deduped

    valid = [a for a in local if a.get("jwt") and len(a.get("jwt", "")) > 20]
    if not valid:
        return

    existing  = _abyss_get_existing_emails()
    new_accs  = [a for a in valid if a.get("email") not in existing]
    if not new_accs:
        log.info("[SYNC] All accounts already synced.")
        return

    for i, acc in enumerate(local, 1):
        acc.setdefault("id", i)
    save_accounts(local)

    payload = [{
        "email":        a.get("email", ""),
        "password":     a.get("password", ""),
        "jwt":          a.get("jwt", ""),
        "created":      a.get("created", ""),
        "last_credit":  a.get("last_credit", None),
        "last_checkin": a.get("last_checkin", None),
    } for a in new_accs]

    try:
        r = requests.post(
            f"{ABYSS_BASE}/api/accounts",
            headers={"X-API-Key": ABYSS_API_KEY, "Content-Type": "application/json"},
            json={"accounts": payload},
            timeout=20,
        )
        if r.status_code in (200, 201):
            log.info(f"[SYNC] Uploaded {len(payload)} account(s).")
        else:
            log.warning(f"[SYNC] HTTP {r.status_code}: {r.text[:200]}")
    except Exception as e:
        log.warning(f"[SYNC] Failed: {e}")


def _fetch_panel_accounts(page: int = 1, page_size: int = 100) -> dict:
    r = requests.get(
        f"{ABYSS_BASE}/api/dashboard/accounts",
        headers=ABYSS_HEADERS,
        params={"page": page, "page_size": page_size},
        timeout=10,
    )
    r.raise_for_status()
    return r.json()


def _push_updated_account(email: str) -> None:
    local = load_accounts()
    acc   = next((a for a in local if a.get("email") == email), None)
    if not acc or not acc.get("jwt"):
        return
    payload = [{
        "email":        acc.get("email", ""),
        "password":     acc.get("password", ""),
        "jwt":          acc.get("jwt", ""),
        "created":      acc.get("created", ""),
        "last_credit":  acc.get("last_credit", None),
        "last_checkin": acc.get("last_checkin", None),
    }]
    try:
        r = requests.post(
            f"{ABYSS_BASE}/api/accounts",
            headers={"X-API-Key": ABYSS_API_KEY, "Content-Type": "application/json"},
            json={"accounts": payload},
            timeout=15,
        )
        if r.status_code in (200, 201):
            log.info(f"[SYNC] Pushed update for {email}")
        else:
            log.warning(f"[SYNC] Push failed {r.status_code}: {r.text[:100]}")
    except Exception as e:
        log.warning(f"[SYNC] Push error: {e}")


def push_jwt_to_stacloud(email: str, jwt: str) -> bool:
    try:
        r = requests.put(
            f"{ABYSS_BASE}/api/accounts/{email}/jwt",
            headers={"X-API-Key": ABYSS_API_KEY, "Content-Type": "application/json"},
            json={"jwt": jwt},
            timeout=10,
        )
        if r.status_code == 200:
            log.info(f"[STACLOUD] JWT pushed for {email}")
            return True
        log.warning(f"[STACLOUD] Push JWT {r.status_code}: {r.text[:100]}")
    except Exception as e:
        log.warning(f"[STACLOUD] push_jwt error: {e}")
    return False


# ══════════════════════════════════════════════
# GUI Panel
# ══════════════════════════════════════════════

class AbyssPanel:

    BG       = "#0b0f17"
    BG2      = "#121826"
    BG3      = "#1b2333"
    BORDER   = "#263045"
    ACCENT   = "#6cb6ff"
    GREEN    = "#3fb950"
    YELLOW   = "#e3b341"
    RED      = "#f85149"
    FG       = "#e6edf3"
    FG_DIM   = "#8b98a9"
    SEL_BG   = "#1f3a5f"
    SEL_FG   = "#ffffff"
    ROW_ODD  = "#121826"
    ROW_EVEN = "#161e2e"
    BTN_BG   = "#238636"
    BTN2_BG  = "#1f6feb"
    BTN3_BG  = "#8250df"

    def __init__(self):
        self.root = tk.Tk()
        self.root.title("ABYSS PANEL - AllKey.ai")
        self.root.configure(bg=self.BG)
        self.root.geometry("960x620")
        self.root.minsize(800, 500)

        self._setup_fonts()
        self.accounts       = []
        self.cfg            = _load_config()
        self.default_email  = self.cfg.get("default_email")
        self.selected_email = None
        self._auto_on       = False
        self._auto_thread   = None
        self._auto_last_day = None
        self._USA_TZ        = ZoneInfo("America/New_York")

        self._build_ui()
        self._reload()
        self.root.after(500, self._auto_select_default)
        self.root.after(1000, self._tick_clock)

    # ── Fonts ─────────────────────────────────

    def _setup_fonts(self):
        from tkinter import font as tkfont
        avail = set(tkfont.families())
        base = next((f for f in ("Segoe UI", "Inter", "Helvetica Neue", "Arial")
                     if f in avail), "TkDefaultFont")
        mono = next((f for f in ("JetBrains Mono", "Cascadia Code", "Consolas", "Courier New")
                     if f in avail), "TkFixedFont")
        self.FONT      = (base, 10)
        self.FONT_B    = (base, 10, "bold")
        self.FONT_S    = (base, 9)
        self.FONT_H    = (base, 17, "bold")
        self.FONT_NUM  = (base, 20, "bold")
        self.FONT_MONO = (mono, 10)

    # ── Helpers ───────────────────────────────

    @staticmethod
    def _shade(hex_color: str, amt: int) -> str:
        c = hex_color.lstrip("#")
        r, g, b = (int(c[i:i+2], 16) for i in (0, 2, 4))
        r, g, b = (max(0, min(255, v + amt)) for v in (r, g, b))
        return f"#{r:02x}{g:02x}{b:02x}"

    def _make_btn(self, parent, text, bg, cmd, fg="#ffffff"):
        hover = self._shade(bg, 28)
        btn = tk.Button(parent, text=text, bg=bg, fg=fg,
                        font=self.FONT_B, relief="flat", bd=0,
                        padx=18, pady=8, cursor="hand2",
                        activebackground=hover, activeforeground=fg,
                        command=cmd)
        btn.bind("<Enter>", lambda e: btn.config(bg=hover))
        btn.bind("<Leave>", lambda e: btn.config(bg=bg))
        return btn

    def _make_card(self, parent, title, accent):
        card = tk.Frame(parent, bg=self.BG2,
                        highlightthickness=1, highlightbackground=self.BORDER)
        tk.Frame(card, bg=accent, width=4).pack(side="left", fill="y")
        inner = tk.Frame(card, bg=self.BG2, padx=16, pady=10)
        inner.pack(side="left", fill="both", expand=True)
        tk.Label(inner, text=title.upper(), bg=self.BG2,
                 fg=self.FG_DIM, font=self.FONT_S).pack(anchor="w")
        value = tk.Label(inner, text="0", bg=self.BG2, fg=self.FG, font=self.FONT_NUM)
        value.pack(anchor="w")
        return card, value

    # ── Build UI ──────────────────────────────

    def _build_ui(self):
        # Header
        hdr   = tk.Frame(self.root, bg=self.BG2)
        hdr.pack(fill="x")
        inner = tk.Frame(hdr, bg=self.BG2, padx=20, pady=14)
        inner.pack(fill="x")

        title_box = tk.Frame(inner, bg=self.BG2)
        title_box.pack(side="left")
        tk.Label(title_box, text="ABYSS PANEL", bg=self.BG2,
                 fg=self.ACCENT, font=self.FONT_H).pack(anchor="w")
        tk.Label(title_box, text="AllKey.ai - Account Manager",
                 bg=self.BG2, fg=self.FG_DIM, font=self.FONT_S).pack(anchor="w")

        right_box = tk.Frame(inner, bg=self.BG2)
        right_box.pack(side="right")
        self.lbl_clock = tk.Label(right_box, text="", bg=self.BG2,
                                  fg=self.FG_DIM, font=self.FONT_S, anchor="e")
        self.lbl_clock.pack(anchor="e", pady=(0, 4))
        self._make_btn(right_box, "Reload", self.BG3,
                       self._reload, fg=self.FG).pack(side="right")

        tk.Frame(self.root, bg=self.ACCENT, height=2).pack(fill="x")

        # Stat cards
        stats = tk.Frame(self.root, bg=self.BG)
        stats.pack(fill="x", padx=16, pady=(14, 0))
        stats.columnconfigure((0, 1), weight=1, uniform="c")
        c1, self.lbl_total  = self._make_card(stats, "Accounts",     self.ACCENT)
        c2, self.lbl_credit = self._make_card(stats, "Total Credit", self.YELLOW)
        c1.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        c2.grid(row=0, column=1, sticky="ew", padx=(6, 0))

        # Status bar
        self.lbl_status = tk.Label(self.root, text="", bg=self.BG2, fg=self.FG_DIM,
                                   font=self.FONT_S, anchor="w", padx=16, pady=6)
        self.lbl_status.pack(fill="x", side="bottom")

        # Auto-mode info bar
        self.lbl_auto_info = tk.Label(self.root, text="", bg=self.BG3, fg=self.GREEN,
                                      font=self.FONT_S, anchor="w", padx=16, pady=4)
        self.lbl_auto_info.pack(fill="x", side="bottom")

        # Button bar
        btn_bar = tk.Frame(self.root, bg=self.BG)
        btn_bar.pack(fill="x", side="bottom", padx=16, pady=12)

        self._make_btn(btn_bar, "Add JWT",
                       "#b45309", self._btn_add_jwt).pack(side="left", padx=(0, 8))
        self._make_btn(btn_bar, "Login (Browser)",
                       self.BTN2_BG, self._btn_login).pack(side="left", padx=8)
        self._make_btn(btn_bar, "Claim Credit",
                       self.BTN_BG, self._btn_checkin).pack(side="left", padx=8)
        self._make_btn(btn_bar, "Set Default",
                       self.BTN3_BG, self._btn_set_default).pack(side="left", padx=8)

        self.btn_auto = tk.Button(
            btn_bar, text="AUTO: OFF",
            bg="#2d1f00", fg=self.YELLOW, font=self.FONT_B,
            relief="flat", bd=0, padx=18, pady=8, cursor="hand2",
            command=self._btn_toggle_auto
        )
        self.btn_auto.pack(side="left", padx=8)

        self._make_btn(btn_bar, "Close", self.BG3,
                       self.root.destroy, fg=self.FG_DIM).pack(side="right")

        # Table
        tbl_frame = tk.Frame(self.root, bg=self.BG2,
                             highlightthickness=1, highlightbackground=self.BORDER)
        tbl_frame.pack(fill="both", expand=True, padx=16, pady=(14, 0))

        cols = ("default", "id", "email", "credit", "checkin")
        self.tree = ttk.Treeview(tbl_frame, columns=cols,
                                 show="headings", selectmode="browse")

        style = ttk.Style()
        style.theme_use("clam")
        style.configure("Treeview", background=self.BG2, foreground=self.FG,
                        fieldbackground=self.BG2, font=self.FONT,
                        rowheight=34, borderwidth=0)
        style.configure("Treeview.Heading", background=self.BG3,
                        foreground=self.ACCENT, font=self.FONT_B,
                        relief="flat", padding=(8, 8), borderwidth=0)
        style.map("Treeview",
                  background=[("selected", self.SEL_BG)],
                  foreground=[("selected", self.SEL_FG)])
        style.configure("Vertical.TScrollbar", background=self.BG3,
                        troughcolor=self.BG2, arrowcolor=self.FG_DIM,
                        relief="flat")

        heads = {"default": "Default", "id": "#", "email": "Email",
                 "credit": "Credit", "checkin": "Last Check-in"}
        for k, t in heads.items():
            self.tree.heading(k, text=t)
        self.tree.column("default", width=70,  anchor="center", stretch=False)
        self.tree.column("id",      width=50,  anchor="center", stretch=False)
        self.tree.column("email",   width=340, anchor="w")
        self.tree.column("credit",  width=90,  anchor="center", stretch=False)
        self.tree.column("checkin", width=180, anchor="center")

        self.tree.tag_configure("odd",         background=self.ROW_ODD,  foreground=self.FG)
        self.tree.tag_configure("even",        background=self.ROW_EVEN, foreground=self.FG)
        self.tree.tag_configure("default_row", background="#12301f",     foreground=self.GREEN)

        sb = ttk.Scrollbar(tbl_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Double-1>", lambda e: self._btn_login())

    # ── Data ──────────────────────────────────

    def _reload(self):
        self._set_status("Loading data from Abyss server...", self.FG_DIM)
        def fetch():
            try:
                data         = _fetch_panel_accounts()
                self.accounts = data.get("accounts", [])
                total        = data.get("total", len(self.accounts))
                total_credit = data.get("total_credit", 0)
                self.root.after(0, lambda: self._populate(total, total_credit))
            except Exception as e:
                self.root.after(0, lambda: self._set_status(f"Load error: {e}", self.RED))
        threading.Thread(target=fetch, daemon=True).start()

    def _populate(self, total: int, total_credit: int):
        self.tree.delete(*self.tree.get_children())
        for i, acc in enumerate(self.accounts, 1):
            email   = acc.get("email", "")
            credit  = acc.get("last_credit", "-")
            checkin = (acc.get("last_checkin") or "-")[:19]
            is_def  = (email == self.default_email)
            tick    = "[DEFAULT]" if is_def else ""
            tag     = "default_row" if is_def else ("odd" if i % 2 else "even")
            self.tree.insert("", "end", iid=str(i),
                             values=(tick, i, email, credit, checkin), tags=(tag,))
        self.lbl_total.config(text=str(total))
        self.lbl_credit.config(text=str(total_credit))
        self._set_status("Data updated.", self.GREEN)
        self._auto_select_default()

    def _auto_select_default(self):
        for item in self.tree.get_children():
            vals = self.tree.item(item, "values")
            if len(vals) >= 3 and vals[2] == self.default_email:
                self.tree.selection_set(item)
                self.tree.focus(item)
                self.tree.see(item)
                self.selected_email = self.default_email
                break

    def _on_select(self, _=None):
        sel = self.tree.selection()
        if sel:
            vals = self.tree.item(sel[0], "values")
            if len(vals) >= 3:
                self.selected_email = vals[2]

    def _fetch_jwt_from_server(self, email: str) -> dict | None:
        """Lấy JWT từ Abyss server rồi lưu vào accounts.json local."""
        try:
            r = requests.get(
                f"{ABYSS_BASE}/api/accounts/{requests.utils.quote(email, safe='')}/jwt",
                headers={"X-API-Key": ABYSS_API_KEY},
                timeout=10,
            )
            if r.status_code == 200:
                data = r.json()
                jwt  = data.get("jwt", "")
                if jwt and len(jwt) > 20:
                    log.info(f"[JWT] Lấy JWT từ server cho {email}")
                    # Lưu vào local để lần sau không cần fetch lại
                    accounts = load_accounts()
                    existing = next((a for a in accounts if a.get("email") == email), None)
                    if existing:
                        existing["jwt"] = jwt
                    else:
                        accounts.append({
                            "email":    email,
                            "password": "",
                            "jwt":      jwt,
                            "created":  time.strftime("%Y-%m-%d %H:%M:%S"),
                        })
                    save_accounts(accounts)
                    return {"email": email, "jwt": jwt}
            log.warning(f"[JWT] Server trả HTTP {r.status_code} cho {email}")
        except Exception as e:
            log.warning(f"[JWT] Không lấy được JWT từ server: {e}")
        return None

    def _get_local_acc(self) -> dict | None:
        if not self.selected_email:
            messagebox.showwarning("No Selection", "Please select an account first.")
            return None
        local = load_accounts()
        acc   = next((a for a in local if a.get("email") == self.selected_email), None)

        # Nếu không có local hoặc JWT rỗng → thử lấy từ server
        if not acc or not acc.get("jwt") or len(acc.get("jwt", "")) < 21:
            log.info(f"[JWT] Không có JWT local cho {self.selected_email}, thử lấy từ server...")
            server_acc = self._fetch_jwt_from_server(self.selected_email)
            if server_acc:
                # Reload lại từ file sau khi đã lưu
                local = load_accounts()
                acc   = next((a for a in local if a.get("email") == self.selected_email), server_acc)
            else:
                messagebox.showerror(
                    "JWT Not Found",
                    f"Không tìm được JWT cho:\n{self.selected_email}\n\n"
                    "Dùng 'Add JWT' để thêm hoặc kiểm tra kết nối server."
                )
                return None
        return acc

    # ── Actions ───────────────────────────────

    def _btn_login(self):
        """Mở Chrome, inject JWT → đăng nhập thủ công để dùng site."""
        acc = self._get_local_acc()
        if not acc:
            return
        self._set_status(f"Opening browser for {acc['email']}...", self.ACCENT)

        def run():
            driver = make_driver_full()
            try:
                driver.get(ALLKEY_URL)
                time.sleep(2)
                dismiss_continue(driver)
                driver.execute_script(
                    "const t=arguments[0]; t && localStorage.setItem('session_token',t);",
                    acc["jwt"]
                )
                driver.refresh()
                time.sleep(2)
                dismiss_continue(driver)
                self.root.after(0, lambda: self._set_status(
                    f"Logged in: {acc['email']} (browser stays open)", self.GREEN))
                log.info(f"[LOGIN] Browser open for {acc['email']}")
                while True:
                    try:
                        _ = driver.window_handles
                        time.sleep(5)
                    except Exception:
                        log.info(f"[LOGIN] Browser closed by user")
                        break
            except Exception as e:
                err = str(e)
                self.root.after(0, lambda: self._set_status(f"Error: {err}", self.RED))
                try:
                    driver.quit()
                except Exception:
                    pass

        threading.Thread(target=run, daemon=True).start()

    def _btn_checkin(self):
        """Claim credit qua API — không mở browser."""
        acc = self._get_local_acc()
        if not acc:
            return
        email = acc["email"]
        jwt   = acc["jwt"]
        self._set_status(f"Checking in via API: {email}...", self.YELLOW)

        def run():
            ok = api_checkin(jwt, email)
            msg = f"✓ Check-in OK: {email}" if ok else f"✗ Check-in failed: {email}"
            color = self.GREEN if ok else self.RED
            self.root.after(0, lambda: self._set_status(msg, color))
            self.root.after(1500, self._reload)

        threading.Thread(target=run, daemon=True).start()

    def _btn_set_default(self):
        if not self.selected_email:
            messagebox.showwarning("No Selection", "Please select an account first.")
            return
        self.default_email        = self.selected_email
        self.cfg["default_email"] = self.selected_email
        _save_config(self.cfg)
        self._set_status(f"Default set: {self.selected_email}", self.GREEN)
        self._populate(len(self.accounts),
                       sum(a.get("last_credit", 0) or 0 for a in self.accounts))

    def _btn_add_jwt(self):
        """Paste JWT → decode email → checkin API → lưu accounts.json → sync."""
        dlg = tk.Toplevel(self.root)
        dlg.title("Add / Update JWT")
        dlg.configure(bg=self.BG)
        dlg.resizable(False, False)
        dlg.grab_set()

        pad = dict(padx=18, pady=10)
        tk.Label(dlg, text="JWT Token:", bg=self.BG, fg=self.FG,
                 font=self.FONT).grid(row=0, column=0, sticky="e", **pad)
        entry_jwt = tk.Entry(dlg, width=52, bg=self.BG2, fg=self.FG,
                             insertbackground=self.FG, font=self.FONT_MONO,
                             relief="flat", highlightthickness=1,
                             highlightbackground=self.BORDER)
        entry_jwt.grid(row=0, column=1, sticky="ew", padx=(0, 18), pady=10)

        lbl_hint = tk.Label(dlg,
                            text="Paste JWT → email tự decode → checkin qua API (không cần browser)",
                            bg=self.BG, fg=self.FG_DIM, font=self.FONT_S)
        lbl_hint.grid(row=1, column=0, columnspan=2, pady=(0, 4))

        btn_frame = tk.Frame(dlg, bg=self.BG)
        btn_frame.grid(row=2, column=0, columnspan=2, pady=(4, 14))

        def on_confirm():
            jwt = entry_jwt.get().strip()
            if not jwt or len(jwt) < 20:
                messagebox.showwarning("Invalid JWT", "JWT quá ngắn.", parent=dlg)
                return
            dlg.destroy()
            self._set_status("Đang xử lý JWT...", self.YELLOW)
            threading.Thread(target=self._process_add_jwt, args=(jwt,), daemon=True).start()

        self._make_btn(btn_frame, "Confirm", self.BTN_BG, on_confirm).pack(side="left", padx=8)
        self._make_btn(btn_frame, "Cancel",  self.BG3,   dlg.destroy,
                       fg=self.FG_DIM).pack(side="left", padx=8)
        entry_jwt.focus_set()

    def _process_add_jwt(self, jwt: str) -> None:
        """
        Xử lý JWT mới hoàn toàn qua API — không mở browser:
          1. Decode email từ JWT payload
          2. Lấy credit qua API
          3. Checkin qua API
          4. Lưu accounts.json
          5. Sync Stacloud
        """
        # Decode email
        email = api_get_email(jwt)
        if not email:
            self.root.after(0, lambda: self._set_status(
                "Không decode được email từ JWT.", self.RED))
            return

        log.info(f"[ADD-JWT] Email: {email}")
        self.root.after(0, lambda e=email: self._set_status(
            f"Email: {e} — đang lấy credit...", self.YELLOW))

        # Lấy credit
        credit = api_get_credits(jwt)
        log.info(f"[ADD-JWT] Credit: {credit}")

        # Lưu / cập nhật accounts.json
        accounts = load_accounts()
        existing = next((a for a in accounts if a.get("email") == email), None)
        now_str  = time.strftime("%Y-%m-%d %H:%M:%S")
        if existing:
            existing["jwt"]         = jwt
            existing["last_credit"] = credit
            log.info(f"[ADD-JWT] Cập nhật JWT: {email}")
        else:
            accounts.append({
                "email":       email,
                "password":    "",
                "jwt":         jwt,
                "created":     now_str,
                "last_credit": credit,
            })
            log.info(f"[ADD-JWT] Thêm account mới: {email}")
        save_accounts(accounts)

        # Checkin qua API
        self.root.after(0, lambda e=email: self._set_status(
            f"Đang check-in cho {e}...", self.YELLOW))
        api_checkin(jwt, email)

        # Sync Stacloud
        push_jwt_to_stacloud(email, jwt)
        _push_updated_account(email)
        threading.Thread(target=auto_sync_accounts, daemon=True).start()

        self.root.after(0, lambda e=email: self._set_status(
            f"✓ Hoàn tất: {e}", self.GREEN))
        self.root.after(500, self._reload)

    def _set_status(self, msg: str, color: str = None):
        self.lbl_status.config(text=f"  {msg}", fg=color or self.FG_DIM)

    # ── Clock ─────────────────────────────────

    def _tick_clock(self):
        try:
            now_et = datetime.now(self._USA_TZ)
            self.lbl_clock.config(
                text=f"USA (ET)  {now_et.strftime('%Y-%m-%d  %H:%M:%S')}")
        except Exception:
            pass
        if self.root.winfo_exists():
            self.root.after(1000, self._tick_clock)

    # ── Auto mode ─────────────────────────────

    def _btn_toggle_auto(self):
        if self._auto_on:
            self._auto_on = False
            self.btn_auto.config(text="AUTO: OFF", bg="#2d1f00", fg=self.YELLOW)
            self.lbl_auto_info.config(text="")
            self._set_status("Auto mode stopped.", self.FG_DIM)
            log.info("[AUTO] Stopped.")
        else:
            self._auto_on = True
            self.btn_auto.config(text="AUTO: ON", bg="#1a3a1a", fg=self.GREEN)
            self._set_status("Auto mode started — check-in daily at US/ET midnight.", self.GREEN)
            log.info("[AUTO] Started.")
            if self._auto_thread is None or not self._auto_thread.is_alive():
                self._auto_thread = threading.Thread(target=self._auto_loop, daemon=True)
                self._auto_thread.start()

    def _auto_loop(self):
        """
        Check ngày US/ET mỗi 60s.
        Khi sang ngày mới → gọi api_checkin cho tất cả accounts.
        Không mở browser.
        """
        log.info("[AUTO] Background loop started.")
        while self._auto_on:
            try:
                now_et    = datetime.now(self._USA_TZ)
                today_str = now_et.strftime("%Y-%m-%d")

                if self._auto_last_day != today_str:
                    log.info(f"[AUTO] New ET day: {today_str}")
                    self.root.after(0, lambda d=today_str: self.lbl_auto_info.config(
                        text=f"  Auto running: {d} (ET) — checking in all accounts...",
                        fg=self.YELLOW))

                    local = load_accounts()
                    # Nếu không có account local nào có JWT → tải từ server
                    if not any(a.get("jwt") and len(a.get("jwt","")) > 20 for a in local):
                        log.info("[AUTO] Không có JWT local, thử đồng bộ từ server...")
                        threading.Thread(target=auto_sync_accounts, daemon=True).start()
                        time.sleep(3)
                        local = load_accounts()
                    valid = [a for a in local if a.get("jwt") and len(a.get("jwt","")) > 20]

                    for acc in valid:
                        if not self._auto_on:
                            break
                        email = acc.get("email", "")
                        self.root.after(0, lambda e=email: self._set_status(
                            f"Auto check-in: {e}...", self.YELLOW))
                        try:
                            api_checkin(acc["jwt"], email)
                        except Exception as e:
                            log.error(f"[AUTO] {email}: {e}")

                    self._auto_last_day = today_str
                    self.root.after(0, lambda d=today_str: self.lbl_auto_info.config(
                        text=f"  Auto complete: {d} (ET) — next run tomorrow midnight ET",
                        fg=self.GREEN))
                    self.root.after(0, self._reload)
                    log.info("[AUTO] All accounts processed.")

            except Exception as e:
                log.error(f"[AUTO] Loop error: {e}")

            for _ in range(60):
                if not self._auto_on:
                    break
                time.sleep(1)

        log.info("[AUTO] Loop exited.")

    def run(self):
        self.root.mainloop()


# ══════════════════════════════════════════════
# Entry points
# ══════════════════════════════════════════════

BANNER = """
+----------------------------------------------+
|       AllKey.ai Bot  -  Python 3.12          |
+----------------------------------------------+
|  1. Create Account                           |
|  2. Daily Check-in  (API, no browser)        |
|  0. Panel  (Abyss Dashboard)                 |
+----------------------------------------------+
"""


def main() -> None:
    print(BANNER)
    threading.Thread(target=auto_sync_accounts, daemon=True).start()

    choice = input("Select (0/1/2): ").strip()

    if choice == "1":
        n = int(input("How many accounts to create? [1]: ").strip() or "1")
        for i in range(n):
            log.info(f"--- Account {i+1}/{n} ---")
            try:
                create_account()
                threading.Thread(target=auto_sync_accounts, daemon=True).start()
            except Exception as e:
                log.error(f"[ERROR] Account #{i+1}: {e}")
                if input("Retry? (y/n): ").strip().lower() == "y":
                    try:
                        create_account()
                        threading.Thread(target=auto_sync_accounts, daemon=True).start()
                    except Exception as e2:
                        log.error(f"[ERROR] Retry failed: {e2}")

    elif choice == "2":
        accounts = load_accounts()
        if not accounts:
            log.error("[ERROR] No accounts found.")
            sys.exit(1)
        print(f"\nAccounts ({len(accounts)}):")
        for i, acc in enumerate(accounts, 1):
            print(f"  [{i}] {acc['email']}  |  Credit: {acc.get('last_credit','?')}  "
                  f"|  Check-in: {acc.get('last_checkin','never')}")
        sel = input("\nSelect (number / 'all'): ").strip().lower()
        if sel == "all":
            run_checkin_all()
        else:
            try:
                acc = accounts[int(sel) - 1]
                api_checkin(acc["jwt"], acc["email"])
            except (ValueError, IndexError):
                log.error("[ERROR] Invalid selection")

    elif choice == "0":
        AbyssPanel().run()

    else:
        log.error("[ERROR] Invalid choice")
        main()


if __name__ == "__main__":
    main()
