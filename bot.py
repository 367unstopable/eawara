"""
AllKey.ai Bot - Python 3.12
Features:
  1. Create Account  - generate temp mail (mail.tm) -> register allkey.ai -> save JWT
  2. Daily Check-in  - load JWT -> claim credit +2 daily (retry every 30s on failure)
  3. Panel           - GUI dashboard via Abyss API server

Uses plain Selenium (no undetected-chromedriver).
Chrome runs with images/video/audio disabled to reduce CPU/RAM usage.
"""

import sys
import json
import time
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
from selenium.common.exceptions import TimeoutException, WebDriverException

# ──────────────────────────────────────────────
# Config
# ──────────────────────────────────────────────
ACCOUNTS_FILE = Path("accounts.json")
ALLKEY_URL    = "https://allkey.ai"
MAILTM_API    = "https://api.mail.tm"
ABYSS_BASE    = "http://ofjp1.stacloudnodes.eu.cc:36666"
ABYSS_API_KEY = "abyss"
ABYSS_HEADERS = {"X-API-Key": ABYSS_API_KEY, "Content-Type": "application/json"}
CONFIG_FILE   = Path("panel_config.json")

# Force UTF-8 output on Windows to prevent garbled characters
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
# Chrome driver - images/video/audio disabled
# (used for account creation & auto check-in)
# ══════════════════════════════════════════════

def make_driver(headless: bool = False) -> webdriver.Chrome:
    opts = Options()

    # Block images, plugins, media at profile level
    prefs = {
        "profile.default_content_setting_values": {
            "images":        2,
            "plugins":       2,
            "popups":        2,
            "geolocation":   2,
            "notifications": 2,
            "media_stream":  2,
        },
        "profile.managed_default_content_settings.media_stream": 2,
        "profile.content_settings.exceptions.automatic_downloads.*.setting": 2,
    }
    opts.add_experimental_option("prefs", prefs)

    # Performance flags
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--disable-software-rasterizer")
    opts.add_argument("--disable-extensions")
    opts.add_argument("--disable-background-networking")
    opts.add_argument("--disable-background-timer-throttling")
    opts.add_argument("--disable-backgrounding-occluded-windows")
    opts.add_argument("--disable-renderer-backgrounding")
    opts.add_argument("--disable-features=TranslateUI,BlinkGenPropertyTrees")
    opts.add_argument("--blink-settings=imagesEnabled=false")
    opts.add_argument("--disable-web-security")
    opts.add_argument("--window-size=1280,900")
    opts.add_argument("--mute-audio")

    if headless:
        opts.add_argument("--headless=new")

    # Hide automation flags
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
    """
    Chrome with full media support - images, video, audio all enabled.
    Used when opening an account from the panel GUI for normal browsing.
    """
    opts = Options()

    # Only block popups and notifications - allow everything else
    prefs = {
        "profile.default_content_setting_values": {
            "popups":        2,
            "notifications": 2,
        },
    }
    opts.add_experimental_option("prefs", prefs)

    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-web-security")
    opts.add_argument("--window-size=1366,768")

    # Hide automation flags
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)

    driver = webdriver.Chrome(options=opts)
    driver.execute_cdp_cmd(
        "Page.addScriptToEvaluateOnNewDocument",
        {"source": "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})"}
    )
    driver.set_page_load_timeout(60)
    return driver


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


def click_js(driver, el) -> None:
    driver.execute_script("arguments[0].click();", el)


def run_js(driver, script: str):
    return driver.execute_script(script)


def dismiss_continue(driver, wait: int = 5) -> None:
    """Click the Continue button if it appears on page load."""
    try:
        btn = WebDriverWait(driver, wait).until(
            EC.element_to_be_clickable((
                By.XPATH,
                "//button[contains(@class,'bg-primary') and normalize-space(text())='Continue']"
                " | "
                "//button[normalize-space(text())='Continue']"
            ))
        )
        click_js(driver, btn)
        log.info("[OK] Clicked Continue")
        time.sleep(1)
    except TimeoutException:
        pass


def _load_config() -> dict:
    if CONFIG_FILE.exists():
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"default_email": None}


def _save_config(cfg: dict) -> None:
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


# ══════════════════════════════════════════════
# Mail.tm - temporary mailbox
# ══════════════════════════════════════════════

class MailTM:

    def __init__(self):
        self.session = requests.Session()
        self.session.headers["Content-Type"] = "application/json"
        self.session.headers["User-Agent"] = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
        self.address  = None
        self.password = None
        self._token   = None

    def _rand_pass(self, n: int = 16) -> str:
        return "".join(random.choices(string.ascii_letters + string.digits + "!@#$", k=n))

    def _request(self, method: str, url: str, **kwargs):
        """API call with automatic exponential backoff on HTTP 429."""
        max_retries = 6
        wait = 10
        for attempt in range(1, max_retries + 1):
            try:
                r = self.session.request(method, url, timeout=20, **kwargs)
                if r.status_code == 429:
                    retry_after = int(r.headers.get("Retry-After", wait))
                    actual_wait = max(retry_after, wait)
                    log.warning(f"[429] Rate limited - waiting {actual_wait}s (attempt {attempt}/{max_retries})")
                    time.sleep(actual_wait)
                    wait = min(wait * 2, 120)
                    continue
                r.raise_for_status()
                return r
            except requests.exceptions.ConnectionError:
                if attempt == max_retries:
                    raise
                log.warning(f"[NET] Connection error - retry in {wait}s")
                time.sleep(wait)
                wait = min(wait * 2, 120)
        raise RuntimeError(f"Still rate limited after {max_retries} attempts: {url}")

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
        self._request(
            "POST", f"{MAILTM_API}/accounts",
            json={"address": self.address, "password": self.password},
        )
        log.info("[MAIL] Mailbox created OK")
        time.sleep(3)
        self._auth()
        return {"address": self.address, "password": self.password}

    def _auth(self) -> None:
        r = self._request(
            "POST", f"{MAILTM_API}/token",
            json={"address": self.address, "password": self.password},
        )
        self._token = r.json()["token"]
        self.session.headers["Authorization"] = f"Bearer {self._token}"
        log.info("[MAIL] Auth OK")

    def wait_for_otp(self, timeout: int = 180) -> str:
        """Poll inbox every 10s, return 6-digit OTP when found."""
        log.info("[OTP] Waiting for OTP from mail.tm (polling every 10s)...")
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
                log.warning(f"[OTP] Poll error: {e} - retrying in 10s")

            remaining = int(deadline - time.time())
            log.info(f"[OTP] No mail yet - {remaining}s remaining")
            time.sleep(10)

        raise TimeoutError("OTP wait timeout")


# ══════════════════════════════════════════════
# Feature 1 - Create Account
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
        # Open site
        log.info(f"[BROWSER] Opening {ALLKEY_URL}")
        driver.get(ALLKEY_URL)
        time.sleep(2)
        dismiss_continue(driver)

        # Click Sign In
        log.info("[BROWSER] Clicking Sign In...")
        sign_in_btn = WebDriverWait(driver, 20).until(
            EC.element_to_be_clickable((
                By.XPATH,
                "//button[contains(@class,'bg-primary') and contains(.,'Sign In')]"
                " | "
                "//button[contains(@class,'border-primary') and contains(.,'Sign In')]"
            ))
        )
        click_js(driver, sign_in_btn)
        time.sleep(1.5)

        # Enter email
        log.info(f"[BROWSER] Entering email: {email}")
        email_input = WebDriverWait(driver, 15).until(
            EC.visibility_of_element_located((By.CSS_SELECTOR, "input[type='email']"))
        )
        email_input.clear()
        email_input.send_keys(email)
        time.sleep(0.5)

        # Click Send Code
        log.info("[BROWSER] Clicking Send Code...")
        send_btn = WebDriverWait(driver, 10).until(
            EC.element_to_be_clickable((By.XPATH, "//button[contains(.,'Send Code')]"))
        )
        click_js(driver, send_btn)
        time.sleep(2)

        # Fetch OTP in background thread (non-blocking)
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

        # Enter OTP
        log.info(f"[BROWSER] Entering OTP: {otp}")
        otp_input = WebDriverWait(driver, 15).until(
            EC.visibility_of_element_located((
                By.CSS_SELECTOR, "input[placeholder='Verification Code']"
            ))
        )
        otp_input.clear()
        for ch in otp:
            otp_input.send_keys(ch)
            time.sleep(0.08)
        time.sleep(1)

        # Click Sign In button (appears after OTP input)
        log.info("[BROWSER] Clicking Sign In after OTP...")
        try:
            signin_btn = WebDriverWait(driver, 10).until(
                EC.element_to_be_clickable((
                    By.XPATH,
                    "//button["
                    "  contains(@class,'bg-primary') and "
                    "  contains(@class,'rounded-xl') and "
                    "  (contains(.,'Sign In') or contains(.,'Verify') or contains(.,'Continue'))"
                    "]"
                ))
            )
            # Wait for button to become enabled (disabled while OTP incomplete)
            for _ in range(20):
                if not driver.execute_script("return arguments[0].disabled;", signin_btn):
                    break
                time.sleep(0.3)
            click_js(driver, signin_btn)
            log.info("[BROWSER] Sign In clicked OK")
        except TimeoutException:
            log.info("[BROWSER] No Sign In button found - site auto-submitted")

        time.sleep(3)

        # Extract JWT from localStorage
        log.info("[AUTH] Extracting JWT token...")
        for _ in range(12):
            jwt_token = run_js(driver, "return localStorage.getItem('session_token');")
            if jwt_token:
                break
            time.sleep(2)

        if not jwt_token:
            raise RuntimeError("session_token not found in localStorage")

        log.info(f"[AUTH] JWT: {jwt_token[:50]}...")

        # Save to accounts.json - only if JWT was successfully obtained
        accounts = load_accounts()
        # Deduplicate: replace existing entry with same email
        accounts = [a for a in accounts if a.get("email") != email]
        accounts.append({
            "email":    email,
            "password": mail_info["password"],
            "jwt":      jwt_token,
            "created":  time.strftime("%Y-%m-%d %H:%M:%S"),
        })
        save_accounts(accounts)
        log.info(f"[SAVED] Account saved: {email}")

        # Auto check-in immediately after account creation
        log.info(f"[CHECKIN] Auto check-in after account creation: {email}")
        _do_checkin_on_driver(driver, jwt_token, email)

    finally:
        driver.quit()
        log.info("[DONE] Account creation finished\n")


# ══════════════════════════════════════════════
# Feature 2 - Daily Check-in (retry every 30s)
# ══════════════════════════════════════════════

def _do_checkin_on_driver(driver, jwt: str, email: str) -> None:
    """
    Run check-in on an already-open driver instance.
    Injects JWT, refreshes, then executes check-in JS.
    Retries up to 3 times on failure (no infinite loop - caller controls lifecycle).
    """
    try:
        # Make sure JWT is in localStorage
        driver.execute_script(INJECT_JWT_JS, jwt)
        driver.refresh()
        time.sleep(3)
        dismiss_continue(driver)

        for attempt in range(1, 4):
            log.info(f"[CHECKIN] Attempt #{attempt} on existing driver for {email}")
            try:
                driver.set_script_timeout(15)
                result = driver.execute_async_script(CHECKIN_JS)
                log.info(f"[CHECKIN] JS result: {result}")
                if result and result.get("ok"):
                    credit_after = get_credit(driver)
                    bonus = result.get("bonus", "?")
                    log.info(f"[CHECKIN] Success! +{bonus} credit. Total: {credit_after}")
                    _update_credit(email, credit_after)
                    return
                msg = (result or {}).get("msg", "Unknown")
                if any(k in msg.lower() for k in ["already", "today", "locked"]):
                    log.info(f"[CHECKIN] {msg} - already claimed today")
                    # Đọc credit hiện tại và cập nhật dù đã checkin rồi
                    current = get_credit(driver)
                    if current is not None:
                        _update_credit(email, current)
                    return
                log.warning(f"[CHECKIN] {msg} - retrying in 30s...")
            except Exception as e:
                log.warning(f"[CHECKIN] Error: {e}")
            if attempt < 3:
                time.sleep(30)
                try:
                    driver.refresh()
                    time.sleep(2)
                    dismiss_continue(driver)
                except Exception:
                    pass
    except Exception as e:
        log.error(f"[CHECKIN] _do_checkin_on_driver failed: {e}")

CHECKIN_JS = """
var done = arguments[arguments.length - 1];
(function() {
    function findCreditBtn() {
        return [...document.querySelectorAll("button")]
            .find(b => b.querySelector('svg path[d^="M13 2L3 14"]'));
    }
    function findDailyBtn() {
        return [...document.querySelectorAll("button")]
            .find(b => /daily\\s*check.?in/i.test(b.innerText.trim()));
    }
    function findModal() {
        var h2 = [...document.querySelectorAll("h2")]
            .find(el => /daily\\s*check.?in/i.test(el.textContent.trim()));
        if (!h2) return null;
        return h2.closest("div[class*='max-w']") || h2.parentElement.parentElement;
    }
    function findClaimBtn(modal) {
        var btns = [...modal.querySelectorAll("button")];
        // A: bg-primary + "check in" text
        var b = btns.find(function(b) {
            return /check\\s*in/i.test(b.innerText) &&
                   (b.className.indexOf('bg-primary') !== -1 ||
                    b.querySelector("span[class*='bg-primary']"));
        });
        if (b) return b;
        // B: "Check in +N"
        b = btns.find(function(b) {
            return /check\\s*in\\s*\\+\\s*\\d+/i.test(b.innerText);
        });
        if (b) return b;
        // C: any enabled button with "+N"
        b = btns.find(function(b) {
            return !b.disabled && /\\+\\s*\\d+/.test(b.innerText);
        });
        return b || null;
    }

    // Step 1: click credit button
    var creditBtn = findCreditBtn();
    if (!creditBtn) { done({ ok: false, msg: "Credit button not found" }); return; }
    creditBtn.click();

    setTimeout(function() {
        // Step 2: click Daily Check-in
        var dailyBtn = findDailyBtn();
        if (!dailyBtn) { done({ ok: false, msg: "Daily Check-in button not found" }); return; }
        dailyBtn.click();

        setTimeout(function() {
            // Step 3: find modal (retry up to 10 x 300ms)
            var tries = 0;
            function waitModal() {
                var modal = findModal();
                if (!modal) {
                    if (++tries < 10) { setTimeout(waitModal, 300); return; }
                    done({ ok: false, msg: "Daily Check-in modal not open" }); return;
                }

                // Step 4: find claim button
                var claimBtn = findClaimBtn(modal);
                if (!claimBtn) {
                    done({ ok: false, msg: "Claim button not found or already checked in today" }); return;
                }
                if (claimBtn.disabled) {
                    done({ ok: false, msg: "Already checked in or button locked" }); return;
                }

                var bonusMatch = claimBtn.innerText.match(/\\+\\s*(\\d+)/);
                var bonus = bonusMatch ? parseInt(bonusMatch[1]) : 0;

                claimBtn.click();
                setTimeout(function() {
                    done({ ok: true, bonus: bonus, msg: "Check-in +" + bonus + " OK | " + claimBtn.innerText.trim() });
                }, 1500);
            }
            waitModal();
        }, 800);
    }, 600);
})();
"""

GET_CREDIT_JS = """
// Sync-only: read from DOM button that shows credit count
(function() {
    const allBtns = [...document.querySelectorAll("button")];
    const btn = allBtns.find(b => {
        const sp = b.querySelector('span.text-xs');
        return sp && /^\\d+(\\.\\d+)?$/.test(sp.textContent.trim());
    });
    if (!btn) return null;
    const txt = btn.querySelector('span.text-xs').textContent.trim();
    const n = Number(txt);
    return Number.isFinite(n) ? n : null;
})();
"""

GET_CREDIT_API_JS = """
var done = arguments[arguments.length - 1];
(function() {
    var token = localStorage.getItem('session_token');
    if (!token) { done({error: 'no_token'}); return; }

    // Primary endpoint (confirmed from network tab)
    var endpoints = [
        'https://api.allkey.ai/api/user/credits',
        '/api/user/credits',
        '/api/credits',
        '/credits'
    ];

    var idx = 0;
    var dbg = [];
    function tryNext() {
        if (idx >= endpoints.length) { done({error: 'all_failed', log: dbg}); return; }
        var ep = endpoints[idx++];
        fetch(ep, {
            headers: { 'Authorization': 'Bearer ' + token,
                       'Content-Type': 'application/json' }
        }).then(function(r) {
            var status = r.status;
            if (!r.ok) { dbg.push(ep + ':' + status); tryNext(); return; }
            return r.json().then(function(d) {
                dbg.push(ep + ':' + status + ':OK');
                if (!d) { tryNext(); return; }
                var c = undefined;
                if (d.data !== undefined && d.data !== null) {
                    c = d.data.credits !== undefined ? d.data.credits
                      : d.data.credit  !== undefined ? d.data.credit
                      : d.data.balance !== undefined ? d.data.balance
                      : d.data.point   !== undefined ? d.data.point
                      : undefined;
                }
                if (c === undefined) {
                    c = d.credits !== undefined ? d.credits
                      : d.credit  !== undefined ? d.credit
                      : d.balance !== undefined ? d.balance
                      : d.point   !== undefined ? d.point
                      : undefined;
                }
                if (c !== undefined && c !== null && isFinite(Number(c))) {
                    done({value: Number(c), ep: ep, log: dbg});
                } else {
                    dbg.push('parse_fail:' + JSON.stringify(d).slice(0,60));
                    tryNext();
                }
            });
        }).catch(function(e) { dbg.push(ep + ':catch:' + String(e).slice(0,40)); tryNext(); });
    }
    tryNext();
})();
"""

GET_EMAIL_API_JS = """
var done = arguments[arguments.length - 1];
(function() {
    var token = localStorage.getItem('session_token');
    if (!token) { done(null); return; }
    var endpoints = ['/api/user', '/api/me', '/api/auth/user',
                     '/api/profile', '/api/account'];
    var idx = 0;
    function tryNext() {
        if (idx >= endpoints.length) { done(null); return; }
        var ep = endpoints[idx++];
        fetch(ep, {
            headers: { 'Authorization': 'Bearer ' + token,
                       'Content-Type': 'application/json' }
        }).then(function(r) {
            if (!r.ok) { tryNext(); return; }
            return r.json();
        }).then(function(d) {
            if (!d) { tryNext(); return; }
            var email = d.email
                     || (d.user && d.user.email)
                     || (d.data && d.data.email)
                     || (d.profile && d.profile.email)
                     || (d.account && d.account.email)
                     || null;
            if (email && email.indexOf('@') !== -1) { done(email); }
            else { tryNext(); }
        }).catch(function() { tryNext(); });
    }
    tryNext();
})();
"""

GET_EMAIL_JS = r"""
// 1. Redux / React store via __NEXT_DATA__
try {
    const nd = window.__NEXT_DATA__;
    if (nd) {
        const s = JSON.stringify(nd);
        const m = s.match(/"email"\s*:\s*"([^"@]+@[^"]+)"/);
        if (m) return m[1];
    }
} catch(e) {}

// 2. localStorage keys that might hold user object
const lsKeys = Object.keys(localStorage);
for (const k of lsKeys) {
    try {
        const val = localStorage.getItem(k);
        if (!val || val.length > 5000) continue;
        const obj = JSON.parse(val);
        const email = obj?.email || obj?.user?.email || obj?.data?.email
                   || obj?.profile?.email || obj?.account?.email;
        if (email && email.includes("@")) return email;
    } catch(e) {}
}

// 3. Scan visible DOM for email-like text near avatar / profile
const all = [...document.querySelectorAll("span, p, div, a")];
for (const el of all) {
    const t = (el.textContent || "").trim();
    if (/^[^\s@]{1,60}@[^\s@]{2,60}\.[^\s.]{2,10}$/.test(t)) return t;
}

return null;
"""

INJECT_JWT_JS = """
const t = arguments[0];
if (t && t.trim()) { localStorage.setItem('session_token', t.trim()); return true; }
return false;
"""


def get_credit(driver) -> int | None:
    """
    Lấy credit:
      1. Thử gọi /credits API qua execute_async_script (callback pattern)
      2. Fallback: đọc DOM button, retry 5 lần
    """
    # Method 1: API call
    try:
        driver.set_script_timeout(12)
        result = driver.execute_async_script(GET_CREDIT_API_JS)
        if isinstance(result, dict):
            if "value" in result:
                val = int(float(result["value"]))
                log.info(f"[CREDIT] API ok via {result.get('ep','')} → {val}  |  {result.get('log','')}")
                return val
            else:
                log.warning(f"[CREDIT] API failed: {result.get('error','')}  |  {result.get('log','')}")
        elif result is not None:
            val = int(float(result))
            log.info(f"[CREDIT] Got from API: {val}")
            return val
    except Exception as e:
        log.warning(f"[CREDIT] API method failed: {e}")

    # Method 2: DOM scan với retry
    for attempt in range(5):
        try:
            result = driver.execute_script(GET_CREDIT_JS)
            if result is not None:
                val = int(float(result))
                log.info(f"[CREDIT] Got from DOM (attempt {attempt+1}): {val}")
                return val
        except Exception:
            pass
        time.sleep(0.8)

    log.warning("[CREDIT] Could not read credit from API or DOM")
    return None


def daily_checkin_loop(jwt: str, email: str, interval: int = 30) -> None:
    log.info(f"[CHECKIN] Starting for: {email}")
    driver = make_driver(headless=False)

    try:
        driver.get(ALLKEY_URL)
        time.sleep(2)
        dismiss_continue(driver)

        log.info("[CHECKIN] Injecting JWT...")
        if not driver.execute_script(INJECT_JWT_JS, jwt):
            raise ValueError("JWT is empty or invalid")
        driver.refresh()
        time.sleep(3)
        dismiss_continue(driver)

        credit_before = get_credit(driver)
        log.info(f"[CHECKIN] Current credit: {credit_before}")

        attempt = 0
        while True:
            attempt += 1
            log.info(f"[CHECKIN] Attempt #{attempt}...")
            try:
                driver.set_script_timeout(15)
                result = driver.execute_async_script(CHECKIN_JS)
                log.info(f"[CHECKIN] JS result: {result}")

                if result and result.get("ok"):
                    time.sleep(2)
                    credit_after = get_credit(driver)
                    bonus = result.get("bonus", "?")
                    log.info(f"[CHECKIN] Success! +{bonus} credit. {credit_before} -> {credit_after}")
                    _update_credit(email, credit_after)
                    break

                msg = (result or {}).get("msg", "Unknown error")
                if any(k in msg.lower() for k in ["already", "today", "locked"]):
                    log.info(f"[CHECKIN] {msg} - stopping retry")
                    # Vẫn cập nhật credit hiện tại dù đã checkin rồi
                    _update_credit(email, credit_before)
                    break

                log.warning(f"[CHECKIN] {msg} - retrying in {interval}s...")

            except WebDriverException as e:
                log.error(f"[CHECKIN] WebDriver error: {e} - retrying in {interval}s...")

            time.sleep(interval)
            try:
                driver.refresh()
                time.sleep(2)
                dismiss_continue(driver)
            except Exception:
                pass

    finally:
        driver.quit()
        log.info(f"[DONE] Check-in finished: {email}\n")


def _update_credit(email: str, credit) -> None:
    accounts = load_accounts()
    for acc in accounts:
        if acc.get("email") == email:
            acc["last_credit"]  = credit
            acc["last_checkin"] = time.strftime("%Y-%m-%d %H:%M:%S")
    save_accounts(accounts)
    # Push updated data to Abyss immediately
    threading.Thread(target=_push_updated_account, args=(email,), daemon=True).start()


def run_checkin_all(interval: int = 30) -> None:
    accounts = load_accounts()
    if not accounts:
        log.error("[ERROR] No accounts found. Run feature 1 first.")
        return
    log.info(f"[CHECKIN] Running for {len(accounts)} account(s)")
    for acc in accounts:
        jwt   = acc.get("jwt")
        email = acc.get("email", "?")
        if not jwt:
            log.warning(f"[SKIP] No JWT for {email}")
            continue
        daily_checkin_loop(jwt=jwt, email=email, interval=interval)


# ══════════════════════════════════════════════
# Auto-sync to Abyss (runs silently in background)
# ══════════════════════════════════════════════

def _abyss_get_existing_emails() -> set:
    """Fetch emails already on Abyss server."""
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


def auto_sync_accounts() -> None:
    """
    Check accounts.json against Abyss server.
    Only upload accounts that:
      - have a valid JWT
      - are not already on the server
    Deduplicates local file by email before syncing.
    Runs silently (no exceptions raised).
    """
    local = load_accounts()
    if not local:
        return

    # Step 1: deduplicate local accounts.json by email (keep last entry)
    seen_emails: dict = {}
    for acc in local:
        email = acc.get("email", "")
        if email:
            seen_emails[email] = acc  # later entry overwrites earlier
    deduped = list(seen_emails.values())

    if len(deduped) != len(local):
        log.info(f"[SYNC] Deduped local file: {len(local)} -> {len(deduped)} accounts")
        save_accounts(deduped)
        local = deduped

    # Step 2: only keep accounts with a valid JWT
    valid = [a for a in local if a.get("jwt") and len(a.get("jwt", "")) > 20]
    if len(valid) != len(local):
        log.info(f"[SYNC] Skipping {len(local) - len(valid)} account(s) with no valid JWT")

    if not valid:
        return

    # Step 3: check what's already on server
    existing = _abyss_get_existing_emails()
    new_accs  = [a for a in valid if a.get("email") not in existing]

    if not new_accs:
        log.info("[SYNC] All valid accounts already synced to Abyss.")
        return

    # Step 4: assign id if missing
    for i, acc in enumerate(local, 1):
        acc.setdefault("id", i)
    save_accounts(local)

    payload = [
        {
            "email":        a.get("email", ""),
            "password":     a.get("password", ""),
            "jwt":          a.get("jwt", ""),
            "created":      a.get("created", ""),
            "last_credit":  a.get("last_credit", None),
            "last_checkin": a.get("last_checkin", None),
        }
        for a in new_accs
    ]

    log.info(f"[SYNC] Uploading {len(payload)} new account(s) to Abyss...")
    try:
        r = requests.post(
            f"{ABYSS_BASE}/api/accounts",
            headers={"X-API-Key": ABYSS_API_KEY, "Content-Type": "application/json"},
            json={"accounts": payload},
            timeout=20,
        )
        if r.status_code in (200, 201):
            log.info(f"[SYNC] OK - {len(payload)} account(s) uploaded.")
        else:
            log.warning(f"[SYNC] HTTP {r.status_code} - {r.text[:200]}")
    except Exception as e:
        log.warning(f"[SYNC] Failed: {e}")


# ══════════════════════════════════════════════
# Abyss API helpers
# ══════════════════════════════════════════════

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
    """Re-upload a single account's latest data to Abyss (upsert via batch endpoint)."""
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


# ══════════════════════════════════════════════
# Fetch / Push JWT via Stacloud API
# ══════════════════════════════════════════════

def fetch_jwt_from_stacloud(email: str) -> str | None:
    """
    Lấy JWT của một account từ Stacloud server.
    Trả về JWT string hoặc None nếu không tìm thấy / lỗi.
    """
    try:
        r = requests.get(
            f"{ABYSS_BASE}/api/accounts/{email}/jwt",
            headers={"X-API-Key": ABYSS_API_KEY},
            timeout=10,
        )
        if r.status_code == 200:
            data = r.json()
            jwt  = data.get("jwt", "")
            if jwt and len(jwt) > 20:
                log.info(f"[STACLOUD] JWT fetched for {email}: {jwt[:30]}...")
                return jwt
        elif r.status_code == 404:
            log.info(f"[STACLOUD] No JWT stored on server for {email}")
        else:
            log.warning(f"[STACLOUD] Fetch JWT HTTP {r.status_code}: {r.text[:100]}")
    except Exception as e:
        log.warning(f"[STACLOUD] fetch_jwt_from_stacloud error: {e}")
    return None


def push_jwt_to_stacloud(email: str, jwt: str) -> bool:
    """
    Cập nhật JWT của account trên Stacloud server.
    Trả về True nếu thành công.
    """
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
        log.warning(f"[STACLOUD] Push JWT HTTP {r.status_code}: {r.text[:100]}")
    except Exception as e:
        log.warning(f"[STACLOUD] push_jwt_to_stacloud error: {e}")
    return False

class AbyssPanel:

    # Color palette (GitHub dark)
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

        # Auto mode state
        self._auto_on         = False
        self._auto_thread     = None
        self._auto_last_day   = None   # US/Eastern date string last checked in
        self._USA_TZ          = ZoneInfo("America/New_York")

        self._build_ui()
        self._reload()
        self.root.after(500, self._auto_select_default)
        self.root.after(1000, self._tick_clock)   # start USA clock

    # ── Fonts ─────────────────────────────────

    def _setup_fonts(self):
        from tkinter import font as tkfont
        avail = set(tkfont.families())
        base = next((f for f in ("Segoe UI", "Inter", "Helvetica Neue",
                                 "Roboto", "Arial") if f in avail), "TkDefaultFont")
        mono = next((f for f in ("JetBrains Mono", "Cascadia Code",
                                 "Consolas", "Menlo", "Courier New")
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
        value = tk.Label(inner, text="0", bg=self.BG2,
                         fg=self.FG, font=self.FONT_NUM)
        value.pack(anchor="w")
        return card, value

    # ── Build UI ──────────────────────────────

    def _build_ui(self):
        # Header bar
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

        # Right side of header: clock + reload
        right_box = tk.Frame(inner, bg=self.BG2)
        right_box.pack(side="right")

        self.lbl_clock = tk.Label(right_box, text="",
                                  bg=self.BG2, fg=self.FG_DIM,
                                  font=self.FONT_S, anchor="e")
        self.lbl_clock.pack(anchor="e", pady=(0, 4))

        self._make_btn(right_box, "Reload", self.BG3,
                       self._reload, fg=self.FG).pack(side="right")

        # Accent divider
        tk.Frame(self.root, bg=self.ACCENT, height=2).pack(fill="x")

        # Stat cards
        stats = tk.Frame(self.root, bg=self.BG)
        stats.pack(fill="x", padx=16, pady=(14, 0))
        stats.columnconfigure((0, 1), weight=1, uniform="c")
        c1, self.lbl_total  = self._make_card(stats, "Accounts",     self.ACCENT)
        c2, self.lbl_credit = self._make_card(stats, "Total Credit", self.YELLOW)
        c1.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        c2.grid(row=0, column=1, sticky="ew", padx=(6, 0))

        # Status bar (packed to bottom first so it stays there)
        self.lbl_status = tk.Label(self.root, text="",
                                   bg=self.BG2, fg=self.FG_DIM,
                                   font=self.FONT_S, anchor="w",
                                   padx=16, pady=6)
        self.lbl_status.pack(fill="x", side="bottom")

        # Auto-mode info bar
        self.lbl_auto_info = tk.Label(self.root, text="",
                                      bg=self.BG3, fg=self.GREEN,
                                      font=self.FONT_S, anchor="w",
                                      padx=16, pady=4)
        self.lbl_auto_info.pack(fill="x", side="bottom")

        # Button bar
        btn_bar = tk.Frame(self.root, bg=self.BG)
        btn_bar.pack(fill="x", side="bottom", padx=16, pady=12)

        self._make_btn(btn_bar, "Add JWT",
                       "#b45309", self._btn_add_jwt).pack(side="left", padx=(0, 8))
        self._make_btn(btn_bar, "Login",
                       self.BTN2_BG, self._btn_login).pack(side="left", padx=8)
        self._make_btn(btn_bar, "Claim Credit",
                       self.BTN_BG, self._btn_checkin).pack(side="left", padx=8)
        self._make_btn(btn_bar, "Set Default",
                       self.BTN3_BG, self._btn_set_default).pack(side="left", padx=8)

        # AUTO toggle button
        self.btn_auto = tk.Button(
            btn_bar, text="AUTO: OFF",
            bg="#2d1f00", fg=self.YELLOW,
            font=self.FONT_B, relief="flat", bd=0,
            padx=18, pady=8, cursor="hand2",
            command=self._btn_toggle_auto
        )
        self.btn_auto.pack(side="left", padx=8)

        self._make_btn(btn_bar, "Close",
                       self.BG3, self.root.destroy,
                       fg=self.FG_DIM).pack(side="right")

        # Account table
        tbl_frame = tk.Frame(self.root, bg=self.BG2,
                             highlightthickness=1, highlightbackground=self.BORDER)
        tbl_frame.pack(fill="both", expand=True, padx=16, pady=(14, 0))

        cols = ("default", "id", "email", "credit", "checkin")
        self.tree = ttk.Treeview(tbl_frame, columns=cols,
                                 show="headings", selectmode="browse")

        style = ttk.Style()
        style.theme_use("clam")
        style.configure("Treeview",
                        background=self.BG2, foreground=self.FG,
                        fieldbackground=self.BG2, font=self.FONT,
                        rowheight=34, borderwidth=0)
        style.configure("Treeview.Heading",
                        background=self.BG3, foreground=self.ACCENT,
                        font=self.FONT_B, relief="flat",
                        padding=(8, 8), borderwidth=0)
        style.map("Treeview",
                  background=[("selected", self.SEL_BG)],
                  foreground=[("selected", self.SEL_FG)])
        style.map("Treeview.Heading",
                  background=[("active", self.BORDER)])
        style.configure("Vertical.TScrollbar",
                        background=self.BG3, troughcolor=self.BG2,
                        bordercolor=self.BG2, arrowcolor=self.FG_DIM,
                        lightcolor=self.BG3, darkcolor=self.BG3, relief="flat")
        style.map("Vertical.TScrollbar",
                  background=[("active", self.BORDER)])

        heads = {
            "default": "Default",
            "id":      "#",
            "email":   "Email",
            "credit":  "Credit",
            "checkin": "Last Check-in",
        }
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
                data          = _fetch_panel_accounts()
                self.accounts = data.get("accounts", [])
                total         = data.get("total", len(self.accounts))
                total_credit  = data.get("total_credit", 0)
                self.root.after(0, lambda: self._populate(total, total_credit))
            except Exception as e:
                self.root.after(0, lambda: self._set_status(
                    f"Load error: {e}", self.RED))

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
                             values=(tick, i, email, credit, checkin),
                             tags=(tag,))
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

    # ── Actions ───────────────────────────────

    def _get_local_acc(self):
        if not self.selected_email:
            messagebox.showwarning("No Selection", "Please select an account first.")
            return None
        local = load_accounts()
        acc   = next((a for a in local if a.get("email") == self.selected_email), None)
        if not acc:
            messagebox.showerror(
                "Not Found",
                f"No JWT found for:\n{self.selected_email}\n\n"
                "Run feature 1 (Create Account) first."
            )
            return None
        return acc

    def _btn_login(self):
        acc = self._get_local_acc()
        if not acc:
            return
        self._set_status(f"Opening Chrome for {acc['email']}...", self.ACCENT)

        def run():
            # Full driver - images/video/audio enabled for normal browsing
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

                # Keep the browser alive until the window is closed by the user
                log.info(f"[LOGIN] Browser open for {acc['email']} - keeping alive until closed")
                while True:
                    try:
                        # Check if browser window still exists
                        _ = driver.window_handles
                        time.sleep(5)
                    except Exception:
                        # Window was closed by user
                        log.info(f"[LOGIN] Browser closed by user for {acc['email']}")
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
        acc = self._get_local_acc()
        if not acc:
            return
        self._set_status(f"Running check-in for {acc['email']}...", self.YELLOW)
        threading.Thread(
            target=daily_checkin_loop,
            kwargs={"jwt": acc["jwt"], "email": acc["email"], "interval": 30},
            daemon=True,
        ).start()
        self.root.after(4000, self._reload)

    def _btn_set_default(self):
        if not self.selected_email:
            messagebox.showwarning("No Selection", "Please select an account first.")
            return
        self.default_email        = self.selected_email
        self.cfg["default_email"] = self.selected_email
        _save_config(self.cfg)
        self._set_status(f"Default set: {self.selected_email}", self.GREEN)
        self._populate(
            len(self.accounts),
            sum(a.get("last_credit", 0) or 0 for a in self.accounts)
        )

    def _btn_add_jwt(self):
        """
        Dialog chỉ có 1 field JWT.
        Nhấn Confirm -> browser inject JWT -> tự lấy email từ site -> checkin -> lưu.
        """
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
                            text="Paste JWT -> Confirm -> bot tự login và lấy email từ site",
                            bg=self.BG, fg=self.FG_DIM, font=self.FONT_S)
        lbl_hint.grid(row=1, column=0, columnspan=2, pady=(0, 4))

        btn_frame = tk.Frame(dlg, bg=self.BG)
        btn_frame.grid(row=2, column=0, columnspan=2, pady=(4, 14))

        def on_confirm():
            jwt = entry_jwt.get().strip()
            if not jwt:
                messagebox.showwarning("Missing Input", "Vui lòng paste JWT token.", parent=dlg)
                return
            if len(jwt) < 20:
                messagebox.showwarning("Invalid JWT", "JWT quá ngắn, kiểm tra lại.", parent=dlg)
                return
            dlg.destroy()
            self._set_status("Đang mở browser để xác thực JWT...", self.YELLOW)
            threading.Thread(target=self._process_add_jwt, args=(None, jwt), daemon=True).start()

        self._make_btn(btn_frame, "Confirm", self.BTN_BG, on_confirm).pack(side="left", padx=8)
        self._make_btn(btn_frame, "Cancel",  self.BG3,   dlg.destroy,
                       fg=self.FG_DIM).pack(side="left", padx=8)

        entry_jwt.focus_set()

    def _process_add_jwt(self, email_hint, jwt: str) -> None:
        """
        1. Mở browser, inject JWT, reload
        2. Lấy email từ site (GET_EMAIL_API_JS callback + DOM fallback)
        3. Lấy credit
        4. Checkin
        5. Lưu accounts.json
        6. Sync Stacloud + reload panel
        """
        driver = make_driver(headless=False)
        try:
            driver.get(ALLKEY_URL)
            time.sleep(2)
            dismiss_continue(driver)

            log.info("[ADD-JWT] Injecting JWT...")
            ok = driver.execute_script(INJECT_JWT_JS, jwt)
            if not ok:
                self.root.after(0, lambda: self._set_status("JWT rỗng hoặc không hợp lệ.", self.RED))
                return

            driver.refresh()
            time.sleep(3)
            dismiss_continue(driver)

            # Xác thực
            stored = run_js(driver, "return localStorage.getItem('session_token');")
            if not stored or len(stored) < 20:
                self.root.after(0, lambda: self._set_status(
                    "JWT không được site chấp nhận.", self.RED))
                return

            self.root.after(0, lambda: self._set_status(
                "JWT OK – đang lấy email...", self.YELLOW))

            # ── Lấy email: callback API ───────────────────────────────────
            email = None
            try:
                driver.set_script_timeout(12)
                result = driver.execute_async_script(GET_EMAIL_API_JS)
                if result and "@" in str(result):
                    email = str(result).strip()
                    log.info(f"[ADD-JWT] Email từ API: {email}")
            except Exception as e:
                log.warning(f"[ADD-JWT] API email error: {e}")

            # ── Fallback: scan localStorage + DOM ────────────────────────
            if not email:
                try:
                    result = run_js(driver, GET_EMAIL_JS)
                    if result and "@" in str(result):
                        email = str(result).strip()
                        log.info(f"[ADD-JWT] Email từ DOM: {email}")
                except Exception as e:
                    log.warning(f"[ADD-JWT] DOM email error: {e}")

            if not email or "@" not in str(email):
                log.error("[ADD-JWT] Không lấy được email")
                self.root.after(0, lambda: self._set_status(
                    "Không lấy được email từ site. JWT có thể hết hạn.", self.RED))
                return

            self.root.after(0, lambda e=email: self._set_status(
                f"Email: {e} – đang lấy credit...", self.YELLOW))

            # Lấy credit
            credit = get_credit(driver)
            log.info(f"[ADD-JWT] Credit: {credit}")

            # Lưu / cập nhật accounts.json
            accounts = load_accounts()
            existing = next((a for a in accounts if a.get("email") == email), None)
            now_str  = time.strftime("%Y-%m-%d %H:%M:%S")
            if existing:
                existing["jwt"]         = jwt
                existing["last_credit"] = credit
                log.info(f"[ADD-JWT] Cập nhật JWT cho: {email}")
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
            log.info(f"[ADD-JWT] Đã lưu accounts.json")

            # Checkin ngay
            self.root.after(0, lambda e=email: self._set_status(
                f"Đang check-in cho {e}...", self.YELLOW))
            _do_checkin_on_driver(driver, jwt, email)

            # Sync Stacloud (push JWT + full account)
            push_jwt_to_stacloud(email, jwt)          # sync, chờ xong
            _push_updated_account(email)               # sync, chờ xong
            threading.Thread(target=auto_sync_accounts, daemon=True).start()

            self.root.after(0, lambda e=email: self._set_status(
                f"Hoàn tất: {e} đã lưu + check-in", self.GREEN))
            self.root.after(500, self._reload)

        except Exception as e:
            err = str(e)
            log.error(f"[ADD-JWT] Lỗi: {err}")
            self.root.after(0, lambda: self._set_status(f"Lỗi: {err}", self.RED))
        finally:
            try:
                driver.quit()
            except Exception:
                pass

    def _set_status(self, msg: str, color: str = None):
        self.lbl_status.config(text=f"  {msg}", fg=color or self.FG_DIM)

    # ── Clock ─────────────────────────────────

    def _tick_clock(self):
        """Update USA (ET) clock in header every second."""
        try:
            now_et = datetime.now(self._USA_TZ)
            self.lbl_clock.config(
                text=f"USA (ET)  {now_et.strftime('%Y-%m-%d  %H:%M:%S')}"
            )
        except Exception:
            pass
        if self.root.winfo_exists():
            self.root.after(1000, self._tick_clock)

    # ── Auto mode ─────────────────────────────

    def _btn_toggle_auto(self):
        """Toggle AUTO mode on/off."""
        if self._auto_on:
            self._auto_on = False
            self.btn_auto.config(text="AUTO: OFF", bg="#2d1f00", fg=self.YELLOW)
            self.lbl_auto_info.config(text="")
            self._set_status("Auto mode stopped.", self.FG_DIM)
            log.info("[AUTO] Stopped.")
        else:
            self._auto_on = True
            self.btn_auto.config(text="AUTO: ON", bg="#1a3a1a", fg=self.GREEN)
            self._set_status("Auto mode started - will check-in all accounts daily (US/ET midnight).", self.GREEN)
            log.info("[AUTO] Started.")
            # Start background loop if not running
            if self._auto_thread is None or not self._auto_thread.is_alive():
                self._auto_thread = threading.Thread(
                    target=self._auto_loop, daemon=True
                )
                self._auto_thread.start()

    def _auto_loop(self):
        """
        Background loop:
        - Checks current US/Eastern date every 60s.
        - When the date changes (new day in ET), runs check-in for ALL accounts.
        - After each check-in, syncs updated data to Abyss server.
        - Runs until AUTO is turned off.
        """
        log.info("[AUTO] Background loop started.")

        while self._auto_on:
            try:
                now_et    = datetime.now(self._USA_TZ)
                today_str = now_et.strftime("%Y-%m-%d")

                if self._auto_last_day != today_str:
                    log.info(f"[AUTO] New US/ET day detected: {today_str} - running check-in for all accounts...")

                    self.root.after(0, lambda d=today_str: self.lbl_auto_info.config(
                        text=f"  Auto running: {d} (ET)  |  checking in all accounts...",
                        fg=self.YELLOW
                    ))

                    local = load_accounts()
                    valid = [a for a in local if a.get("jwt") and len(a.get("jwt", "")) > 20]

                    for acc in valid:
                        if not self._auto_on:
                            break
                        email = acc.get("email", "")
                        log.info(f"[AUTO] Check-in: {email}")
                        self.root.after(0, lambda e=email: self._set_status(
                            f"Auto check-in: {e}...", self.YELLOW
                        ))
                        try:
                            # Run login + checkin
                            daily_checkin_loop(
                                jwt=acc["jwt"],
                                email=email,
                                interval=30,
                            )
                        except Exception as e:
                            log.error(f"[AUTO] Check-in failed for {email}: {e}")

                        # Sync to Abyss after each account
                        try:
                            _push_updated_account(email)
                        except Exception as e:
                            log.warning(f"[AUTO] Sync failed for {email}: {e}")

                    self._auto_last_day = today_str

                    self.root.after(0, lambda d=today_str: self.lbl_auto_info.config(
                        text=f"  Auto complete: {d} (ET)  |  next run tomorrow midnight ET",
                        fg=self.GREEN
                    ))
                    self.root.after(0, self._reload)
                    log.info("[AUTO] All accounts processed.")

            except Exception as e:
                log.error(f"[AUTO] Loop error: {e}")

            # Sleep 60s between checks
            for _ in range(60):
                if not self._auto_on:
                    break
                time.sleep(1)

        log.info("[AUTO] Background loop exited.")

    def _set_status(self, msg: str, color: str = None):
        self.lbl_status.config(text=f"  {msg}", fg=color or self.FG_DIM)

    def run(self):
        self.root.mainloop()


def show_panel():
    """Open GUI panel. Auto-start check-in for default account if set."""
    cfg  = _load_config()
    defl = cfg.get("default_email")
    if defl:
        local = load_accounts()
        acc   = next((a for a in local if a.get("email") == defl), None)
        if acc:
            log.info(f"[AUTO] Starting default account: {defl}")
            threading.Thread(
                target=daily_checkin_loop,
                kwargs={"jwt": acc["jwt"], "email": acc["email"], "interval": 30},
                daemon=True,
            ).start()
    AbyssPanel().run()


# ══════════════════════════════════════════════
# Menu
# ══════════════════════════════════════════════

BANNER = """
+----------------------------------------------+
|       AllKey.ai Bot  -  Python 3.12          |
+----------------------------------------------+
|  1. Create Account                           |
|  2. Daily Check-in  (Claim Credit +2)        |
|  0. Panel  (Abyss Dashboard)                 |
+----------------------------------------------+
"""


def main() -> None:
    print(BANNER)
    # Auto-sync accounts to Abyss on every startup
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
            log.error("[ERROR] No accounts found. Run feature 1 first.")
            sys.exit(1)

        print(f"\nAccounts ({len(accounts)} total):")
        for i, acc in enumerate(accounts, 1):
            print(f"  [{i}] {acc['email']}  |  Credit: {acc.get('last_credit','?')}  |  Check-in: {acc.get('last_checkin','never')}")

        sel      = input("\nSelect (number / 'all'): ").strip().lower()
        interval = int(input("Retry interval in seconds [30]: ").strip() or "30")

        if sel == "all":
            run_checkin_all(interval=interval)
        else:
            try:
                acc = accounts[int(sel) - 1]
                daily_checkin_loop(jwt=acc["jwt"], email=acc["email"], interval=interval)
            except (ValueError, IndexError):
                log.error("[ERROR] Invalid selection")

    elif choice == "0":
        show_panel()

    else:
        log.error("[ERROR] Invalid choice")
        main()


if __name__ == "__main__":
    main()
