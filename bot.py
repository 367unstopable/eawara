"""
AllKey.ai Bot - Python 3.12
Chức năng:
  1. Create Account  - tạo mail tạm (mail.tm) → đăng ký allkey.ai → lưu JWT
  2. Daily Check-in  - load JWT → nhận credit +2 mỗi ngày (retry 30s nếu lỗi)

Dùng Selenium thuần (không cần undetected-chromedriver).
Chrome chạy với prefs tắt ảnh, video, font để giảm CPU/RAM.
"""

import sys
import json
import time
import random
import re
import string
import logging
import threading
import requests

from pathlib import Path
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, WebDriverException

# ──────────────────────────────────────────────
# Cấu hình
# ──────────────────────────────────────────────
ACCOUNTS_FILE = Path("accounts.json")
ALLKEY_URL    = "https://allkey.ai"
MAILTM_API    = "https://api.mail.tm"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("AllKeyBot")


# ══════════════════════════════════════════════
# Khởi tạo Chrome – tắt ảnh/video/font
# ══════════════════════════════════════════════

def make_driver(headless: bool = False) -> webdriver.Chrome:
    opts = Options()

    # ── Tắt ảnh, video, font, plugin ──────────────────────────────────
    # images=2 : block; javascript=1 : allow; cookies=1 : allow
    prefs = {
        "profile.default_content_setting_values": {
            "images":           2,   # tắt ảnh
            "plugins":          2,   # tắt plugin (flash…)
            "popups":           2,
            "geolocation":      2,
            "notifications":    2,
            "media_stream":     2,
        },
        # Tắt autoplay video/audio
        "profile.managed_default_content_settings.media_stream": 2,
        "profile.content_settings.exceptions.automatic_downloads.*.setting": 2,
    }
    opts.add_experimental_option("prefs", prefs)

    # ── Giảm tải hệ thống ─────────────────────────────────────────────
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
    opts.add_argument("--blink-settings=imagesEnabled=false")   # double-block ảnh
    opts.add_argument("--disable-web-security")
    opts.add_argument("--window-size=1280,900")
    opts.add_argument("--mute-audio")                           # tắt âm thanh

    if headless:
        opts.add_argument("--headless=new")

    # ── Ẩn dấu hiệu automation cơ bản ────────────────────────────────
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
# Tiện ích
# ══════════════════════════════════════════════

def load_accounts() -> list:
    if ACCOUNTS_FILE.exists():
        with open(ACCOUNTS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


def save_accounts(accounts: list) -> None:
    with open(ACCOUNTS_FILE, "w", encoding="utf-8") as f:
        json.dump(accounts, f, indent=2, ensure_ascii=False)
    log.info(f"💾 Đã lưu {len(accounts)} tài khoản → {ACCOUNTS_FILE}")


def click_js(driver, el) -> None:
    driver.execute_script("arguments[0].click();", el)


def run_js(driver, script: str):
    return driver.execute_script(script)


def dismiss_continue(driver, wait: int = 5) -> None:
    """Click nút Continue nếu xuất hiện khi load trang."""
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
        log.info("▶️  Đã click Continue")
        time.sleep(1)
    except TimeoutException:
        pass  # Không có nút Continue – bình thường


# ══════════════════════════════════════════════
# Mail.tm – tạo hộp thư tạm
# ══════════════════════════════════════════════

class MailTM:
    # Các domain dự phòng nếu mail.tm bị rate-limit
    FALLBACK_DOMAINS = ["mailnull.com", "yopmail.com"]

    def __init__(self):
        self.session = requests.Session()
        self.session.headers["Content-Type"] = "application/json"
        # User-agent bình thường để tránh bị block ngay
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
        """Gọi API với retry tự động khi gặp 429 (exponential backoff)."""
        max_retries = 6
        wait = 10  # giây bắt đầu
        for attempt in range(1, max_retries + 1):
            try:
                r = self.session.request(method, url, timeout=20, **kwargs)
                if r.status_code == 429:
                    retry_after = int(r.headers.get("Retry-After", wait))
                    actual_wait = max(retry_after, wait)
                    log.warning(f"⏱️  Rate limit 429 – chờ {actual_wait}s (lần {attempt}/{max_retries})…")
                    time.sleep(actual_wait)
                    wait = min(wait * 2, 120)  # tối đa 2 phút
                    continue
                r.raise_for_status()
                return r
            except requests.exceptions.ConnectionError as e:
                if attempt == max_retries:
                    raise
                log.warning(f"🔌 Lỗi kết nối – thử lại sau {wait}s…")
                time.sleep(wait)
                wait = min(wait * 2, 120)
        raise RuntimeError(f"Vẫn bị rate limit sau {max_retries} lần thử: {url}")

    def get_domain(self) -> str:
        r = self._request("GET", f"{MAILTM_API}/domains")
        members = r.json().get("hydra:member", [])
        if not members:
            raise RuntimeError("Không lấy được domain từ mail.tm")
        # Lọc domain đang active
        active = [d["domain"] for d in members if d.get("isActive", True)]
        return active[0] if active else members[0]["domain"]

    def create_account(self) -> dict:
        domain = self.get_domain()
        # Thêm random số vào username để tránh trùng
        user = "".join(random.choices(string.ascii_lowercase, k=8)) + str(random.randint(100, 999))
        self.address  = f"{user}@{domain}"
        self.password = self._rand_pass()

        log.info(f"📧 Tạo mail tạm: {self.address}")
        r = self._request(
            "POST", f"{MAILTM_API}/accounts",
            json={"address": self.address, "password": self.password},
        )
        log.info(f"✅ Tạo tài khoản mail thành công")
        # Chờ nhẹ trước khi auth để tránh 429 tiếp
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
        log.info("🔑 Auth mail.tm thành công")

    def wait_for_otp(self, timeout: int = 180) -> str:
        """Poll hộp thư, trả về OTP 6 số. Poll mỗi 10s để tránh 429."""
        log.info("⏳ Đang chờ OTP từ mail.tm (poll mỗi 10s)…")
        deadline = time.time() + timeout
        seen: set = set()
        poll_interval = 10  # giây – đủ chậm để không bị 429

        while time.time() < deadline:
            try:
                r = self._request("GET", f"{MAILTM_API}/messages")
                for msg in r.json().get("hydra:member", []):
                    mid = msg["id"]
                    if mid in seen:
                        continue
                    seen.add(mid)
                    detail = self._request("GET", f"{MAILTM_API}/messages/{mid}").json()
                    body = detail.get("text", "") or detail.get("html", "") or ""
                    hits = re.findall(r"\b(\d{6})\b", body)
                    if hits:
                        log.info(f"✅ OTP: {hits[0]}")
                        return hits[0]
            except Exception as e:
                log.warning(f"⚠️  Lỗi khi poll mail: {e} – thử lại sau {poll_interval}s")

            remaining = deadline - time.time()
            log.info(f"   Chưa có OTP – còn {int(remaining)}s…")
            time.sleep(poll_interval)

        raise TimeoutError("Hết thời gian chờ OTP")


# ══════════════════════════════════════════════
# Chức năng 1 – Tạo tài khoản
# ══════════════════════════════════════════════

def create_account() -> None:
    log.info("═" * 50)
    log.info("🆕  TẠO TÀI KHOẢN ALLKEY.AI")
    log.info("═" * 50)

    mailtm    = MailTM()
    mail_info = mailtm.create_account()
    email     = mail_info["address"]

    driver = make_driver(headless=False)
    jwt_token = None

    try:
        # Mở trang
        log.info(f"🌐 Mở {ALLKEY_URL}")
        driver.get(ALLKEY_URL)
        time.sleep(2)
        dismiss_continue(driver)

        # Click Sign In
        log.info("🔐 Click Sign In…")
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

        # Nhập email
        log.info(f"📝 Nhập email: {email}")
        email_input = WebDriverWait(driver, 15).until(
            EC.visibility_of_element_located((By.CSS_SELECTOR, "input[type='email']"))
        )
        email_input.clear()
        email_input.send_keys(email)
        time.sleep(0.5)

        # Click Send Code
        log.info("📨 Click Send Code…")
        send_btn = WebDriverWait(driver, 10).until(
            EC.element_to_be_clickable((
                By.XPATH,
                "//button[contains(.,'Send Code')]"
            ))
        )
        click_js(driver, send_btn)
        time.sleep(2)

        # Lấy OTP song song (không block trình duyệt)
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
            raise RuntimeError(f"Không lấy được OTP: {otp_result['error']}")

        otp = otp_result["value"]

        # Nhập OTP
        log.info(f"🔢 Nhập OTP: {otp}")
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

        # Submit nếu có nút
        try:
            verify_btn = WebDriverWait(driver, 8).until(
                EC.element_to_be_clickable((
                    By.XPATH,
                    "//button[contains(.,'Verify') or contains(.,'Sign In') or contains(.,'Continue')]"
                ))
            )
            click_js(driver, verify_btn)
            log.info("✅ Submit OTP")
        except TimeoutException:
            log.info("ℹ️  Tự submit (site tự detect OTP đủ 6 ký tự)")

        time.sleep(3)

        # Lấy JWT
        log.info("🔑 Lấy JWT token…")
        for _ in range(12):
            jwt_token = run_js(driver, "return localStorage.getItem('session_token');")
            if jwt_token:
                break
            time.sleep(2)

        if not jwt_token:
            raise RuntimeError("Không lấy được session_token từ localStorage")

        log.info(f"✅ JWT: {jwt_token[:50]}…")

        # Lưu
        accounts = load_accounts()
        accounts.append({
            "email":   email,
            "password": mail_info["password"],
            "jwt":     jwt_token,
            "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        })
        save_accounts(accounts)

    finally:
        driver.quit()
        log.info("🏁 Xong tạo tài khoản\n")


# ══════════════════════════════════════════════
# Chức năng 2 – Daily Check-in (retry 30s)
# ══════════════════════════════════════════════

CHECKIN_JS = """
return (async () => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));

    const creditBtn = [...document.querySelectorAll("button")]
        .find(b => b.querySelector('svg path[d^="M13 2L3 14"]'));
    if (!creditBtn) return { ok: false, msg: "Không tìm thấy nút Credit" };
    creditBtn.click();
    await sleep(600);

    const dailyBtn = [...document.querySelectorAll("button")]
        .find(b => b.innerText.trim() === "Daily Check-in");
    if (!dailyBtn) return { ok: false, msg: "Không tìm thấy Daily Check-in" };
    dailyBtn.click();
    await sleep(1000);

    const h2 = [...document.querySelectorAll("h2")]
        .find(el => el.textContent.trim() === "Daily Check-in");
    if (!h2) return { ok: false, msg: "Cửa sổ Daily Check-in chưa mở" };

    const modal = h2.closest("div.relative.w-full.max-w-sm") || h2.parentElement.parentElement;

    const claimBtn = [...modal.querySelectorAll("button")]
        .find(b => /Check in\\s*\\+\\s*2/i.test(b.innerText));

    if (!claimBtn)
        return { ok: false, msg: "Không có nút nhận thưởng hoặc đã Check-in hôm nay" };
    if (claimBtn.disabled)
        return { ok: false, msg: "Đã Check-in hoặc nút đang bị khóa" };

    claimBtn.click();
    await sleep(1500);
    return { ok: true, msg: "Check-in +2 OK | " + claimBtn.innerText.trim() };
})();
"""

GET_CREDIT_JS = """
// Tìm nút credit bằng attribute/text thay vì class có dấu chấm gây lỗi selector
const allBtns = [...document.querySelectorAll("button")];
const btn = allBtns.find(b => {
    const sp = b.querySelector('span.text-xs');
    return sp && /^\\d+(\\.\\d+)?$/.test(sp.textContent.trim());
});
const txt = btn ? btn.querySelector('span.text-xs').textContent.trim() : null;
const n   = txt ? Number(txt) : null;
return (n !== null && Number.isFinite(n)) ? n : null;
"""

INJECT_JWT_JS = """
const t = arguments[0];
if (t && t.trim()) { localStorage.setItem('session_token', t.trim()); return true; }
return false;
"""


def daily_checkin_loop(jwt: str, email: str, interval: int = 30) -> None:
    log.info(f"🔄 Daily Check-in: {email}")
    driver = make_driver(headless=False)

    try:
        driver.get(ALLKEY_URL)
        time.sleep(2)
        dismiss_continue(driver)

        log.info("💉 Inject JWT…")
        if not driver.execute_script(INJECT_JWT_JS, jwt):
            raise ValueError("JWT rỗng hoặc không hợp lệ")
        driver.refresh()
        time.sleep(3)
        dismiss_continue(driver)

        credit_before = run_js(driver, GET_CREDIT_JS)
        log.info(f"⚡ Credit hiện tại: {credit_before}")

        attempt = 0
        while True:
            attempt += 1
            log.info(f"🎯 Lần #{attempt}…")
            try:
                result = run_js(driver, CHECKIN_JS)
                log.info(f"   JS: {result}")

                if result and result.get("ok"):
                    time.sleep(2)
                    credit_after = run_js(driver, GET_CREDIT_JS)
                    log.info(f"✅ Thành công! Credit: {credit_before} → {credit_after}")
                    _update_credit(email, credit_after)
                    break

                msg = (result or {}).get("msg", "Lỗi không xác định")
                if any(k in msg for k in ["đã Check-in", "hôm nay", "bị khóa"]):
                    log.info(f"ℹ️  {msg} – dừng retry")
                    break

                log.warning(f"⚠️  {msg} – thử lại sau {interval}s…")

            except WebDriverException as e:
                log.error(f"❌ WebDriver: {e} – thử lại sau {interval}s…")

            time.sleep(interval)
            try:
                driver.refresh()
                time.sleep(2)
                dismiss_continue(driver)
            except Exception:
                pass

    finally:
        driver.quit()
        log.info(f"🏁 Xong Check-in: {email}\n")


def _update_credit(email: str, credit) -> None:
    accounts = load_accounts()
    for acc in accounts:
        if acc.get("email") == email:
            acc["last_credit"]  = credit
            acc["last_checkin"] = time.strftime("%Y-%m-%d %H:%M:%S")
    save_accounts(accounts)


def run_checkin_all(interval: int = 30) -> None:
    accounts = load_accounts()
    if not accounts:
        log.error("❌ Chưa có tài khoản. Chạy chức năng 1 trước.")
        return
    log.info(f"📋 {len(accounts)} tài khoản")
    for acc in accounts:
        jwt   = acc.get("jwt")
        email = acc.get("email", "?")
        if not jwt:
            log.warning(f"⏭️  Bỏ qua {email} – thiếu JWT")
            continue
        daily_checkin_loop(jwt=jwt, email=email, interval=interval)


# ══════════════════════════════════════════════
# Chức năng 3 – Upload accounts lên Abyss API
# ══════════════════════════════════════════════

ABYSS_BASE    = "http://ofjp1.stacloudnodes.eu.cc:36666"
ABYSS_API_KEY = "abyss"


def upload_accounts() -> None:
    accounts = load_accounts()
    if not accounts:
        log.error("❌ Chưa có tài khoản trong accounts.json")
        return

    # Chuẩn hoá payload – đảm bảo đủ field, thêm id tự tăng nếu chưa có
    payload_list = []
    for i, acc in enumerate(accounts, 1):
        payload_list.append({
            "id":           acc.get("id", i),
            "email":        acc.get("email", ""),
            "password":     acc.get("password", ""),
            "jwt":          acc.get("jwt", ""),
            "created":      acc.get("created", ""),
            "last_credit":  acc.get("last_credit", None),
            "last_checkin": acc.get("last_checkin", None),
        })

    # Gán lại id vào file nếu chưa có
    changed = False
    for i, acc in enumerate(accounts, 1):
        if "id" not in acc:
            acc["id"] = i
            changed = True
    if changed:
        save_accounts(accounts)

    log.info(f"📤 Uploading {len(payload_list)} tài khoản lên Abyss API…")
    log.info(f"   URL: {ABYSS_BASE}/api/accounts")

    try:
        r = requests.post(
            f"{ABYSS_BASE}/api/accounts",
            headers={
                "X-API-Key":    ABYSS_API_KEY,
                "Content-Type": "application/json",
            },
            json={"accounts": payload_list},
            timeout=20,
        )
        if r.status_code in (200, 201):
            log.info(f"✅ Upload thành công! Status: {r.status_code}")
            try:
                log.info(f"   Response: {r.json()}")
            except Exception:
                log.info(f"   Response: {r.text[:200]}")
        else:
            log.error(f"❌ Server trả về {r.status_code}: {r.text[:300]}")
    except requests.exceptions.ConnectionError:
        log.error(f"❌ Không kết nối được tới {ABYSS_BASE} – kiểm tra mạng/server")
    except requests.exceptions.Timeout:
        log.error("❌ Request timeout sau 20s")
    except Exception as e:
        log.error(f"❌ Lỗi không xác định: {e}")


# ══════════════════════════════════════════════
# Menu
# ══════════════════════════════════════════════

BANNER = """
╔══════════════════════════════════════════════╗
║          AllKey.ai Bot  –  Python 3.12       ║
╠══════════════════════════════════════════════╣
║  1. Tạo tài khoản mới  (Create Account)      ║
║  2. Daily Check-in     (Nhận Credit +2)      ║
║  3. Upload lên Abyss API Server              ║
║  0. Thoát                                    ║
╚══════════════════════════════════════════════╝
"""


def main() -> None:
    print(BANNER)
    choice = input("Chọn chức năng (0/1/2/3): ").strip()

    if choice == "1":
        n = int(input("Tạo bao nhiêu tài khoản? [1]: ").strip() or "1")
        for i in range(n):
            log.info(f"--- Tài khoản {i+1}/{n} ---")
            try:
                create_account()
            except Exception as e:
                log.error(f"❌ Lỗi #{i+1}: {e}")
                if input("Thử lại? (y/n): ").strip().lower() == "y":
                    try:
                        create_account()
                    except Exception as e2:
                        log.error(f"❌ Thất bại lần 2: {e2}")

    elif choice == "2":
        accounts = load_accounts()
        if not accounts:
            log.error("❌ Chưa có tài khoản. Chạy chức năng 1 trước.")
            sys.exit(1)

        print(f"\nDanh sách tài khoản ({len(accounts)}):")
        for i, acc in enumerate(accounts, 1):
            print(f"  [{i}] {acc['email']}  |  Credit: {acc.get('last_credit','?')}  |  Check-in: {acc.get('last_checkin','chưa có')}")

        sel      = input("\nChọn (số thứ tự / 'all'): ").strip().lower()
        interval = int(input("Retry interval giây [30]: ").strip() or "30")

        if sel == "all":
            run_checkin_all(interval=interval)
        else:
            try:
                acc = accounts[int(sel) - 1]
                daily_checkin_loop(jwt=acc["jwt"], email=acc["email"], interval=interval)
            except (ValueError, IndexError):
                log.error("❌ Lựa chọn không hợp lệ")

    elif choice == "3":
        upload_accounts()

    elif choice == "0":
        print("👋 Thoát.")

    else:
        log.error("❌ Không hợp lệ")
        main()


if __name__ == "__main__":
    main()
