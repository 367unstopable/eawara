"""
Abyss Server - Stacloud
FastAPI server with:
  - Encrypted account storage
  - Dashboard UI
  - Auto check-in worker: runs at fixed times (00:00 / 06:00 / 12:00 / 18:00), calls Allkey API for each account
"""

import os
import re
import json
import hmac
import html as html_mod
import logging
import random
import string
import asyncio
import threading
import time
import urllib.request
import urllib.error
import urllib.parse
import base64
import uuid as _uuid_mod
import queue as _queue_mod
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from datetime import datetime, timedelta, timezone
from contextlib import asynccontextmanager
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from cryptography.fernet import Fernet, InvalidToken
from pydantic import BaseModel, Field

# =====================================================
# LOGGING
# =====================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("Abyss")

# =====================================================
# CONFIG
# =====================================================

APP_NAME      = "ABYSS"
API_SECRET    = os.getenv("ABYSS_API_KEY", "abyss")
BASE_DIR      = Path(__file__).resolve().parent
DATA_DIR      = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)
KEY_FILE      = DATA_DIR / "abyss.key"
STORAGE       = DATA_DIR / "accounts.enc"

ALLKEY_API    = "https://api.allkey.ai"

# Lịch check-in cố định theo giờ địa phương (mặc định UTC+7: 0h, 6h, 12h, 18h)
CHECKIN_TZ_OFFSET_H  = float(os.getenv("CHECKIN_TZ_OFFSET_H", "7"))
CHECKIN_TZ           = timezone(timedelta(hours=CHECKIN_TZ_OFFSET_H))


def _parse_hours(raw: str) -> list[int]:
    hours = sorted({int(h) for h in raw.split(",") if h.strip().isdigit() and 0 <= int(h) <= 23})
    return hours or [0, 6, 12, 18]


CHECKIN_HOURS        = _parse_hours(os.getenv("CHECKIN_HOURS", "0,6,12,18"))
CHECKIN_RUN_ON_START = os.getenv("CHECKIN_RUN_ON_START", "0") == "1"   # 1 = chạy bù 1 lần khi server khởi động
CHECKIN_SCHEDULE     = (
    ", ".join(f"{h:02d}:00" for h in CHECKIN_HOURS) + f" (UTC{CHECKIN_TZ_OFFSET_H:+g})"
)

ALLKEY_HEADERS_BASE = {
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

# =====================================================
# ENCRYPTION KEY
# =====================================================

def load_encryption_key() -> str:
    if KEY_FILE.exists():
        key = KEY_FILE.read_text().strip()
        try:
            Fernet(key.encode())
        except Exception:
            raise RuntimeError("Invalid encryption key in abyss.key")
        return key
    key = Fernet.generate_key().decode()
    KEY_FILE.write_text(key)
    try:
        KEY_FILE.chmod(0o600)
    except OSError:
        pass
    return key

ENCRYPTION_KEY = load_encryption_key()
cipher         = Fernet(ENCRYPTION_KEY.encode())

# =====================================================
# DATA MODELS
# =====================================================

class Account(BaseModel):
    email:        str
    password:     str = ""
    jwt:          str
    created:      str | None = None
    last_credit:  int | None = None
    last_checkin: str | None = None
    checkin_ok:   bool | None = None

class AccountBatch(BaseModel):
    accounts: list[Account] = Field(min_length=1)

class JWTUpdate(BaseModel):
    jwt: str = Field(min_length=21)

class JWTAdd(BaseModel):
    jwt:   str = Field(min_length=21)
    email: str | None = None      # bỏ trống → tự đọc từ JWT

# =====================================================
# AUTH
# =====================================================

def verify_api_key(api_key: str) -> None:
    if not hmac.compare_digest(api_key, API_SECRET):
        raise HTTPException(status_code=401, detail="Invalid API Key")

# =====================================================
# ENCRYPTED STORAGE
# =====================================================

def save_encrypted(data: dict) -> None:
    payload   = json.dumps(data, ensure_ascii=False).encode("utf-8")
    encrypted = cipher.encrypt(payload)
    with STORAGE.open("ab") as f:
        f.write(encrypted + b"\n")


def read_records() -> list:
    if not STORAGE.exists():
        return []
    records = []
    with STORAGE.open("rb") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                decrypted = cipher.decrypt(line)
                record    = json.loads(decrypted.decode("utf-8"))
                records.append(record)
            except (InvalidToken, ValueError, UnicodeDecodeError):
                continue
    return records


def get_all_accounts() -> list:
    """
    Flatten, deduplicate by email (keep latest), filter valid JWT.
    """
    raw = []
    for record in read_records():
        for account in record.get("accounts", []):
            raw.append(account)

    valid = [a for a in raw if a.get("jwt") and len(str(a.get("jwt", ""))) > 20]

    seen: dict = {}
    for a in valid:
        email = str(a.get("email", "")).strip().lower()
        if email:
            seen[email] = a
    return list(seen.values())


def _find_account_by_email(email: str) -> dict | None:
    target = email.strip().lower()
    for acc in get_all_accounts():
        if str(acc.get("email", "")).strip().lower() == target:
            return acc
    return None


def save_updated_account(updated: dict) -> bool:
    try:
        save_encrypted({
            "received_at": datetime.now(timezone.utc).isoformat(),
            "accounts":    [updated],
        })
        return True
    except Exception:
        return False


def safe_account(account: dict, include_jwt_preview: bool = True) -> dict:
    data = {
        "email":        account.get("email", ""),
        "created":      account.get("created"),
        "last_credit":  account.get("last_credit"),
        "last_checkin": account.get("last_checkin"),
    }
    if include_jwt_preview:
        jwt = str(account.get("jwt", "") or "")
        data["jwt_preview"] = (
            (jwt[:18] + "..." + jwt[-8:]) if len(jwt) > 30 else (jwt or None)
        )
    return data


def _checked_today(account: dict) -> bool:
    """True nếu lần check-in gần nhất thành công và nằm trong ngày hôm nay (theo CHECKIN_TZ)."""
    if not account.get("checkin_ok"):
        return False
    try:
        dt = datetime.strptime(str(account.get("last_checkin", ""))[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return False
    dt = dt.replace(tzinfo=timezone.utc).astimezone(CHECKIN_TZ)
    return dt.date() == datetime.now(CHECKIN_TZ).date()


def dashboard_account(idx: int, account: dict) -> dict:
    """Dữ liệu gửi cho dashboard. idx chỉ là số thứ tự hiển thị, không lưu vào json. Không gửi JWT."""
    return {
        "id":          idx,
        "email":       account.get("email", ""),
        "last_credit": account.get("last_credit"),
        "checked":     _checked_today(account),
    }


def _clean_jwt(raw: str) -> str:
    jwt = raw.strip().strip("\"'")
    if jwt.lower().startswith("bearer "):
        jwt = jwt[7:].strip()
    return jwt


def total_credit(accounts: list) -> int:
    return sum(
        a.get("last_credit", 0)
        if isinstance(a.get("last_credit"), (int, float)) else 0
        for a in accounts
    )

# =====================================================
# ALLKEY API HELPERS (async)
# =====================================================

def _allkey_headers(jwt: str) -> dict:
    return {**ALLKEY_HEADERS_BASE, "Authorization": f"Bearer {jwt}"}


def _decode_email_from_jwt(jwt: str) -> str | None:
    try:
        payload = jwt.split(".")[1]
        payload += "=" * (4 - len(payload) % 4)
        data  = json.loads(base64.urlsafe_b64decode(payload))
        email = data.get("email") or data.get("user_email")
        if not email:
            sub = data.get("sub", "")
            email = sub if "@" in str(sub) else None
        return email
    except Exception:
        return None


async def allkey_get_credits(jwt: str) -> int | None:
    try:
        def _fetch():
            req = urllib.request.Request(
                f"{ALLKEY_API}/api/user/credits",
                headers=_allkey_headers(jwt),
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read().decode())
        d = await asyncio.to_thread(_fetch)
        if d.get("code") == 200:
            return int(d["data"]["credits"])
    except Exception as e:
        log.warning(f"[ALLKEY] get_credits error: {e}")
    return None


async def allkey_checkin_status(jwt: str) -> dict | None:
    try:
        def _fetch():
            req = urllib.request.Request(
                f"{ALLKEY_API}/api/user/check-in",
                headers=_allkey_headers(jwt),
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read().decode())
        d = await asyncio.to_thread(_fetch)
        if d.get("code") == 200:
            return d["data"]
    except Exception as e:
        log.warning(f"[ALLKEY] checkin_status error: {e}")
    return None


async def allkey_do_checkin(jwt: str) -> dict | None:
    try:
        def _fetch():
            body = json.dumps({}).encode()
            req  = urllib.request.Request(
                f"{ALLKEY_API}/api/user/check-in",
                data=body,
                headers=_allkey_headers(jwt),
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return json.loads(resp.read().decode())
            except urllib.error.HTTPError as e:
                return json.loads(e.read().decode())
        return await asyncio.to_thread(_fetch)
    except Exception as e:
        log.warning(f"[ALLKEY] do_checkin error: {e}")
    return None

# =====================================================
# AUTO CHECK-IN WORKER
# =====================================================

# Trạng thái worker — đọc từ dashboard
_worker_state: dict = {
    "running":       False,
    "last_run":      None,   # ISO string
    "next_run":      None,   # ISO string
    "last_summary":  {},     # email -> {"credit": int, "checked_in": bool, "status": str}
    "total_runs":    0,
    "schedule":      CHECKIN_SCHEDULE,
}

# Giữ tham chiếu tới các task chạy ngầm để không bị GC giữa chừng
_bg_tasks: set = set()


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


async def _checkin_one(acc: dict) -> dict:
    """
    Check-in một account. Trả về dict kết quả để log.
    """
    email = acc.get("email", "?")
    jwt   = acc.get("jwt", "")

    result = {
        "email":         email,
        "status":        "unknown",
        "credit_before": None,
        "credit_after":  None,
        "bonus":         None,
        "checked_in":    False,
        "error":         None,
    }

    try:
        # 1. Credit hiện tại
        credit_before = await allkey_get_credits(jwt)
        result["credit_before"] = credit_before

        # 2. Status check-in
        status = await allkey_checkin_status(jwt)
        if status is None:
            result["status"] = "status_error"
            log.warning(f"  [{email}] Không lấy được status")
        else:
            today    = status.get("today", "?")
            checked  = status.get("checkedInToday", False)
            next_rew = status.get("nextReward", "?")

            if checked:
                result["status"]       = "already_checked"
                result["checked_in"]   = True
                result["credit_after"] = credit_before
                log.info(f"  [{email}] Đã checkin hôm nay ({today}) — credit: {credit_before}")
            else:
                log.info(f"  [{email}] Chưa checkin ({today}), nextReward=+{next_rew} — đang POST...")
                resp = await allkey_do_checkin(jwt)

                if resp and resp.get("code") == 200:
                    earned       = (resp.get("data") or {}).get("credits", next_rew)
                    credit_after = await allkey_get_credits(jwt)
                    result["status"]       = "success"
                    result["checked_in"]   = True
                    result["bonus"]        = earned
                    result["credit_after"] = credit_after
                    log.info(f"  [{email}] ✓ Check-in +{earned}  |  {credit_before} → {credit_after}")
                else:
                    msg = (resp or {}).get("message", str(resp))
                    if resp and any(k in str(msg).lower() for k in ["already", "today", "checked"]):
                        result["status"]       = "already_checked"
                        result["checked_in"]   = True
                        result["credit_after"] = credit_before
                        log.info(f"  [{email}] Đã checkin (server): {msg}")
                    else:
                        result["status"]       = "failed"
                        result["error"]        = msg
                        result["credit_after"] = credit_before
                        log.warning(f"  [{email}] ✗ Check-in failed: {msg}")

        # 3. Lưu credit + trạng thái check-in vào storage
        final_credit = result.get("credit_after") or credit_before
        definite     = result["status"] in ("success", "already_checked", "failed")
        if final_credit is not None or definite:
            updated = dict(acc)
            if final_credit is not None:
                updated["last_credit"] = final_credit
            if definite:
                updated["checkin_ok"]   = bool(result["checked_in"])
                updated["last_checkin"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            save_updated_account(updated)

    except Exception as e:
        result["status"] = "exception"
        result["error"]  = str(e)
        log.error(f"  [{email}] Exception: {e}")

    return result


def next_slot(now: datetime) -> datetime:
    """Mốc check-in kế tiếp (lớn hơn now) theo CHECKIN_HOURS, múi giờ CHECKIN_TZ."""
    local    = now.astimezone(CHECKIN_TZ)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    for day in (0, 1):
        for h in CHECKIN_HOURS:
            slot = midnight + timedelta(days=day, hours=h)
            if slot > local:
                return slot
    return midnight + timedelta(days=1, hours=CHECKIN_HOURS[0])


async def _sleep_until(target: datetime) -> None:
    """Ngủ tới target, tỉnh dậy mỗi <=60s để bám sát đồng hồ thật."""
    while True:
        remaining = (target - datetime.now(CHECKIN_TZ)).total_seconds()
        if remaining <= 0:
            return
        await asyncio.sleep(min(remaining, 60))


async def checkin_worker() -> None:
    """
    Background worker: đợi tới các mốc cố định (CHECKIN_HOURS, mặc định 0h/6h/12h/18h)
    rồi check-in cho tất cả accounts.
    """
    global _worker_state

    log.info(f"[WORKER] Khởi động — lịch: {CHECKIN_SCHEDULE}")
    _worker_state["running"] = True
    run_now = CHECKIN_RUN_ON_START

    while True:
        target = next_slot(datetime.now(CHECKIN_TZ))
        _worker_state["next_run"] = target.isoformat()

        if run_now:
            run_now = False
            log.info("[WORKER] Chạy bù khi khởi động (CHECKIN_RUN_ON_START=1)")
            await asyncio.sleep(10)
        else:
            log.info(f"[WORKER] Next run: {target.strftime('%Y-%m-%d %H:%M')} (UTC{CHECKIN_TZ_OFFSET_H:+g})")
            await _sleep_until(target)

        now       = datetime.now(CHECKIN_TZ)
        run_time  = now.strftime("%Y-%m-%d %H:%M:%S") + f" UTC{CHECKIN_TZ_OFFSET_H:+g}"
        accounts  = get_all_accounts()
        valid     = [a for a in accounts if a.get("jwt") and len(a.get("jwt", "")) > 20]

        log.info("=" * 55)
        log.info(f"[WORKER] RUN #{_worker_state['total_runs'] + 1}  —  {run_time}")
        log.info(f"[WORKER] {len(valid)} account(s) to process")
        log.info("=" * 55)

        summary: dict = {}

        for acc in valid:
            res   = await _checkin_one(acc)
            email = res["email"]
            summary[email] = {
                "credit":     res.get("credit_after") or res.get("credit_before"),
                "checked_in": res.get("checked_in", False),
                "status":     res.get("status", "unknown"),
                "bonus":      res.get("bonus"),
                "error":      res.get("error"),
            }
            await asyncio.sleep(1.5)

        # Tổng kết
        success  = sum(1 for v in summary.values() if v["status"] == "success")
        already  = sum(1 for v in summary.values() if v["status"] == "already_checked")
        failed   = sum(1 for v in summary.values() if v["status"] in ("failed", "exception"))
        all_accs = get_all_accounts()
        tc       = total_credit(all_accs)

        log.info("-" * 55)
        log.info(f"[WORKER] DONE — success={success}  already={already}  failed={failed}")
        log.info(f"[WORKER] Total credit across all accounts: {tc}")
        log.info("-" * 55)

        _worker_state["total_runs"]   += 1
        _worker_state["last_run"]      = now.isoformat()
        _worker_state["last_summary"]  = summary

# =====================================================
# ACCOUNT CREATOR  (mail tạm -> OTP -> JWT)
# =====================================================
# Chạy độc lập với check-in worker: cứ mỗi AUTO_CREATE_MINUTES phút tạo 1 account
# mới rồi lưu vào cùng storage với cấu trúc account y như cũ. Tắt/bật + đổi số phút
# ngay trên dashboard, hoặc bấm "Create account" để tạo ngay lập tức.

AUTO_CREATE_ENABLED  = os.getenv("AUTO_CREATE_ENABLED", "1") == "1"
AUTO_CREATE_MINUTES  = max(1.0, float(os.getenv("AUTO_CREATE_MINUTES", "5") or 5))
AUTO_CREATE_MAX      = int(os.getenv("AUTO_CREATE_MAX", "0") or 0)        # 0 = không giới hạn
AUTO_CREATE_SET_PW   = os.getenv("AUTO_CREATE_SET_PASSWORD", "1") == "1"  # đặt mật khẩu để login lại
CREATOR_OTP_TIMEOUT  = int(os.getenv("CREATOR_OTP_TIMEOUT", "180") or 180)
CREATOR_OTP_INTERVAL = int(os.getenv("CREATOR_OTP_INTERVAL", "5") or 5)
CREATOR_MAX_ATTEMPTS = int(os.getenv("CREATOR_MAX_ATTEMPTS", "6") or 6)

BLOCKED_FILE = DATA_DIR / "creator_blocked.json"
_book_lock   = threading.Lock()

TEMPMAIL_PLUS_DOMAINS = [
    d.strip() for d in
    os.getenv("CREATOR_MAIL_DOMAINS", "fexbox.org,fexpost.com").split(",")
    if d.strip()
]
MAILTM_DOMAINS = [
    d.strip() for d in os.getenv("CREATOR_MAILTM_DOMAINS", "").split(",") if d.strip()
]


def _rand_str(n: int, alphabet: str = string.ascii_lowercase + string.digits) -> str:
    return "".join(random.choice(alphabet) for _ in range(n))


def _rand_password() -> str:
    return _rand_str(10, string.ascii_letters) + str(random.randint(1000, 9999)) + "!"


def _hc_request(method: str, url: str, payload=None, headers: dict | None = None,
                jwt: str = "", timeout: int = 25) -> tuple[int, str]:
    """Gọi HTTP không cần thư viện ngoài. Trả (status, body text)."""
    hdrs = {
        "Content-Type": "application/json",
        "Accept":       "application/json",
        "User-Agent":   ALLKEY_HEADERS_BASE["User-Agent"],
    }
    if headers:
        hdrs.update(headers)
    if jwt:
        hdrs["Authorization"] = f"Bearer {jwt}"
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    req  = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def _hc_json(method: str, url: str, payload=None, headers: dict | None = None,
             jwt: str = "", timeout: int = 25, tries: int = 3) -> tuple[int, dict | None, str]:
    """Như _hc_request nhưng có retry cho 429/5xx và parse JSON."""
    wait, status, text, data = 4, 0, "", None
    for i in range(max(1, tries)):
        try:
            status, text = _hc_request(method, url, payload, headers, jwt, timeout)
        except Exception as e:
            if i == tries - 1:
                raise
            time.sleep(wait)
            wait = min(wait * 2, 45)
            continue
        try:
            data = json.loads(text)
        except Exception:
            data = None
        if status == 429 or status >= 500:
            if i < tries - 1:
                time.sleep(wait)
                wait = min(wait * 2, 45)
                continue
        break
    return status, data, text


def _clean_mail_text(raw: str) -> str:
    raw = raw or ""
    raw = re.sub(r"<(script|style|head)[^>]*>.*?</\1>", " ", raw, flags=re.S | re.I)
    raw = re.sub(r"<[^>]+>", " ", raw)
    raw = html_mod.unescape(raw)
    return re.sub(r"\s+", " ", raw).strip()


def _extract_otp(text: str) -> str | None:
    """Ưu tiên số nằm ngay sau chữ code/verification/otp — tránh bắt mã màu trong CSS."""
    plain = _clean_mail_text(text)
    m = re.search(
        r"(?:verification\s*code|your\s*code|code|otp|mã|ma\s*xac\s*nhan)"
        r"[^0-9]{0,25}(\d{4,8})",
        plain, re.I,
    )
    if m:
        return m.group(1)
    m = re.search(r"(?<![\d#\w])(\d{6})(?![\d\w])", plain)
    return m.group(1) if m else None


# ---------- sổ domain bị chặn ----------

def _book_load() -> dict:
    try:
        if BLOCKED_FILE.exists():
            data = json.loads(BLOCKED_FILE.read_text("utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _book_blocked(domain: str) -> bool:
    return _book_load().get(domain, {}).get("state") == "blocked"


def _book_mark(domain: str, state: str, reason: str = "") -> None:
    with _book_lock:
        data = _book_load()
        if data.get(domain, {}).get("state") == "blocked" and state != "blocked":
            return
        data[domain] = {
            "state":  state,
            "reason": (reason or "")[:160],
            "ts":     datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        }
        try:
            BLOCKED_FILE.write_text(
                json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
        except OSError:
            pass


# ---------- hộp thư tạm ----------

def _mail_candidates() -> list[tuple[str, str]]:
    """[(provider, domain)] — domain đã biết là bị chặn thì bỏ qua."""
    cands = [("tempmail.plus", d) for d in TEMPMAIL_PLUS_DOMAINS if not _book_blocked(d)]
    if cands:
        return cands
    domains = list(MAILTM_DOMAINS)
    if not domains:
        try:
            st, data, _ = _hc_json("GET", "https://api.mail.tm/domains", tries=2)
            if st == 200 and isinstance(data, dict):
                for m in (data.get("hydra:member") or [])[:4]:
                    if isinstance(m, dict) and m.get("domain") and m.get("isActive", True):
                        domains.append(m["domain"])
        except Exception as e:
            log.warning(f"[CREATOR] không lấy được domain mail.tm: {e}")
    return [("mail.tm", d) for d in domains if not _book_blocked(d)]


def _make_box(provider: str, domain: str) -> dict:
    address = f"{_rand_str(random.randint(9, 12))}{random.randint(10, 99)}@{domain}"
    if provider == "tempmail.plus":
        return {"provider": provider, "address": address, "domain": domain, "token": address}

    password = _rand_str(16, string.ascii_letters + string.digits + "!@#")
    st, _, text = _hc_json("POST", "https://api.mail.tm/accounts",
                           payload={"address": address, "password": password}, tries=2)
    if st not in (200, 201):
        raise RuntimeError(f"mail.tm create HTTP {st}")
    st, data, _ = _hc_json("POST", "https://api.mail.tm/token",
                           payload={"address": address, "password": password}, tries=2)
    token = (data or {}).get("token") if isinstance(data, dict) else None
    if not token:
        raise RuntimeError("mail.tm không lấy được token")
    return {"provider": provider, "address": address, "domain": domain, "token": token}


def _mail_fetch(box: dict) -> list[tuple[str, str]]:
    """[(mail_id, nội dung)] — mới nhất trước."""
    provider = box.get("provider")
    out: list[tuple[str, str]] = []

    if provider == "tempmail.plus":
        addr = urllib.parse.quote(box["address"])
        st, data, _ = _hc_json("GET", f"https://tempmail.plus/api/mails?email={addr}&limit=15",
                               tries=2)
        mails = (data or {}).get("mail_list") or [] if isinstance(data, dict) else []
        for m in mails[:8]:
            mid = str(m.get("mail_id"))
            st2, detail, _ = _hc_json(
                "GET", f"https://tempmail.plus/api/mails/{mid}?email={addr}", tries=2)
            body = ""
            if isinstance(detail, dict):
                body = f"{detail.get('text') or ''} {detail.get('html') or ''}"
            out.append((mid, body))
        return out

    headers = {"Authorization": f"Bearer {box.get('token', '')}"}
    st, data, _ = _hc_json("GET", "https://api.mail.tm/messages", headers=headers, tries=2)
    msgs = (data or {}).get("hydra:member") or [] if isinstance(data, dict) else []
    for m in msgs[:6]:
        mid = m.get("id")
        if not mid:
            continue
        body = " ".join(str(m.get(k) or "") for k in ("subject", "intro"))
        st2, detail, _ = _hc_json(
            "GET", f"https://api.mail.tm/messages/{mid}", headers=headers, tries=2)
        if isinstance(detail, dict):
            html_body = detail.get("html")
            if isinstance(html_body, list):
                html_body = " ".join(x for x in html_body if isinstance(x, str))
            body += f" {detail.get('text') or ''} {html_body or ''}"
        out.append((mid, body))
    return out


def _wait_otp(box: dict, timeout: int, interval: int) -> str | None:
    deadline = time.time() + timeout
    seen: set = set()
    while time.time() < deadline:
        try:
            for mid, body in _mail_fetch(box):
                if mid in seen:
                    continue
                seen.add(mid)
                otp = _extract_otp(body)
                if otp:
                    return otp
        except Exception:
            pass
        time.sleep(interval)
    return None


# ---------- tạo 1 account ----------

def _create_account_blocking() -> dict:
    """Chạy trong thread: mail tạm -> send-code -> OTP -> JWT -> mật khẩu -> check-in."""
    cands = _mail_candidates()
    if not cands:
        raise RuntimeError("không có domain mail khả dụng (tất cả bị chặn)")

    last_err = ""

    for _ in range(CREATOR_MAX_ATTEMPTS):
        if not cands:
            cands = _mail_candidates()
            if not cands:
                break
        provider, domain = cands.pop(0)

        try:
            box = _make_box(provider, domain)
            log.info(f"[CREATOR] mail: {box['address']} ({provider})")

            st, data, text = _hc_json("POST", f"{ALLKEY_API}/api/auth/send-code",
                                      payload={"email": box["address"]})
            if st != 200:
                msg = f"{st} {text[:90]}"
                if st == 403 and "limit" in text.lower():
                    _book_mark(domain, "blocked", msg)
                    log.warning(f"[CREATOR] domain {domain} bị chặn -> đổi domain")
                else:
                    last_err = f"send-code: {msg}"
                    log.warning(f"[CREATOR] send-code lỗi: {msg}")
                continue

            _book_mark(domain, "ok")
            otp = _wait_otp(box, CREATOR_OTP_TIMEOUT, CREATOR_OTP_INTERVAL)
            if not otp:
                last_err = "hết thời gian chờ OTP"
                log.warning(f"[CREATOR] {box['address']}: không nhận được OTP")
                continue

            st, data, text = _hc_json("POST", f"{ALLKEY_API}/api/auth/email-login",
                                      payload={"email": box["address"], "code": otp})
            if st != 200 or not isinstance(data, dict) or data.get("code") != 200:
                message = (data or {}).get("message") if isinstance(data, dict) else text[:90]
                last_err = f"email-login: {st} {message}"
                log.warning(f"[CREATOR] email-login lỗi: {st} {message}")
                if "limit" in str(message).lower():
                    _book_mark(domain, "blocked", str(message))
                continue

            jwt = str(((data.get("data") or {}).get("token") or "")).strip()
            if len(jwt) < 21:
                last_err = "không lấy được JWT"
                log.warning("[CREATOR] email-login không trả JWT")
                continue

            password = ""
            if AUTO_CREATE_SET_PW:
                pw = _rand_password()
                st_pw, _, _ = _hc_json("PUT", f"{ALLKEY_API}/api/user/password", jwt=jwt,
                                       payload={"old_password": "", "new_password": pw},
                                       tries=2)
                if st_pw == 200:
                    password = pw

            checkin_ok = False
            st_ci, data_ci, _ = _hc_json("POST", f"{ALLKEY_API}/api/user/check-in",
                                        jwt=jwt, payload={}, tries=2)
            if isinstance(data_ci, dict) and data_ci.get("code") == 200:
                checkin_ok = True
            else:
                msg = str((data_ci or {}).get("message", "")).lower() \
                    if isinstance(data_ci, dict) else ""
                if any(k in msg for k in ("already", "today", "checked")):
                    checkin_ok = True

            credits = None
            st_cr, data_cr, _ = _hc_json("GET", f"{ALLKEY_API}/api/user/credits",
                                         jwt=jwt, tries=2)
            if isinstance(data_cr, dict) and data_cr.get("code") == 200:
                try:
                    credits = int(data_cr["data"]["credits"])
                except (KeyError, TypeError, ValueError):
                    credits = None

            # Cấu trúc account giữ y như cũ — không thêm field nào
            return {
                "email":        box["address"],
                "password":     password,
                "jwt":          jwt,
                "created":      datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                "last_credit":  credits,
                "last_checkin": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                "checkin_ok":   checkin_ok,
            }

        except Exception as e:
            last_err = f"{type(e).__name__}: {str(e)[:110]}"
            log.warning(f"[CREATOR] lỗi ({domain}): {last_err}")
            time.sleep(2)

    raise RuntimeError(last_err or "tạo account thất bại")


# ---------- điều phối ----------

_creator_state: dict = {
    "enabled":          AUTO_CREATE_ENABLED,
    "interval_minutes": AUTO_CREATE_MINUTES,
    "max_accounts":     AUTO_CREATE_MAX,
    "last_run":         None,
    "next_run":         None,
    "last_result":      None,     # {at, success, email, credit, error}
    "total_created":    0,
    "total_failed":     0,
    "schedule":         f"1 account / {int(AUTO_CREATE_MINUTES)} min",
}
_creator_busy = False


async def _create_and_store(manual: bool = False) -> dict:
    """Tạo 1 account rồi lưu vào storage. Dùng chung cho worker và nút bấm."""
    global _creator_busy

    if _creator_busy:
        return {"success": False, "error": "đang tạo account khác, thử lại sau"}

    if AUTO_CREATE_MAX > 0 and len(get_all_accounts()) >= AUTO_CREATE_MAX:
        log.info(f"[CREATOR] đã đủ {AUTO_CREATE_MAX} account — bỏ qua")
        return {"success": False, "error": f"đã đủ {AUTO_CREATE_MAX} account"}

    _creator_busy = True
    started      = datetime.now(timezone.utc)
    log.info(f"[CREATOR] Bắt đầu tạo account{' (thủ công)' if manual else ''}...")

    result = {"at": started.isoformat(), "success": False,
              "email": None, "credit": None, "error": None}

    try:
        account = await asyncio.to_thread(_create_account_blocking)

        if _find_account_by_email(account["email"]):
            raise RuntimeError("email đã tồn tại trong storage")

        save_encrypted({
            "received_at": datetime.now(timezone.utc).isoformat(),
            "accounts":    [account],
        })

        _creator_state["total_created"] += 1
        result.update({"success": True, "email": account["email"],
                       "credit": account.get("last_credit")})
        log.info(f"[CREATOR] ✓ {account['email']} | credit={account.get('last_credit')}")

    except Exception as e:
        _creator_state["total_failed"] += 1
        result["error"] = str(e)[:200]
        log.warning(f"[CREATOR] ✗ {result['error']}")

    finally:
        _creator_busy = False
        _creator_state["last_run"]    = started.isoformat()
        _creator_state["last_result"] = result
        _creator_state["schedule"]    = f"1 account / {_creator_state['interval_minutes']} min"

    return result


async def creator_worker() -> None:
    """Cứ mỗi interval phút tạo 1 account. Bật/tắt & đổi interval có hiệu lực ngay."""
    log.info(f"[CREATOR] Khởi động — {_creator_state['schedule']} "
             f"({'bật' if _creator_state['enabled'] else 'tắt'})")

    while True:
        if not _creator_state["enabled"]:
            _creator_state["next_run"] = None
            await asyncio.sleep(3)
            continue

        interval = max(1.0, float(_creator_state["interval_minutes"]))

        # Mốc kế tiếp tính từ lần tạo gần nhất (kể cả tạo tay), không tính từ lúc restart
        target = None
        if _creator_state.get("last_run"):
            try:
                last = datetime.fromisoformat(str(_creator_state["last_run"]))
                target = last + timedelta(minutes=interval)
            except ValueError:
                target = None
        if target is None or target <= datetime.now(timezone.utc):
            target = datetime.now(timezone.utc) + timedelta(minutes=interval)
        _creator_state["next_run"] = target.isoformat()

        # Ngủ tới target, mỗi 2s kiểm tra bị tắt hay đổi số phút
        while True:
            if not _creator_state["enabled"]:
                break
            cur_interval = max(1.0, float(_creator_state["interval_minutes"]))
            if cur_interval != interval:
                interval = cur_interval
                target   = datetime.now(timezone.utc) + timedelta(minutes=interval)
                _creator_state["next_run"] = target.isoformat()

            remaining = (target - datetime.now(timezone.utc)).total_seconds()
            if remaining <= 0:
                break
            await asyncio.sleep(min(remaining, 2))

        if not _creator_state["enabled"]:
            continue
        if _creator_busy:
            await asyncio.sleep(3)
            continue

        await _create_and_store()

# =====================================================
# DASHBOARD HTML
# =====================================================

DASHBOARD_HTML = r"""
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#06121a">
<title>ABYSS | Dashboard</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Be+Vietnam+Pro:wght@400;500;600;700&family=JetBrains+Mono:wght@500;600&display=swap" rel="stylesheet">
<style>
:root{
 --bg:#06121a;--surface:#0a1b26;--raised:#0f2432;--line:#16303f;--line-2:#1f4155;
 --text:#d9e8ee;--muted:#7592a1;--faint:#4c6877;
 --amber:#f2b441;--amber-ink:#2a1c00;--ok:#4fd1a5;--bad:#ef6a5b;
 --sans:'Be Vietnam Pro',system-ui,-apple-system,'Segoe UI',Roboto,Arial,sans-serif;
 --mono:'JetBrains Mono',ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
}
*{box-sizing:border-box;}
html{color-scheme:dark;}
body{margin:0;background:var(--bg);color:var(--text);font:13px/1.45 var(--sans);-webkit-font-smoothing:antialiased;}
:focus-visible{outline:2px solid var(--amber);outline-offset:2px;}

/* top bar */
.topbar{position:sticky;top:0;z-index:20;display:flex;align-items:center;justify-content:space-between;padding:10px 20px;background:rgba(6,18,26,.9);backdrop-filter:blur(8px);border-bottom:1px solid var(--line);}
.brand{display:flex;align-items:center;gap:9px;font-weight:700;font-size:16px;letter-spacing:.14em;}
.brand i{width:9px;height:9px;border-radius:50%;background:var(--amber);box-shadow:0 0 0 3px rgba(242,180,65,.18);}
.brand small{font-weight:400;font-size:12px;letter-spacing:0;color:var(--muted);margin-left:4px;}
.status{display:flex;align-items:center;gap:7px;color:var(--muted);font-size:12px;}
.dot{display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--faint);}
.dot.ok{background:var(--ok);}
.dot.bad{background:var(--bad);}

.wrap{max-width:960px;margin:0 auto;padding:16px 20px 28px;}

/* overview */
.overview{background:var(--surface);border:1px solid var(--line);border-radius:10px;overflow:hidden;}
.figs{display:flex;align-items:stretch;flex-wrap:wrap;}
.fig{display:flex;flex-direction:column;gap:3px;padding:12px 20px;border-right:1px solid var(--line);min-width:118px;}
.fig b{font:600 20px/1.1 var(--mono);color:var(--text);}
.fig b small{font-size:13px;font-weight:500;color:var(--faint);}
.fig span{font-size:12px;color:var(--muted);}
.fig-act{margin-left:auto;display:flex;align-items:center;gap:8px;padding:0 14px;}
.worker{display:flex;flex-wrap:wrap;gap:4px 24px;padding:9px 20px;border-top:1px solid var(--line);font-size:12px;color:var(--muted);background:rgba(255,255,255,.015);}
.worker b{color:var(--text);font-weight:500;margin-left:6px;}
.worker.creator{border-top:1px dashed var(--line-2);}
.cr-btns{margin-left:auto;display:flex;gap:6px;}
.cr-btns .btn{padding:4px 10px;font-size:11px;}

/* buttons */
.btn{font:600 12px var(--sans);border:1px solid var(--line-2);background:transparent;color:var(--text);padding:7px 13px;border-radius:6px;cursor:pointer;}
.btn:hover{background:var(--raised);}
.btn.primary{background:var(--amber);border-color:var(--amber);color:var(--amber-ink);}
.btn.primary:hover{filter:brightness(1.08);background:var(--amber);}
.btn:disabled{opacity:.4;cursor:not-allowed;}
.ib{width:27px;height:27px;display:inline-flex;align-items:center;justify-content:center;border:1px solid transparent;background:transparent;color:var(--muted);border-radius:6px;cursor:pointer;padding:0;flex:none;}
.ib:hover{background:var(--raised);color:var(--text);border-color:var(--line-2);}
.ib.go:hover{color:var(--ok);}
.ib.key:hover{color:var(--amber);}
.ib svg{width:15px;height:15px;stroke:currentColor;fill:none;stroke-width:2;stroke-linecap:round;stroke-linejoin:round;}

/* panel + table */
.panel{margin-top:14px;background:var(--surface);border:1px solid var(--line);border-radius:10px;overflow:hidden;}
.panel-head{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:10px 14px;flex-wrap:wrap;}
.panel-head h2{display:inline;font-size:14px;font-weight:600;margin:0;}
.count{color:var(--muted);font-size:12px;margin-left:8px;}
.tools{display:flex;gap:8px;align-items:center;}
.search{background:var(--bg);border:1px solid var(--line-2);border-radius:6px;padding:7px 11px;color:var(--text);width:210px;max-width:100%;outline:none;font:13px var(--sans);}
.search:focus{border-color:var(--amber);}
.search::placeholder{color:var(--faint);}
.table-wrap{overflow-x:auto;}
table{width:100%;border-collapse:collapse;}
th,td{text-align:left;padding:6px 14px;border-top:1px solid var(--line);}
th{font-size:12px;font-weight:500;color:var(--muted);background:var(--raised);padding-top:7px;padding-bottom:7px;}
tbody tr:hover{background:rgba(255,255,255,.025);}
.num{text-align:right;}
.c{text-align:center;}
.r{text-align:right;}
.cell-id{display:flex;align-items:center;gap:4px;flex-wrap:wrap;}
.idn{font:600 13px var(--mono);min-width:38px;}
.mail{display:none;margin-left:6px;color:var(--amber);font-weight:500;word-break:break-all;}
.cell-id.show .mail{display:inline;}
.eye .off{display:none;}
.cell-id.show .eye .on{display:none;}
.cell-id.show .eye .off{display:block;}
.credit{font:600 13px var(--mono);}
.ck{display:inline-flex;align-items:center;justify-content:center;width:20px;height:20px;border-radius:50%;font-size:12px;font-weight:700;}
.ck.ok{background:rgba(79,209,165,.15);color:var(--ok);}
.ck.no{background:rgba(239,106,91,.14);color:var(--bad);}
.acts{display:inline-flex;gap:2px;}
.empty{text-align:center;color:var(--muted);padding:28px;}
.bottom{display:flex;justify-content:space-between;align-items:center;padding:9px 14px;color:var(--muted);font-size:12px;border-top:1px solid var(--line);}
.pages{display:flex;gap:6px;}
.footer{color:var(--faint);text-align:center;font-size:11px;margin-top:14px;}

/* modal */
.modal-overlay{display:none;position:fixed;inset:0;background:rgba(2,8,12,.75);z-index:1000;align-items:center;justify-content:center;padding:14px;}
.modal-overlay.active{display:flex;}
.modal{background:var(--surface);border:1px solid var(--line-2);border-radius:10px;padding:18px 20px;width:min(460px,100%);}
.modal h3{margin:0 0 2px;font-size:15px;font-weight:600;}
.modal .sub{color:var(--muted);font-size:12px;margin-bottom:12px;}
.modal label{display:block;color:var(--muted);font-size:12px;margin:10px 0 4px;}
.modal input,.modal textarea{width:100%;background:var(--bg);border:1px solid var(--line-2);border-radius:6px;padding:8px 11px;color:var(--text);font:12px var(--mono);outline:none;resize:vertical;}
.modal input{font-family:var(--sans);font-size:13px;}
.modal input:focus,.modal textarea:focus{border-color:var(--amber);}
.modal-btns{display:flex;gap:8px;justify-content:flex-end;margin-top:14px;}

.toast{position:fixed;bottom:18px;right:18px;background:var(--ok);color:#032b1d;padding:8px 14px;border-radius:6px;font-size:13px;font-weight:600;opacity:0;transition:opacity .25s;pointer-events:none;z-index:2000;max-width:calc(100vw - 36px);}
.toast.bad{background:var(--bad);color:#2b0904;}
.toast.show{opacity:1;}

@media(max-width:640px){
 .topbar{padding:9px 12px;}
 .wrap{padding:12px 10px 24px;}
 .fig{padding:10px 14px;flex:1;min-width:0;}
 .fig-act{width:100%;padding:8px 14px;border-top:1px solid var(--line);flex-direction:column;align-items:stretch;gap:6px;}
 .fig-act .btn{width:100%;}
 .cr-btns{margin-left:0;width:100%;}
 .cr-btns .btn{flex:1;}
 .worker{padding:8px 14px;}
 .search{width:100%;}
 .tools{width:100%;}
 th,td{padding:6px 10px;}
}
@media(prefers-reduced-motion:reduce){.toast{transition:none;}}
</style>
</head>
<body>
<header class="topbar">
 <div class="brand"><i></i>ABYSS<small>Check-in manager</small></div>
 <div class="status"><span class="dot ok" id="srv-dot"></span><span id="srv-status">Online</span><a href="/image" style="margin-left:14px;color:var(--amber);font-size:12px;font-weight:600;text-decoration:none;">🎨 Image Gen</a></div>
</header>

<main class="wrap">
 <section class="overview">
  <div class="figs">
   <div class="fig"><b id="total">—</b><span>Accounts</span></div>
   <div class="fig"><b id="credits">—</b><span>Total credit</span></div>
   <div class="fig"><b id="checked-today">—</b><span>Checked in today</span></div>
   <div class="fig-act">
    <button class="btn" onclick="triggerCreate()">+ Create account</button>
    <button class="btn primary" onclick="triggerCheckin()">Run now</button>
   </div>
  </div>
  <div class="worker">
   <span>Worker<b id="w-status">—</b></span>
   <span>Last run<b id="w-last">—</b></span>
   <span>Next run<b id="w-next">—</b></span>
   <span>Schedule<b id="w-sched">—</b></span>
   <span>Runs<b id="w-runs">—</b></span>
  </div>
  <div class="worker creator">
   <span>Auto-create<b id="cr-status">—</b></span>
   <span>Every<b id="cr-every">—</b></span>
   <span>Last<b id="cr-last">—</b></span>
   <span>Next<b id="cr-next">—</b></span>
   <span>Created<b id="cr-total">—</b></span>
   <span>Failed<b id="cr-fail">—</b></span>
   <span class="cr-btns">
    <button class="btn" id="cr-toggle" onclick="toggleCreator()">Pause</button>
    <button class="btn" onclick="editInterval()">Interval</button>
   </span>
  </div>
 </section>

 <section class="panel">
  <div class="panel-head">
   <div><h2>Accounts</h2><span class="count" id="subtitle">Loading...</span></div>
   <div class="tools">
    <input class="search" id="search" placeholder="Search email or #id" autocomplete="off">
    <button class="btn primary" onclick="openAdd()">+ Add JWT</button>
   </div>
  </div>
  <div class="table-wrap">
   <table>
    <thead><tr>
     <th>ID</th><th class="num">Credit</th><th class="c">Check-in</th><th class="r">Actions</th>
    </tr></thead>
    <tbody id="rows"><tr><td colspan="4" class="empty">Loading...</td></tr></tbody>
   </table>
  </div>
  <div class="bottom">
   <span id="pageinfo">Page 1</span>
   <div class="pages">
    <button class="btn" id="prev">Previous</button>
    <button class="btn" id="next">Next</button>
   </div>
  </div>
 </section>
 <div class="footer">Encrypted storage. <span id="updated">—</span></div>
</main>

<!-- JWT modal (add / update) -->
<div class="modal-overlay" id="jwtModal">
 <div class="modal">
  <h3 id="mTitle">Add JWT</h3>
  <div class="sub" id="mSub"></div>
  <div id="mEmailWrap">
   <label for="mEmail">Email (optional, auto-detected from the JWT)</label>
   <input id="mEmail" type="email" autocomplete="off" placeholder="name@example.com">
  </div>
  <label for="mJwt" id="mJwtLabel">JWT token (one per line to add several)</label>
  <textarea id="mJwt" rows="5" spellcheck="false" placeholder="eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9..."></textarea>
  <div class="modal-btns">
   <button class="btn" onclick="closeModal()">Cancel</button>
   <button class="btn primary" id="mSave" onclick="saveModal()">Add</button>
  </div>
 </div>
</div>

<div class="toast" id="toast"></div>

<script>
let page=1,query="",totalPages=1,searchTimer;
let modalMode="add",modalTarget=null,busy=false;
const byId=new Map(),shown=new Set();
const _apiKey=prompt("Enter API Key:","abyss")||"abyss";
let creatorState={},lastCreatorSeen=null;

const S='viewBox="0 0 24 24"';
const ICON={
 eyeOn:'<svg class="on" '+S+'><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg>',
 eyeOff:'<svg class="off" '+S+'><path d="M9.88 9.88a3 3 0 1 0 4.24 4.24"/><path d="M10.73 5.08A10.43 10.43 0 0 1 12 5c7 0 10 7 10 7a13.16 13.16 0 0 1-1.67 2.68"/><path d="M6.61 6.61A13.53 13.53 0 0 0 2 12s3 7 10 7a9.74 9.74 0 0 0 5.39-1.61"/><path d="M2 2l20 20"/></svg>',
 key:'<svg '+S+'><path d="M21 2l-2 2m-7.61 7.61a5.5 5.5 0 1 1-7.78 7.78 5.5 5.5 0 0 1 7.78-7.78zm0 0L15.5 7.5m0 0l3 3L22 7l-3-3m-3.5 3.5L19 4"/></svg>',
 copy:'<svg '+S+'><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>',
 play:'<svg '+S+'><polygon points="6 4 20 12 6 20 6 4"/></svg>'
};

function esc(v){return String(v??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));}
function errMsg(d){const x=d&&d.detail;return typeof x==="string"?x:"Dữ liệu không hợp lệ";}
function showToast(msg,ok=true){
 const t=document.getElementById("toast");
 t.textContent=msg;t.classList.toggle("bad",!ok);
 t.classList.add("show");setTimeout(()=>t.classList.remove("show"),2800);
}
function showJwtViewer(email,jwt){
 let ov=document.getElementById("jwtViewer");
 if(!ov){
  ov=document.createElement("div");ov.id="jwtViewer";
  ov.style.cssText="display:none;position:fixed;inset:0;background:rgba(2,8,12,.82);z-index:2000;align-items:center;justify-content:center;padding:16px;";
  ov.innerHTML=
   '<div style="background:var(--surface);border:1px solid var(--line-2);border-radius:10px;padding:20px 22px;width:min(640px,100%);display:flex;flex-direction:column;gap:10px;">'+
   '<div style="display:flex;justify-content:space-between;align-items:center;">'+
    '<span style="font-weight:600;font-size:14px;color:var(--text)">JWT Token</span>'+
    '<span id="jwtViewerEmail" style="font-size:12px;color:var(--muted);word-break:break-all;"></span>'+
   '</div>'+
   '<textarea id="jwtViewerTA" rows="7" readonly onclick="this.select()" style="width:100%;background:var(--bg);border:1px solid var(--line-2);border-radius:6px;padding:10px 12px;color:var(--text);font:12px/1.5 var(--mono);resize:vertical;outline:none;word-break:break-all;cursor:text;"></textarea>'+
   '<p style="margin:0;font-size:11px;color:var(--muted)">Click vào ô trên rồi Ctrl+A → Ctrl+C để copy toàn bộ.</p>'+
   '<div style="display:flex;justify-content:flex-end;">'+
    '<button class="btn" onclick="document.getElementById(\'jwtViewer\').style.display=\'none\'">Đóng</button>'+
   '</div>'+
   '</div>';
  document.body.appendChild(ov);
 }
 document.getElementById("jwtViewerEmail").textContent=email||"";
 const ta=document.getElementById("jwtViewerTA");
 ta.value=jwt||"";
 ov.style.display="flex";
 setTimeout(()=>{ta.focus();ta.select();},60);
}
async function getAndCopyJwt(email){
 try{
  const {ok,d}=await api("/api/accounts/"+encodeURIComponent(email)+"/jwt");
  if(!ok||!d.jwt){showToast("Không lấy được JWT",false);return;}
  showJwtViewer(email,d.jwt);
 }catch(e){showToast("Lỗi kết nối server",false);}
}
async function api(path,method="GET",body){
 const opt={method,headers:{"X-API-Key":_apiKey}};
 if(body!==undefined){opt.headers["Content-Type"]="application/json";opt.body=JSON.stringify(body);}
 const r=await fetch(path,opt);
 let d={};try{d=await r.json();}catch(e){}
 return {ok:r.ok,d};
}

/* ---------- modal: add / update JWT ---------- */
function openModal(){
 document.getElementById("mJwt").value="";
 document.getElementById("mEmail").value="";
 document.getElementById("jwtModal").classList.add("active");
 setTimeout(()=>document.getElementById("mJwt").focus(),80);
}
function openAdd(){
 modalMode="add";modalTarget=null;
 document.getElementById("mTitle").textContent="Add JWT";
 document.getElementById("mSub").textContent="Account mới sẽ được tạo từ email trong JWT.";
 document.getElementById("mEmailWrap").style.display="";
 document.getElementById("mJwtLabel").textContent="JWT token (mỗi dòng một token để thêm nhiều)";
 document.getElementById("mSave").textContent="Add";
 openModal();
}
function openUpdate(a){
 modalMode="update";modalTarget=a;
 document.getElementById("mTitle").textContent="Update JWT";
 document.getElementById("mSub").textContent="Account #"+a.id;
 document.getElementById("mEmailWrap").style.display="none";
 document.getElementById("mJwtLabel").textContent="JWT token mới";
 document.getElementById("mSave").textContent="Save";
 openModal();
}
function closeModal(){document.getElementById("jwtModal").classList.remove("active");}

async function saveModal(){
 if(busy)return;
 const tokens=document.getElementById("mJwt").value.split(/\s+/).filter(Boolean);
 if(!tokens.length||tokens.some(t=>t.length<21)){showToast("JWT trống hoặc quá ngắn!",false);return;}
 busy=true;const btn=document.getElementById("mSave");btn.disabled=true;
 try{
  if(modalMode==="update"){
   if(tokens.length!==1){showToast("Chỉ dán 1 JWT",false);return;}
   const {ok,d}=await api("/api/accounts/"+encodeURIComponent(modalTarget.email)+"/jwt","PUT",{jwt:tokens[0]});
   if(ok){showToast("Đã cập nhật JWT #"+modalTarget.id);closeModal();loadData();}
   else showToast(errMsg(d),false);
   return;
  }
  const email=document.getElementById("mEmail").value.trim();
  let added=0,updated=0;const fails=[];
  for(const jwt of tokens){
   const {ok,d}=await api("/api/accounts/jwt","POST",{jwt,email:(tokens.length===1&&email)?email:null});
   if(ok){d.created?added++:updated++;}else fails.push(errMsg(d));
  }
  const parts=[];
  if(added)parts.push("thêm "+added);
  if(updated)parts.push("cập nhật "+updated);
  if(fails.length)parts.push("lỗi "+fails.length+": "+fails[0]);
  showToast(parts.join(", ")||"Không có thay đổi",!fails.length);
  if(added||updated){loadData();setTimeout(loadData,6000);}
  if(!fails.length)closeModal();
 }catch(e){showToast("Request failed",false);}
 finally{busy=false;btn.disabled=false;}
}

async function triggerCheckin(){
 try{
  showToast("Đang kích hoạt check-in...");
  const {ok,d}=await api("/api/worker/run","POST");
  if(ok)showToast("Đã chạy check-in ngầm");
  else showToast(errMsg(d),false);
 }catch(e){showToast("Request failed",false);}
}
async function checkinOne(a){
 try{
  showToast("Đang check-in #"+a.id+"...");
  const {ok,d}=await api("/api/worker/checkin/"+encodeURIComponent(a.email),"POST");
  if(ok&&d.success)showToast("✓ #"+a.id+" credit: "+d.credit);
  else showToast(d.error||errMsg(d)||"Failed",false);
  setTimeout(loadData,1200);
 }catch(e){showToast("Error",false);}
}

/* ---------- account creator ---------- */
async function triggerCreate(){
 try{
  showToast("Đang tạo account mới...");
  const {ok,d}=await api("/api/creator/run","POST");
  if(ok)showToast("Đã bắt đầu tạo account");
  else showToast(errMsg(d),false);
 }catch(e){showToast("Request failed",false);}
}
async function toggleCreator(){
 try{
  const {ok,d}=await api("/api/creator/config","POST",{enabled:!creatorState.enabled});
  if(ok){showToast(d.enabled?"Đã bật tạo tự động":"Đã tạm dừng tạo tự động");loadCreator();}
  else showToast(errMsg(d),false);
 }catch(e){showToast("Request failed",false);}
}
async function editInterval(){
 const cur=creatorState.interval_minutes||5;
 const v=prompt("Tạo 1 account mỗi bao nhiêu phút?",""+cur);
 if(v===null)return;
 const n=Number(v);
 if(!isFinite(n)||n<1){showToast("Số phút không hợp lệ",false);return;}
 try{
  const {ok,d}=await api("/api/creator/config","POST",{interval_minutes:n});
  if(ok){showToast("Đã đổi: 1 account / "+d.interval_minutes+" phút");loadCreator();}
  else showToast(errMsg(d),false);
 }catch(e){showToast("Request failed",false);}
}
async function loadCreator(){
 try{
  const r=await fetch("/api/creator/status");
  const d=await r.json();
  creatorState=d;
  const state=d.busy?"Creating...":(d.enabled?"Active":"Paused");
  document.getElementById("cr-status").innerHTML='<span class="dot '+(d.enabled?"ok":"bad")+'"></span> '+state;
  document.getElementById("cr-every").textContent=Number(d.interval_minutes)+" min";
  document.getElementById("cr-last").textContent=fmt(d.last_run);
  document.getElementById("cr-next").textContent=d.next_run?fmt(d.next_run):"—";
  document.getElementById("cr-total").textContent=Number(d.total_created||0).toLocaleString();
  document.getElementById("cr-fail").textContent=Number(d.total_failed||0).toLocaleString();
  document.getElementById("cr-toggle").textContent=d.enabled?"Pause":"Resume";
  const lr=d.last_result;
  if(lr&&lr.at&&lr.at!==lastCreatorSeen){
   const first=lastCreatorSeen!==null;
   lastCreatorSeen=lr.at;
   if(first){
    if(lr.success){showToast("✓ Account mới: "+lr.email);loadData();}
    else showToast("Tạo account lỗi: "+(lr.error||"?"),false);
   }
  }
 }catch(e){}
}

document.getElementById("rows").addEventListener("click",e=>{
 const b=e.target.closest("button[data-act]");if(!b)return;
 const a=byId.get(Number(b.dataset.id));if(!a)return;
 const act=b.dataset.act;
 if(act==="eye"){
  const cell=b.closest(".cell-id");cell.classList.toggle("show");
  const open=cell.classList.contains("show");
  open?shown.add(a.id):shown.delete(a.id);
  b.title=open?"Hide email":"Show email";
 }
 else if(act==="jwt")openUpdate(a);
 else if(act==="copy")getAndCopyJwt(a.email);
 else if(act==="ci")checkinOne(a);
});

/* ---------- data ---------- */
const fmt=iso=>iso?new Date(iso).toLocaleString([],{day:"2-digit",month:"2-digit",hour:"2-digit",minute:"2-digit"}):"—";

async function loadWorkerStatus(){
 try{
  const r=await fetch("/api/worker/status");
  const d=await r.json();
  document.getElementById("w-status").innerHTML='<span class="dot '+(d.running?"ok":"bad")+'"></span> '+(d.running?"Running":"Stopped");
  document.getElementById("w-last").textContent=fmt(d.last_run);
  document.getElementById("w-next").textContent=fmt(d.next_run);
  document.getElementById("w-sched").textContent=d.schedule||"—";
  document.getElementById("w-runs").textContent=d.total_runs;
 }catch(e){}
}

function setServer(ok){
 document.getElementById("srv-dot").className="dot "+(ok?"ok":"bad");
 document.getElementById("srv-status").textContent=ok?"Online":"Offline";
}

async function loadData(){
 try{
  const p=new URLSearchParams({page,q:query});
  const r=await fetch("/api/dashboard/accounts?"+p);
  if(!r.ok)throw new Error("API error");
  const d=await r.json();
  setServer(true);
  document.getElementById("total").textContent=Number(d.total).toLocaleString();
  document.getElementById("credits").textContent=Number(d.total_credit).toLocaleString();
  document.getElementById("checked-today").innerHTML=Number(d.checked_today).toLocaleString()+"<small>/"+Number(d.total).toLocaleString()+"</small>";
  document.getElementById("subtitle").textContent=query?d.matched+" of "+d.total:d.total+" total";
  totalPages=Math.max(1,d.pages);
  if(page>totalPages){page=totalPages;return loadData();}
  document.getElementById("pageinfo").textContent="Page "+page+" / "+totalPages;
  document.getElementById("prev").disabled=page<=1;
  document.getElementById("next").disabled=page>=totalPages;
  const rows=document.getElementById("rows");
  byId.clear();
  if(!d.accounts.length){
   rows.innerHTML='<tr><td colspan="4" class="empty">'+(query?"No accounts match":"No accounts yet. Use Add JWT to create one.")+'</td></tr>';
  }else{
   rows.innerHTML=d.accounts.map(a=>{
    byId.set(a.id,a);
    const open=shown.has(a.id);
    const cr=(a.last_credit===null||a.last_credit===undefined)?"—":Number(a.last_credit).toLocaleString();
    return `<tr>
     <td><div class="cell-id${open?" show":""}"><span class="idn">#${a.id}</span><button class="ib eye" data-act="eye" data-id="${a.id}" title="${open?"Hide":"Show"} email" aria-label="Toggle email">${ICON.eyeOn}${ICON.eyeOff}</button><span class="mail">${esc(a.email)}</span></div></td>
     <td class="num credit">${cr}</td>
     <td class="c"><span class="ck ${a.checked?"ok":"no"}" title="${a.checked?"Checked in today":"Not checked in today"}">${a.checked?"✓":"✕"}</span></td>
     <td class="r"><div class="acts">
      <button class="ib key" data-act="jwt" data-id="${a.id}" title="Update JWT" aria-label="Update JWT">${ICON.key}</button>
      <button class="ib" data-act="copy" data-id="${a.id}" title="Copy JWT" aria-label="Copy JWT">${ICON.copy}</button>
      <button class="ib go" data-act="ci" data-id="${a.id}" title="Check-in now" aria-label="Check-in now">${ICON.play}</button>
     </div></td>
    </tr>`;
   }).join("");
  }
  document.getElementById("updated").textContent="Updated "+new Date().toLocaleTimeString();
 }catch(e){
  setServer(false);
  document.getElementById("rows").innerHTML='<tr><td colspan="4" class="empty">Unable to load data</td></tr>';
 }
}

document.getElementById("search").addEventListener("input",function(){
 clearTimeout(searchTimer);
 searchTimer=setTimeout(()=>{query=this.value.trim();page=1;loadData();},300);
});
document.getElementById("prev").onclick=()=>{if(page>1){page--;loadData();}};
document.getElementById("next").onclick=()=>{if(page<totalPages){page++;loadData();}};
document.getElementById("jwtModal").addEventListener("click",e=>{if(e.target.id==="jwtModal")closeModal();});
document.getElementById("mJwt").addEventListener("keydown",e=>{if(e.key==="Enter"&&(e.ctrlKey||e.metaKey))saveModal();});
document.addEventListener("keydown",e=>{if(e.key==="Escape")closeModal();});

async function refreshAll(){await Promise.all([loadData(),loadWorkerStatus(),loadCreator()]);}
refreshAll();
setInterval(refreshAll,30000);
</script>
</body>
</html>
"""

IMAGEGEN_HTML = r"""
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#06121a">
<title>ABYSS | Image Gen</title>
<link href="https://fonts.googleapis.com/css2?family=Be+Vietnam+Pro:wght@400;500;600;700&family=JetBrains+Mono:wght@500;600&display=swap" rel="stylesheet">
<style>
:root{
  --bg:#06121a;--surface:#0a1b26;--raised:#0f2432;--line:#16303f;--line2:#1f4155;
  --text:#d9e8ee;--muted:#7592a1;--faint:#4c6877;
  --amber:#f2b441;--amber-ink:#2a1c00;--ok:#4fd1a5;--bad:#ef6a5b;--blue:#58a6ff;
  --sans:'Be Vietnam Pro',system-ui,sans-serif;
  --mono:'JetBrains Mono',monospace;
}
*{box-sizing:border-box;}html{color-scheme:dark;}
body{margin:0;background:var(--bg);color:var(--text);font:13px/1.5 var(--sans);-webkit-font-smoothing:antialiased;}
.topbar{position:sticky;top:0;z-index:20;display:flex;align-items:center;justify-content:space-between;padding:10px 20px;background:rgba(6,18,26,.92);backdrop-filter:blur(8px);border-bottom:1px solid var(--line);}
.brand{font-weight:700;font-size:15px;letter-spacing:.12em;display:flex;align-items:center;gap:8px;}
.brand i{width:9px;height:9px;border-radius:50%;background:var(--amber);}
.brand a{color:var(--muted);font-size:12px;font-weight:400;text-decoration:none;margin-left:12px;}
.brand a:hover{color:var(--text);}
.stats{display:flex;gap:16px;font-size:12px;color:var(--muted);}
.stats b{color:var(--text);}
.wrap{max-width:1100px;margin:0 auto;padding:16px 18px 32px;display:grid;grid-template-columns:380px 1fr;gap:16px;}
@media(max-width:760px){.wrap{grid-template-columns:1fr;}}
/* Submit panel */
.card{background:var(--surface);border:1px solid var(--line);border-radius:10px;overflow:hidden;}
.card-head{padding:12px 16px;border-bottom:1px solid var(--line);font-weight:600;font-size:13px;display:flex;align-items:center;gap:8px;}
.card-body{padding:14px 16px;}
label{display:block;font-size:12px;color:var(--muted);margin:10px 0 4px;}
label:first-child{margin-top:0;}
textarea,input,select{width:100%;background:var(--bg);border:1px solid var(--line2);border-radius:6px;padding:8px 10px;color:var(--text);font:13px var(--sans);outline:none;resize:vertical;}
textarea:focus,input:focus,select:focus{border-color:var(--amber);}
textarea{min-height:90px;}
.row{display:flex;gap:8px;}
.row>*{flex:1;}
.btn{font:600 12px var(--sans);border:1px solid var(--line2);background:transparent;color:var(--text);padding:8px 14px;border-radius:6px;cursor:pointer;width:100%;margin-top:12px;}
.btn:hover{background:var(--raised);}
.btn.primary{background:var(--amber);border-color:var(--amber);color:var(--amber-ink);}
.btn.primary:hover{filter:brightness(1.08);}
.btn:disabled{opacity:.4;cursor:not-allowed;}
/* Queue stats */
.qstats{display:flex;gap:0;border-bottom:1px solid var(--line);}
.qstat{flex:1;padding:10px 14px;text-align:center;border-right:1px solid var(--line);}
.qstat:last-child{border-right:none;}
.qstat b{display:block;font:700 18px var(--mono);line-height:1.1;}
.qstat span{font-size:11px;color:var(--muted);}
/* Task list */
.task-list{max-height:calc(100vh - 220px);overflow-y:auto;}
.task{display:grid;grid-template-columns:auto 1fr auto;gap:0 10px;align-items:start;padding:10px 14px;border-top:1px solid var(--line);cursor:default;transition:background .12s;}
.task:hover{background:rgba(255,255,255,.025);}
.task-icon{font-size:16px;line-height:1;padding-top:1px;}
.task-info{min-width:0;}
.task-id{font:600 11px var(--mono);color:var(--faint);margin-bottom:2px;}
.task-prompt{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:13px;}
.task-meta{font-size:11px;color:var(--muted);margin-top:2px;}
.task-thumb{width:52px;height:52px;border-radius:5px;object-fit:cover;border:1px solid var(--line2);}
.task-thumb-ph{width:52px;height:52px;border-radius:5px;background:var(--raised);border:1px solid var(--line);display:flex;align-items:center;justify-content:center;font-size:20px;}
.badge{display:inline-block;padding:1px 7px;border-radius:10px;font-size:10px;font-weight:700;letter-spacing:.04em;}
.badge-q{background:rgba(88,166,255,.15);color:var(--blue);}
.badge-r{background:rgba(242,180,65,.15);color:var(--amber);}
.badge-d{background:rgba(79,209,165,.15);color:var(--ok);}
.badge-f{background:rgba(239,106,91,.15);color:var(--bad);}
/* thumb modal */
.modal-ov{display:none;position:fixed;inset:0;background:rgba(0,0,0,.85);z-index:1000;align-items:center;justify-content:center;}
.modal-ov.on{display:flex;}
.modal-ov img{max-width:90vw;max-height:90vh;border-radius:8px;box-shadow:0 0 60px #000;}
.toast{position:fixed;bottom:16px;right:16px;background:var(--ok);color:#032b1d;padding:8px 14px;border-radius:6px;font:600 12px var(--sans);opacity:0;transition:opacity .2s;pointer-events:none;z-index:2000;max-width:calc(100vw-32px);}
.toast.bad{background:var(--bad);color:#2b0904;}
.toast.on{opacity:1;}
</style>
</head>
<body>
<header class="topbar">
  <div class="brand"><i></i>ABYSS <span style="color:var(--amber)">Image Gen</span>
    <a href="/">← Dashboard</a>
  </div>
  <div class="stats">
    <span>Queue <b id="hq">0</b></span>
    <span>Running <b id="hr">0</b></span>
    <span>Done <b id="hd">0</b></span>
    <span>Failed <b id="hf">0</b></span>
  </div>
</header>

<main class="wrap">
  <!-- Submit -->
  <div>
    <div class="card">
      <div class="card-head">🎨 Submit Task</div>
      <div class="card-body">
        <label>Prompt</label>
        <textarea id="prompt" placeholder="Mô tả ảnh cần tạo..."></textarea>
        <div class="row">
          <div>
            <label>Mode</label>
            <select id="mode">
              <option value="t2i">Text → Image</option>
              <option value="i2i">Image → Image</option>
            </select>
          </div>
          <div>
            <label>Chat ID (optional)</label>
            <input id="chat_id" type="number" placeholder="Telegram chat_id">
          </div>
        </div>
        <button class="btn primary" id="submitBtn" onclick="submitTask()">⚡ Generate</button>
        <button class="btn" onclick="submitBatch()">📦 Batch ×5</button>
      </div>
    </div>
    <div class="card" style="margin-top:14px;">
      <div class="card-head">📋 Prompts nhanh</div>
      <div class="card-body" id="quickPrompts" style="display:flex;flex-direction:column;gap:6px;"></div>
    </div>
  </div>

  <!-- Task list -->
  <div class="card">
    <div class="qstats">
      <div class="qstat"><b id="sq">0</b><span>Queued</span></div>
      <div class="qstat"><b id="sr">0</b><span>Running</span></div>
      <div class="qstat"><b id="sd">0</b><span>Done</span></div>
      <div class="qstat"><b id="sf">0</b><span>Failed</span></div>
    </div>
    <div class="task-list" id="taskList"><div style="padding:28px;text-align:center;color:var(--muted)">Đang kết nối...</div></div>
  </div>
</main>

<!-- Image modal -->
<div class="modal-ov" id="imgModal" onclick="this.classList.remove('on')">
  <img id="imgModalSrc" src="">
</div>

<div class="toast" id="toast"></div>

<script>
const _apiKey = prompt("API Key:","abyss")||"abyss";
const tasks   = new Map();   // id -> task
let evtSrc    = null;

const QUICK = [
  "a cinematic portrait of a woman in neon city, 4K",
  "a dragon flying over mountains at sunset, digital art",
  "cute cat astronaut in space, studio ghibli style",
  "futuristic Tokyo street at night, rain, neon reflections",
  "a serene Japanese garden with cherry blossoms",
];

function initQuick(){
  const c=document.getElementById("quickPrompts");
  QUICK.forEach(p=>{
    const b=document.createElement("button");
    b.className="btn";b.style.marginTop="0";b.style.textAlign="left";
    b.style.fontSize="12px";b.textContent=p;
    b.onclick=()=>{document.getElementById("prompt").value=p;};
    c.appendChild(b);
  });
}

function toast(msg,ok=true){
  const t=document.getElementById("toast");
  t.textContent=msg;t.classList.toggle("bad",!ok);
  t.classList.add("on");setTimeout(()=>t.classList.remove("on"),2800);
}

function statusBadge(s){
  const m={queued:"badge-q",running:"badge-r",done:"badge-d",failed:"badge-f"};
  const lbl={queued:"queued",running:"running",done:"done",failed:"failed"};
  return `<span class="badge ${m[s]||'badge-q'}">${lbl[s]||s}</span>`;
}
function statusIcon(s){
  return {queued:"⏳",running:"⚡",done:"✅",failed:"❌"}[s]||"⏳";
}

function renderTask(t){
  const thumb = t.result_url
    ? `<img class="task-thumb" src="${t.result_url}" onclick="showImg('${t.result_url}')" loading="lazy">`
    : `<div class="task-thumb-ph">${statusIcon(t.status)}</div>`;
  const elapsed = t.elapsed ? `${t.elapsed}s` : "";
  const ak = t.ak_status ? ` · ${t.ak_status}` : "";
  const err = t.error ? `<div style="color:var(--bad);font-size:11px;margin-top:2px">${t.error.slice(0,80)}</div>` : "";
  return `<div class="task" id="task-${t.id}">
    <div class="task-icon">${statusIcon(t.status)}</div>
    <div class="task-info">
      <div class="task-id">#${t.id} · ${t.mode} · ${statusBadge(t.status)}${ak}</div>
      <div class="task-prompt">${t.prompt}</div>
      <div class="task-meta">${elapsed}</div>
      ${err}
    </div>
    ${thumb}
  </div>`;
}

function upsertTask(t){
  tasks.set(t.id, t);
  const el = document.getElementById("task-"+t.id);
  if(el){ el.outerHTML = renderTask(t); }
  else {
    const list = document.getElementById("taskList");
    if(list.firstElementChild && list.firstElementChild.style.textAlign==="center")
      list.innerHTML="";
    list.insertAdjacentHTML("afterbegin", renderTask(t));
  }
  updateCounters();
}

function updateCounters(){
  const arr = [...tasks.values()];
  const q=arr.filter(t=>t.status==="queued").length;
  const r=arr.filter(t=>t.status==="running").length;
  const d=arr.filter(t=>t.status==="done").length;
  const f=arr.filter(t=>t.status==="failed").length;
  ["sq","sr","sd","sf"].forEach((id,i)=>{
    document.getElementById(id).textContent=[q,r,d,f][i];
  });
  ["hq","hr","hd","hf"].forEach((id,i)=>{
    document.getElementById(id).textContent=[q,r,d,f][i];
  });
}

function showImg(url){
  document.getElementById("imgModalSrc").src=url;
  document.getElementById("imgModal").classList.add("on");
}

function connectSSE(){
  if(evtSrc){ evtSrc.close(); }
  evtSrc = new EventSource("/api/image/stream");
  evtSrc.addEventListener("snapshot", e=>{
    const snap = JSON.parse(e.data);
    tasks.clear();
    document.getElementById("taskList").innerHTML="";
    snap.forEach(t=>upsertTask(t));
  });
  evtSrc.addEventListener("task_queued",  e=>upsertTask(JSON.parse(e.data)));
  evtSrc.addEventListener("task_update",  e=>upsertTask(JSON.parse(e.data)));
  evtSrc.addEventListener("queue_size",   e=>{}); // handled via counters
  evtSrc.onerror = ()=>{ setTimeout(connectSSE, 3000); };
}

async function submitTask(prompt, mode, chat_id){
  prompt   = prompt   || document.getElementById("prompt").value.trim();
  mode     = mode     || document.getElementById("mode").value;
  chat_id  = chat_id  || parseInt(document.getElementById("chat_id").value||"0")||0;
  if(!prompt){ toast("Nhập prompt trước",false); return; }
  const btn = document.getElementById("submitBtn");
  btn.disabled=true;
  try{
    const r = await fetch("/api/image/generate",{
      method:"POST",
      headers:{"Content-Type":"application/json","X-API-Key":_apiKey},
      body:JSON.stringify({prompt,mode,chat_id}),
    });
    const d = await r.json();
    if(d.success){ toast(`✅ Task ${d.task_id} queued (q=${d.queue})`); }
    else toast(d.detail||"Error",false);
  }catch(e){ toast("Request failed",false); }
  finally{ btn.disabled=false; }
}

async function submitBatch(){
  const prompt = document.getElementById("prompt").value.trim();
  if(!prompt){ toast("Nhập prompt trước",false); return; }
  const mode    = document.getElementById("mode").value;
  const chat_id = parseInt(document.getElementById("chat_id").value||"0")||0;
  for(let i=0;i<5;i++){
    await submitTask(prompt, mode, chat_id);
    await new Promise(r=>setTimeout(r,120));
  }
}

initQuick();
connectSSE();
</script>
</body>
</html>
"""

# =====================================================
# LIFESPAN — start background worker
# =====================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("=" * 50)
    log.info("       ABYSS DASHBOARD + AUTO CHECK-IN + IMAGE GEN")
    log.info("=" * 50)
    log.info(f"Dashboard:  /")
    log.info(f"Worker:     {CHECKIN_SCHEDULE}")
    log.info(f"Creator:    {_creator_state['schedule']} "
             f"({'on' if _creator_state['enabled'] else 'off'})")
    log.info(f"ImageGen:   workers={TG_WORKERS}  min_credit={TG_MIN_CREDIT}")
    log.info(f"Telegram:   polling (token ...{TG_TOKEN[-8:]})")
    log.info(f"Storage:    {STORAGE}")
    log.info("=" * 50)

    # Khởi tạo account cache ngay
    _img_refresh_accounts()

    # Start background tasks
    task         = asyncio.create_task(checkin_worker())
    creator_task = asyncio.create_task(creator_worker())

    # Image worker pool + Telegram polling (threads)
    threading.Thread(target=_img_worker_loop,  daemon=True, name="ImgWorker").start()
    threading.Thread(target=_tg_poll_loop,     daemon=True, name="TgPoller").start()
    # Refresh account cache định kỳ
    def _acc_refresh_loop():
        while True:
            time.sleep(_IMG_ACC_TTL)
            try:
                _img_refresh_accounts()
            except Exception:
                pass
    threading.Thread(target=_acc_refresh_loop, daemon=True, name="AccRefresh").start()

    try:
        yield
    finally:
        for t in (task, creator_task):
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
        log.info("[WORKER] Stopped.")

app = FastAPI(title="Abyss API", version="3.0.0", lifespan=lifespan)

# =====================================================
# PAGES
# =====================================================

@app.get("/", response_class=HTMLResponse)
def index():
    return HTMLResponse(DASHBOARD_HTML)

@app.get("/dashboard", response_class=HTMLResponse)
def dashboard_page():
    return HTMLResponse(DASHBOARD_HTML)

@app.get("/image", response_class=HTMLResponse)
def image_page():
    return HTMLResponse(IMAGEGEN_HTML)

# =====================================================
# DASHBOARD DATA API
# =====================================================

@app.get("/api/dashboard/accounts")
def dashboard_accounts(
    q:         str = Query(default="", max_length=200),
    page:      int = Query(default=1,  ge=1),
    page_size: int = Query(default=20, ge=1, le=500),
):
    all_accounts = get_all_accounts()
    # ID = số thứ tự trong danh sách đầy đủ (chỉ để hiển thị, không lưu vào json)
    indexed = list(enumerate(all_accounts, start=1))

    if q:
        qf      = q.strip().casefold().lstrip("#")
        indexed = [
            (i, a) for i, a in indexed
            if qf in str(a.get("email", "")).casefold() or qf == str(i)
        ]

    matched  = len(indexed)
    pages    = max(1, (matched + page_size - 1) // page_size)
    start    = (page - 1) * page_size
    selected = indexed[start:start + page_size]

    return {
        "success":       True,
        "total":         len(all_accounts),
        "matched":       matched,
        "total_credit":  total_credit(all_accounts),
        "checked_today": sum(1 for a in all_accounts if _checked_today(a)),
        "page":          page,
        "page_size":     page_size,
        "pages":         pages,
        "accounts":      [dashboard_account(i, a) for i, a in selected],
    }

# =====================================================
# WORKER STATUS & CONTROL
# =====================================================

@app.get("/api/worker/status")
def worker_status():
    return {
        "running":      _worker_state["running"],
        "last_run":     _worker_state["last_run"],
        "next_run":     _worker_state["next_run"],
        "total_runs":   _worker_state["total_runs"],
        "schedule":     _worker_state["schedule"],
        "last_summary": _worker_state["last_summary"],
    }


@app.post("/api/worker/run")
async def worker_run_now(x_api_key: str = Header(default="")):
    """Kích hoạt check-in ngay lập tức (chạy background)."""
    verify_api_key(x_api_key)
    _spawn(_run_checkin_now())
    return {"success": True, "message": "Check-in triggered in background"}


async def _run_checkin_now() -> None:
    accounts = get_all_accounts()
    valid    = [a for a in accounts if a.get("jwt") and len(a.get("jwt", "")) > 20]
    log.info(f"[WORKER] Manual trigger — {len(valid)} account(s)")
    for acc in valid:
        await _checkin_one(acc)
        await asyncio.sleep(1.5)
    _worker_state["last_run"] = datetime.now(timezone.utc).isoformat()
    log.info("[WORKER] Manual run complete.")


@app.post("/api/worker/checkin/{email}")
async def worker_checkin_one(email: str, x_api_key: str = Header(default="")):
    """Check-in một account cụ thể ngay lập tức."""
    verify_api_key(x_api_key)
    acc = _find_account_by_email(email)
    if not acc:
        raise HTTPException(status_code=404, detail=f"Account not found: {email}")
    res = await _checkin_one(acc)
    return {
        "success": res.get("status") in ("success", "already_checked"),
        "email":   email,
        "status":  res.get("status"),
        "credit":  res.get("credit_after") or res.get("credit_before"),
        "bonus":   res.get("bonus"),
        "error":   res.get("error"),
    }

# =====================================================
# ACCOUNT CREATOR  — status & control
# =====================================================

class CreatorConfig(BaseModel):
    enabled:          bool | None  = None
    interval_minutes: float | None = Field(default=None, ge=1, le=10080)


@app.get("/api/creator/status")
def creator_status():
    return {
        **_creator_state,
        "busy":           _creator_busy,
        "total_accounts": len(get_all_accounts()),
    }


@app.post("/api/creator/run")
async def creator_run_now(x_api_key: str = Header(default="")):
    """Tạo ngay 1 account (chạy nền)."""
    verify_api_key(x_api_key)
    if _creator_busy:
        raise HTTPException(status_code=409, detail="Đang tạo account khác, thử lại sau")
    _spawn(_create_and_store(manual=True))
    return {"success": True, "message": "Đang tạo account ở nền"}


@app.post("/api/creator/config")
async def creator_set_config(body: CreatorConfig, x_api_key: str = Header(default="")):
    """Bật/tắt tạo tự động và đổi số phút giữa 2 lần tạo."""
    verify_api_key(x_api_key)
    if body.interval_minutes is not None:
        _creator_state["interval_minutes"] = float(body.interval_minutes)
        _creator_state["schedule"] = f"1 account / {int(body.interval_minutes)} min"
        if _creator_state["next_run"]:
            _creator_state["next_run"] = (
                datetime.now(timezone.utc)
                + timedelta(minutes=float(body.interval_minutes))
            ).isoformat()
    if body.enabled is not None:
        _creator_state["enabled"] = bool(body.enabled)
    log.info(f"[CREATOR] {'Bật' if _creator_state['enabled'] else 'Tắt'} "
             f"tự động — {_creator_state['schedule']}")
    return {"success": True, **_creator_state, "busy": _creator_busy}


# =====================================================
# STANDARD ABYSS API
# =====================================================

@app.get("/health")
def health():
    return {
        "server":    APP_NAME,
        "status":    "online",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "worker":    _worker_state["running"],
    }


@app.get("/api/connection")
def connection(x_api_key: str = Header(default="")):
    verify_api_key(x_api_key)
    return {
        "connected":   True,
        "server":      APP_NAME,
        "endpoint":    "/api/accounts",
        "method":      "POST",
        "auth":        "X-API-Key",
        "encryption":  "Fernet",
        "worker":      CHECKIN_SCHEDULE,
    }


@app.post("/api/accounts")
def receive_accounts(batch: AccountBatch, x_api_key: str = Header(default="")):
    verify_api_key(x_api_key)
    valid = [acc for acc in batch.accounts if acc.jwt and len(acc.jwt.strip()) > 20]
    if not valid:
        raise HTTPException(status_code=422, detail="No accounts with valid JWT")

    accounts = [acc.model_dump() for acc in valid]
    save_encrypted({
        "received_at": datetime.now(timezone.utc).isoformat(),
        "accounts":    accounts,
    })
    log.info(f"[API] Received {len(accounts)} account(s)")
    return {
        "success":        True,
        "received":       len(accounts),
        "skipped":        len(batch.accounts) - len(valid),
        "total_accounts": len(get_all_accounts()),
    }


@app.get("/api/stats")
def stats(x_api_key: str = Header(default="")):
    verify_api_key(x_api_key)
    accounts = get_all_accounts()
    return {
        "server":         APP_NAME,
        "status":         "online",
        "total_records":  len(read_records()),
        "total_accounts": len(accounts),
        "total_credit":   total_credit(accounts),
        "worker":         _worker_state,
    }


@app.post("/api/accounts/jwt")
async def add_jwt(body: JWTAdd, x_api_key: str = Header(default="")):
    """Thêm account mới (hoặc cập nhật JWT nếu email đã có). Email tự đọc từ JWT nếu không truyền."""
    verify_api_key(x_api_key)
    jwt = _clean_jwt(body.jwt)
    if len(jwt) < 21:
        raise HTTPException(status_code=422, detail="JWT quá ngắn")

    email = (body.email or "").strip() or (_decode_email_from_jwt(jwt) or "").strip()
    if "@" not in email:
        raise HTTPException(status_code=422, detail="Không đọc được email từ JWT, hãy nhập email")

    now      = datetime.now(timezone.utc)
    existing = _find_account_by_email(email)
    created  = existing is None
    acc = dict(existing) if existing else {
        "email":        email,
        "password":     "",
        "created":      now.strftime("%Y-%m-%d"),
        "last_credit":  None,
        "last_checkin": None,
        "checkin_ok":   None,
    }
    acc["jwt"]        = jwt
    acc["updated_at"] = now.isoformat()

    if not save_updated_account(acc):
        raise HTTPException(status_code=500, detail="Failed to save")

    log.info(f"[API] {'Added' if created else 'Updated JWT for'} {email}")
    _spawn(_checkin_one(acc))      # lấy credit + check-in ngay, không đợi mốc kế tiếp
    return {"success": True, "email": email, "created": created}


@app.get("/api/accounts/{email}/jwt")
def get_jwt(email: str, x_api_key: str = Header(default="")):
    verify_api_key(x_api_key)
    acc = _find_account_by_email(email)
    if not acc:
        raise HTTPException(status_code=404, detail=f"Account not found: {email}")
    jwt = acc.get("jwt", "")
    if not jwt or len(jwt) < 21:
        raise HTTPException(status_code=404, detail="No valid JWT stored")
    return {"success": True, "email": acc.get("email"), "jwt": jwt}


@app.put("/api/accounts/{email}/jwt")
def update_jwt(email: str, body: JWTUpdate, x_api_key: str = Header(default="")):
    verify_api_key(x_api_key)
    acc = _find_account_by_email(email)
    if not acc:
        raise HTTPException(status_code=404, detail=f"Account not found: {email}")
    updated = dict(acc)
    updated["jwt"]        = body.jwt.strip()
    updated["updated_at"] = datetime.now(timezone.utc).isoformat()
    if not save_updated_account(updated):
        raise HTTPException(status_code=500, detail="Failed to save")
    return {"success": True, "email": updated.get("email"), "message": "JWT updated"}


@app.get("/api/records")
def records(x_api_key: str = Header(default="")):
    verify_api_key(x_api_key)
    safe_records = []
    for record in read_records():
        safe_records.append({
            "received_at": record.get("received_at"),
            "accounts":    [safe_account(a) for a in record.get("accounts", [])],
        })
    return {"success": True, "total": len(safe_records), "records": safe_records}


# =====================================================
# EXPORT — giải mã toàn bộ, trả về đầy đủ JWT + email
# =====================================================

EXPORT_SECRET = os.getenv("ABYSS_EXPORT_KEY", "abyss")

_EXPORT_LIMITER: dict = {}   # ip -> (count, window_start)
_EXPORT_WINDOW   = 60        # giây
_EXPORT_MAX_REQ  = 10        # tối đa 10 request / 60s mỗi IP


def _export_rate_ok(client_ip: str) -> bool:
    now   = time.time()
    entry = _EXPORT_LIMITER.get(client_ip)
    if entry is None or now - entry[1] > _EXPORT_WINDOW:
        _EXPORT_LIMITER[client_ip] = (1, now)
        return True
    count, start = entry
    if count >= _EXPORT_MAX_REQ:
        return False
    _EXPORT_LIMITER[client_ip] = (count + 1, start)
    return True


def _export_verify(export_key: str, client_ip: str = "?") -> None:
    """Kiểm tra key export (hằng số thời gian) + rate limit."""
    if not hmac.compare_digest(export_key.strip(), EXPORT_SECRET):
        raise HTTPException(status_code=401, detail="Invalid export key")
    if not _export_rate_ok(client_ip):
        raise HTTPException(status_code=429, detail="Rate limit exceeded — thử lại sau 60s")


def _full_account(acc: dict) -> dict:
    """Trả về toàn bộ field (kể cả JWT và password), chuẩn hoá kiểu dữ liệu."""
    jwt = str(acc.get("jwt") or "").strip()
    return {
        "email":        str(acc.get("email") or "").strip(),
        "password":     str(acc.get("password") or "").strip(),
        "jwt":          jwt,
        "jwt_len":      len(jwt),
        "created":      acc.get("created"),
        "last_credit":  acc.get("last_credit"),
        "last_checkin": acc.get("last_checkin"),
        "checkin_ok":   acc.get("checkin_ok"),
    }


@app.get("/api/export/accounts")
def export_accounts(
    key:       str = Query(default=""),
    page:      int = Query(default=1,   ge=1),
    page_size: int = Query(default=100, ge=1, le=500),
    min_credit: int = Query(default=0,  ge=0),
    sort:      str = Query(default="credit_asc"),   # credit_asc | credit_desc | email
):
    """
    Giải mã storage, trả về accounts đầy đủ (JWT + email + password).

    Query params:
      key         — export secret (mặc định: abyss)
      page        — trang (default 1)
      page_size   — số account mỗi trang (max 500)
      min_credit  — chỉ trả account có last_credit >= giá trị này (0 = tất cả)
      sort        — credit_asc | credit_desc | email

    Ví dụ:
      GET /api/export/accounts?key=abyss
      GET /api/export/accounts?key=abyss&min_credit=2&sort=credit_asc
      GET /api/export/accounts?key=abyss&min_credit=50&page=1&page_size=200
    """
    _export_verify(key)

    all_accs = get_all_accounts()

    # Lọc min_credit
    if min_credit > 0:
        all_accs = [
            a for a in all_accs
            if isinstance(a.get("last_credit"), (int, float))
            and a["last_credit"] >= min_credit
        ]

    # Sắp xếp
    def _cr(a):
        v = a.get("last_credit")
        return v if isinstance(v, (int, float)) else -1

    if sort == "credit_desc":
        all_accs = sorted(all_accs, key=_cr, reverse=True)
    elif sort == "email":
        all_accs = sorted(all_accs, key=lambda a: str(a.get("email", "")).lower())
    else:   # credit_asc (mặc định — phù hợp cho bot chọn acc thấp nhất trước)
        all_accs = sorted(all_accs, key=_cr)

    total  = len(all_accs)
    pages  = max(1, (total + page_size - 1) // page_size)
    start  = (page - 1) * page_size
    chunk  = all_accs[start:start + page_size]

    return {
        "success":    True,
        "total":      total,
        "page":       page,
        "pages":      pages,
        "page_size":  page_size,
        "min_credit": min_credit,
        "sort":       sort,
        "accounts":   [_full_account(a) for a in chunk],
    }


@app.get("/api/export/accounts/{email}")
def export_one_account(email: str, key: str = Query(default="")):
    """
    Lấy 1 account cụ thể (kể cả JWT, password).
    GET /api/export/accounts/name@example.com?key=abyss
    """
    _export_verify(key)
    acc = _find_account_by_email(email)
    if not acc:
        raise HTTPException(status_code=404, detail=f"Account not found: {email}")
    return {"success": True, **_full_account(acc)}


@app.get("/api/export/jwts")
def export_jwts_only(
    key:        str = Query(default=""),
    min_credit: int = Query(default=0, ge=0),
):
    """
    Trả về danh sách JWT thuần (mảng string), tối ưu cho bot kéo về 1 lần.
    GET /api/export/jwts?key=abyss&min_credit=2
    """
    _export_verify(key)
    all_accs = get_all_accounts()

    if min_credit > 0:
        all_accs = [
            a for a in all_accs
            if isinstance(a.get("last_credit"), (int, float))
            and a["last_credit"] >= min_credit
        ]

    # Sắp xếp credit thấp nhất trước (bot chọn acc rẻ nhất)
    def _cr(a):
        v = a.get("last_credit")
        return v if isinstance(v, (int, float)) else -1

    all_accs = sorted(all_accs, key=_cr)

    jwts = [
        {"email": a.get("email", ""), "jwt": a.get("jwt", ""), "credit": a.get("last_credit")}
        for a in all_accs
        if a.get("jwt") and len(str(a.get("jwt", ""))) > 20
    ]
    return {"success": True, "total": len(jwts), "min_credit": min_credit, "accounts": jwts}


# =====================================================
# IMAGE GEN — Telegram bot + task queue + worker pool
# =====================================================

TG_TOKEN      = os.getenv("TG_TOKEN", "8829237678:AAFQH9bItnDBE5gzUz2zqspD0TycTjGYFLY")
TG_MODEL_T2I  = os.getenv("TG_MODEL_T2I", "hunyuan_t2i_30")
TG_MODEL_I2I  = os.getenv("TG_MODEL_I2I", "hunyuan_i2i_30")
TG_MIN_CREDIT = int(os.getenv("TG_MIN_CREDIT", "2"))
TG_WORKERS    = int(os.getenv("TG_WORKERS", "4"))   # số task chạy song song
IMG_DIR       = DATA_DIR / "generated"
IMG_DIR.mkdir(exist_ok=True)

AK_POLL_INTERVAL = 8
AK_POLL_TIMEOUT  = 900

# ── Allkey HTTP (copy cùng pattern với bot.py, không import) ──────────────

_AK_BASE_HEADERS = {
    "Accept":       "application/json",
    "Content-Type": "application/json",
    "Origin":       "https://allkey.ai",
    "Referer":      "https://allkey.ai/create",
    "User-Agent":   (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
}


def _ak_hdrs(jwt: str) -> dict:
    return {**_AK_BASE_HEADERS, "Authorization": f"Bearer {jwt}"}


def _ak_req(jwt: str, method: str, path: str,
            payload=None, timeout: int = 60, _retry: int = 0):
    url  = path if path.startswith("http") else f"https://api.allkey.ai/api{path}"
    hdrs = _ak_hdrs(jwt)
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
    req  = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return r.status, json.loads(raw)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        if e.code in (403, 429) and _retry < 4:
            time.sleep(5 * (2 ** _retry))
            return _ak_req(jwt, method, path, payload, timeout, _retry + 1)
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"raw": raw}
    except urllib.error.URLError as e:
        raise RuntimeError(f"Network error: {e.reason}")


def _ak_data(status: int, resp):
    if status != 200:
        raise RuntimeError(f"HTTP {status}: {str(resp)[:200]}")
    if isinstance(resp, dict) and resp.get("code") not in (200, None):
        raise RuntimeError(f"API {resp.get('code')}: {resp.get('message')}")
    return resp.get("data") if isinstance(resp, dict) else resp


def _ak_submit(jwt: str, model_id: str, params: dict) -> dict:
    s, r = _ak_req(jwt, "POST", "/generate", {"modelId": model_id, "params": params}, 90)
    return _ak_data(s, r)


def _ak_tasks_page(jwt: str, page: int = 1, page_size: int = 50) -> list:
    q = urllib.parse.urlencode({"page": page, "pageSize": page_size})
    s, r = _ak_req(jwt, "GET", f"/tasks?{q}", timeout=15)
    try:
        d = _ak_data(s, r)
        if isinstance(d, dict):
            return d.get("list") or d.get("tasks") or []
        return d or []
    except Exception:
        return []


def _ak_find_task(jwt: str, task_id: str, pages: int = 3):
    for page in range(1, pages + 1):
        try:
            tasks = _ak_tasks_page(jwt, page=page)
            for t in tasks:
                if t.get("taskId") == task_id or t.get("uuid") == task_id:
                    return t
            if not tasks:
                break
        except Exception:
            pass
        time.sleep(0.4)
    return None


def _ak_wait(jwt: str, task_id: str, on_status=None) -> dict:
    deadline = time.time() + AK_POLL_TIMEOUT
    while time.time() < deadline:
        time.sleep(AK_POLL_INTERVAL)
        try:
            task = _ak_find_task(jwt, task_id)
        except Exception:
            continue
        if not task:
            continue
        status = (task.get("status") or "").lower()
        if on_status:
            on_status(status)
        if status == "success":
            url = (task.get("resultUrl") or task.get("watermarkUrl")
                   or task.get("result_url") or task.get("output_url"))
            if not url:
                raise RuntimeError(f"No resultUrl: {str(task)[:200]}")
            task["resultUrl"] = url
            return task
        if status in ("failed", "fail", "error", "cancelled"):
            raise RuntimeError(task.get("errorMessage") or task.get("error") or status)
    raise RuntimeError(f"Timeout {AK_POLL_TIMEOUT}s")


def _ak_upload(jwt: str, file_path: str) -> str:
    CR, LF = b"\r", b"\n"
    SEP = CR + LF
    boundary = "----AllKeyB" + str(int(time.time() * 1000))
    fname = os.path.basename(file_path)
    with open(file_path, "rb") as f:
        content = f.read()
    body  = b""
    body += b"--" + boundary.encode() + SEP
    body += (f'Content-Disposition: form-data; name="file"; filename="{fname}"').encode() + SEP
    body += b"Content-Type: application/octet-stream" + SEP + SEP
    body += content
    body += SEP + b"--" + boundary.encode() + b"--" + SEP
    hdrs = {k: v for k, v in _ak_hdrs(jwt).items() if k.lower() != "content-type"}
    hdrs["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    req = urllib.request.Request(
        "https://api.allkey.ai/api/upload", data=body, headers=hdrs, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Upload {e.code}: {e.read().decode()[:200]}")
    result = d.get("data") if isinstance(d, dict) else d
    key = result.get("key") if isinstance(result, dict) else None
    if not key:
        raise RuntimeError(f"No key from upload: {d}")
    return key


def _ak_download_url(url: str, out_path: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": _AK_BASE_HEADERS["User-Agent"]})
    with urllib.request.urlopen(req, timeout=300) as r:
        data = r.read()
    with open(out_path, "wb") as f:
        f.write(data)
    return out_path


# ── Account picker (credit >= TG_MIN_CREDIT, lowest first) ───────────────

_img_acc_cache: list = []
_img_acc_lock         = threading.Lock()
_img_acc_last_refresh = 0.0
_IMG_ACC_TTL          = 180   # giây


def _img_refresh_accounts() -> None:
    global _img_acc_cache, _img_acc_last_refresh
    accs = get_all_accounts()
    with _img_acc_lock:
        _img_acc_cache       = accs
        _img_acc_last_refresh = time.time()


def _img_pick_account():
    """Check credit song song, lấy acc thấp nhất >= TG_MIN_CREDIT."""
    if time.time() - _img_acc_last_refresh > _IMG_ACC_TTL:
        threading.Thread(target=_img_refresh_accounts, daemon=True).start()

    with _img_acc_lock:
        candidates = list(_img_acc_cache)

    if not candidates:
        _img_refresh_accounts()
        with _img_acc_lock:
            candidates = list(_img_acc_cache)

    def _chk(acc):
        jwt = acc.get("jwt", "")
        if not jwt or len(jwt) < 21:
            return None, acc
        try:
            s, r = _ak_req(jwt, "GET", "/user/credits", timeout=8)
            d    = _ak_data(s, r)
            cr   = int(d["credits"]) if isinstance(d, dict) else None
        except Exception:
            cr = acc.get("last_credit")
        return cr, acc

    eligible = []
    with ThreadPoolExecutor(max_workers=min(10, max(1, len(candidates)))) as ex:
        for cr, acc in ex.map(_chk, candidates):
            if cr is not None and cr >= TG_MIN_CREDIT:
                eligible.append((cr, acc))

    if not eligible:
        return None
    eligible.sort(key=lambda x: x[0])
    return eligible[0][1]


# ── Task queue & state ────────────────────────────────────────────────────

class ImgTask:
    __slots__ = ("id", "chat_id", "prompt", "mode", "input_path",
                 "status", "result_path", "result_url", "error",
                 "created_at", "done_at", "ak_status")

    def __init__(self, chat_id: int, prompt: str,
                 mode: str = "t2i", input_path: str = ""):
        self.id          = str(_uuid_mod.uuid4())[:8]
        self.chat_id     = chat_id
        self.prompt      = prompt
        self.mode        = mode           # "t2i" | "i2i"
        self.input_path  = input_path
        self.status      = "queued"       # queued|running|done|failed
        self.result_path = ""
        self.result_url  = ""
        self.error       = ""
        self.created_at  = time.time()
        self.done_at     = 0.0
        self.ak_status   = ""

    def to_dict(self) -> dict:
        return {
            "id":         self.id,
            "chat_id":    self.chat_id,
            "prompt":     self.prompt[:120],
            "mode":       self.mode,
            "status":     self.status,
            "ak_status":  self.ak_status,
            "error":      self.error[:200] if self.error else "",
            "result_url": self.result_url,
            "created_at": self.created_at,
            "done_at":    self.done_at,
            "elapsed":    round((self.done_at or time.time()) - self.created_at, 1),
        }


_img_queue:    _queue_mod.Queue = _queue_mod.Queue()
_img_tasks:    dict             = {}   # id -> ImgTask
_img_tasks_lk: threading.Lock  = threading.Lock()
_sse_clients:  list             = []   # list of asyncio.Queue for SSE
_sse_lock:     threading.Lock   = threading.Lock()

MAX_HISTORY = 200   # giữ tối đa N task trong memory


def _sse_push(event: str, data: dict) -> None:
    """Gửi SSE event tới tất cả client đang subscribe."""
    msg = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
    with _sse_lock:
        dead = []
        for q in _sse_clients:
            try:
                q.put_nowait(msg)
            except Exception:
                dead.append(q)
        for q in dead:
            _sse_clients.remove(q)


def _task_update(task: ImgTask, status: str,
                 ak_status: str = "", error: str = "",
                 result_path: str = "", result_url: str = "") -> None:
    task.status = status
    if ak_status:
        task.ak_status = ak_status
    if error:
        task.error = error
    if result_path:
        task.result_path = result_path
    if result_url:
        task.result_url = result_url
    if status in ("done", "failed"):
        task.done_at = time.time()
    _sse_push("task_update", task.to_dict())
    log.info(f"[IMG] Task {task.id} [{task.mode}] -> {status}"
             + (f" ak={ak_status}" if ak_status else "")
             + (f" err={error[:60]}" if error else ""))


# ── Worker thread ─────────────────────────────────────────────────────────

def _run_img_task(task: ImgTask) -> None:
    _task_update(task, "running")
    acc = _img_pick_account()
    if acc is None:
        _task_update(task, "failed", error="No account with enough credit")
        _tg_send_error(task, "No account with credit >= " + str(TG_MIN_CREDIT))
        return

    jwt   = acc["jwt"]
    email = acc.get("email", "")

    def _on_status(s):
        _task_update(task, "running", ak_status=s)

    try:
        if task.mode == "t2i":
            stub    = _ak_submit(jwt, TG_MODEL_T2I,
                                 {"prompt": task.prompt,
                                  "aspect_ratio": "1:1", "resolution": "1K"})
            task_id = stub.get("taskId") or stub.get("uuid")
            if not task_id:
                raise RuntimeError(f"No taskId: {stub}")
            result  = _ak_wait(jwt, task_id, on_status=_on_status)
        else:
            key     = _ak_upload(jwt, task.input_path)
            stub    = _ak_submit(jwt, TG_MODEL_I2I,
                                 {"prompt": task.prompt, "images": [key],
                                  "aspect_ratio": "1:1"})
            task_id = stub.get("taskId") or stub.get("uuid")
            if not task_id:
                raise RuntimeError(f"No taskId: {stub}")
            result  = _ak_wait(jwt, task_id, on_status=_on_status)

        url      = result["resultUrl"]
        ext      = ".png"
        out_path = str(IMG_DIR / f"{task.mode}_{task.id}{ext}")
        _ak_download_url(url, out_path)

        _task_update(task, "done", result_path=out_path, result_url=url)

        # Cập nhật credit
        try:
            s2, r2 = _ak_req(jwt, "GET", "/user/credits", timeout=8)
            d2     = _ak_data(s2, r2)
            new_cr = int(d2["credits"]) if isinstance(d2, dict) else None
            if new_cr is not None and email:
                acc["last_credit"] = new_cr
                # Lưu vào storage
                updated = dict(acc)
                updated["last_credit"] = new_cr
                save_updated_account(updated)
        except Exception:
            pass

        # Gửi ảnh về Telegram
        _tg_send_result(task, out_path)

    except Exception as e:
        _task_update(task, "failed", error=str(e))
        _tg_send_error(task, str(e))
    finally:
        # Dọn ảnh input tạm
        if task.input_path and os.path.exists(task.input_path):
            try:
                os.unlink(task.input_path)
            except Exception:
                pass


def _img_worker_loop() -> None:
    log.info(f"[IMG] Worker started (pool={TG_WORKERS})")
    with ThreadPoolExecutor(max_workers=TG_WORKERS) as pool:
        while True:
            try:
                task = _img_queue.get(timeout=5)
                pool.submit(_run_img_task, task)
            except _queue_mod.Empty:
                continue
            except Exception as e:
                log.error(f"[IMG] Worker loop error: {e}")


def _img_enqueue(task: ImgTask) -> None:
    with _img_tasks_lk:
        _img_tasks[task.id] = task
        # Trim history
        if len(_img_tasks) > MAX_HISTORY:
            oldest = sorted(_img_tasks.values(), key=lambda t: t.created_at)
            for old in oldest[:len(_img_tasks) - MAX_HISTORY]:
                del _img_tasks[old.id]
    _img_queue.put(task)
    _sse_push("task_queued", task.to_dict())
    log.info(f"[IMG] Queued task {task.id} [{task.mode}] q={_img_queue.qsize()}")


# ── Telegram send helpers (sync, chạy từ thread) ──────────────────────────

def _tg_api(method: str, **kwargs) -> dict:
    url  = f"https://api.telegram.org/bot{TG_TOKEN}/{method}"
    body = json.dumps(kwargs, ensure_ascii=False).encode()
    req  = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": "application/json",
                 "User-Agent": _AK_BASE_HEADERS["User-Agent"]},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        log.warning(f"[TG-SEND] {method}: {e}")
        return {}


def _tg_send_result(task: ImgTask, img_path: str) -> None:
    if not task.chat_id:
        return
    caption = (
        f"\u2705 <b>Model:</b> <code>"
        f"{'t2i' if task.mode=='t2i' else 'i2i'}</code>\n"
        f"<b>Prompt:</b> {task.prompt[:300]}"
    )
    # sendPhoto via multipart
    boundary = "----TGBound" + str(int(time.time() * 1000))
    CR, LF = b"\r", b"\n"
    SEP = CR + LF

    def _field(name: str, value: str) -> bytes:
        b  = b"--" + boundary.encode() + SEP
        b += f'Content-Disposition: form-data; name="{name}"'.encode() + SEP + SEP
        b += value.encode() + SEP
        return b

    with open(img_path, "rb") as f:
        img_data = f.read()

    body  = _field("chat_id",    str(task.chat_id))
    body += _field("caption",    caption)
    body += _field("parse_mode", "HTML")
    body += b"--" + boundary.encode() + SEP
    body += b'Content-Disposition: form-data; name="photo"; filename="result.png"' + SEP
    body += b"Content-Type: image/png" + SEP + SEP
    body += img_data
    body += SEP + b"--" + boundary.encode() + b"--" + SEP

    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto"
    req = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                 "User-Agent": _AK_BASE_HEADERS["User-Agent"]},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            resp = json.loads(r.read().decode())
            if not resp.get("ok"):
                log.warning(f"[TG-SEND] sendPhoto failed: {resp}")
            else:
                log.info(f"[TG-SEND] Photo sent to {task.chat_id}")
    except Exception as e:
        log.warning(f"[TG-SEND] sendPhoto error: {e}")


def _tg_send_error(task: ImgTask, error: str) -> None:
    if not task.chat_id:
        return
    _tg_api("sendMessage",
             chat_id=task.chat_id,
             text=f"\u274c Task {task.id} failed: {error[:300]}",
             parse_mode="HTML")


def _tg_send_ack(chat_id: int, task: ImgTask) -> None:
    _tg_api("sendMessage",
             chat_id=chat_id,
             text=(f"\u23f3 Task <code>{task.id}</code> queued "
                   f"[{task.mode}] — queue: {_img_queue.qsize()}"),
             parse_mode="HTML")


# ── Telegram polling ──────────────────────────────────────────────────────

_tg_offset = 0


def _tg_poll_loop() -> None:
    global _tg_offset
    log.info("[TG-POLL] Telegram polling started")
    while True:
        try:
            resp = _tg_api("getUpdates",
                           offset=_tg_offset, timeout=30, limit=100,
                           allowed_updates=["message"])
            updates = resp.get("result") or []
            for upd in updates:
                _tg_offset = upd["update_id"] + 1
                threading.Thread(
                    target=_tg_handle_update,
                    args=(upd,), daemon=True).start()
        except Exception as e:
            log.warning(f"[TG-POLL] error: {e}")
            time.sleep(5)


# temp storage cho ảnh đang chờ prompt (i2i)
_tg_pending_photo: dict = {}   # chat_id -> (file_id, timestamp)
_tg_pending_lock = threading.Lock()
_TG_PHOTO_TTL    = 120   # giây


def _tg_handle_update(upd: dict) -> None:
    msg = upd.get("message") or {}
    if not msg:
        return

    chat_id = msg.get("chat", {}).get("id")
    text    = (msg.get("text") or msg.get("caption") or "").strip()
    photos  = msg.get("photo")

    # Xóa pending photo hết hạn
    with _tg_pending_lock:
        now = time.time()
        expired = [cid for cid, (_, ts) in _tg_pending_photo.items()
                   if now - ts > _TG_PHOTO_TTL]
        for cid in expired:
            del _tg_pending_photo[cid]

    if text in ("/start", "/help"):
        _tg_api("sendMessage", chat_id=chat_id,
                text=("\U0001f916 <b>Image Bot</b>\n\n"
                      "\u2022 G\u1eedi <b>text</b> \u2192 t\u1ea1o \u1ea3nh\n"
                      "\u2022 G\u1eedi <b>\u1ea3nh + caption</b> \u2192 image-to-image\n\n"
                      f"Model: <code>{TG_MODEL_T2I}</code> / <code>{TG_MODEL_I2I}</code>\n"
                      f"Min credit: <b>{TG_MIN_CREDIT}</b>"),
                parse_mode="HTML")
        return

    if text == "/queue":
        with _img_tasks_lk:
            tasks = sorted(_img_tasks.values(), key=lambda t: t.created_at, reverse=True)[:10]
        lines = ["\U0001f4cb <b>Recent tasks:</b>"]
        for t in tasks:
            icon = {"queued": "\u23f3", "running": "\u26a1", "done": "\u2705",
                    "failed": "\u274c"}.get(t.status, "?")
            lines.append(f"{icon} <code>{t.id}</code> [{t.mode}] {t.status}"
                         + (f" — {t.ak_status}" if t.ak_status else ""))
        _tg_api("sendMessage", chat_id=chat_id,
                text="\n".join(lines), parse_mode="HTML")
        return

    # Ảnh + caption -> i2i ngay
    if photos and text:
        file_id = photos[-1]["file_id"]
        # Tải ảnh
        try:
            fi_resp = _tg_api("getFile", file_id=file_id)
            fp      = fi_resp.get("result", {}).get("file_path", "")
            img_url = f"https://api.telegram.org/file/bot{TG_TOKEN}/{fp}"
            req     = urllib.request.Request(img_url,
                          headers={"User-Agent": _AK_BASE_HEADERS["User-Agent"]})
            with urllib.request.urlopen(req, timeout=60) as r:
                img_data = r.read()
            tmp = str(IMG_DIR / f"input_{chat_id}_{int(time.time()*1000)}.jpg")
            with open(tmp, "wb") as f:
                f.write(img_data)
            task = ImgTask(chat_id, text, mode="i2i", input_path=tmp)
            _img_enqueue(task)
            _tg_send_ack(chat_id, task)
        except Exception as e:
            _tg_api("sendMessage", chat_id=chat_id,
                    text=f"\u274c Download error: {e}")
        return

    # Ảnh không có caption -> lưu pending
    if photos and not text:
        file_id = photos[-1]["file_id"]
        with _tg_pending_lock:
            _tg_pending_photo[chat_id] = (file_id, time.time())
        _tg_api("sendMessage", chat_id=chat_id,
                text="\U0001f4f8 \u1ea2nh \u0111\u00e3 nh\u1eadn. G\u1eedi prompt (caption) ngay b\u00e2y gi\u1edd.")
        return

    # Text -> kiểm tra pending photo trước
    if text:
        with _tg_pending_lock:
            pending = _tg_pending_photo.pop(chat_id, None)

        if pending:
            file_id, _ = pending
            try:
                fi_resp  = _tg_api("getFile", file_id=file_id)
                fp       = fi_resp.get("result", {}).get("file_path", "")
                img_url  = f"https://api.telegram.org/file/bot{TG_TOKEN}/{fp}"
                req      = urllib.request.Request(img_url,
                               headers={"User-Agent": _AK_BASE_HEADERS["User-Agent"]})
                with urllib.request.urlopen(req, timeout=60) as r:
                    img_data = r.read()
                tmp = str(IMG_DIR / f"input_{chat_id}_{int(time.time()*1000)}.jpg")
                with open(tmp, "wb") as f:
                    f.write(img_data)
                task = ImgTask(chat_id, text, mode="i2i", input_path=tmp)
            except Exception as e:
                _tg_api("sendMessage", chat_id=chat_id,
                        text=f"\u274c Download error: {e}")
                return
        else:
            task = ImgTask(chat_id, text, mode="t2i")

        _img_enqueue(task)
        _tg_send_ack(chat_id, task)


# ── API endpoints: Image Gen ──────────────────────────────────────────────

class ImgRequest(BaseModel):
    prompt:     str = Field(min_length=1, max_length=2000)
    mode:       str = Field(default="t2i")   # t2i | i2i
    chat_id:    int = Field(default=0)


@app.post("/api/image/generate")
async def api_image_generate(body: ImgRequest, x_api_key: str = Header(default="")):
    """Submit image task từ dashboard hoặc API."""
    verify_api_key(x_api_key)
    if body.mode not in ("t2i", "i2i"):
        raise HTTPException(400, "mode must be t2i or i2i")
    task = ImgTask(body.chat_id, body.prompt, mode=body.mode)
    _img_enqueue(task)
    return {"success": True, "task_id": task.id, "queue": _img_queue.qsize()}


@app.get("/api/image/tasks")
def api_image_tasks(limit: int = Query(default=50, le=200),
                    x_api_key: str = Header(default="")):
    verify_api_key(x_api_key)
    with _img_tasks_lk:
        tasks = sorted(_img_tasks.values(), key=lambda t: t.created_at, reverse=True)[:limit]
    return {
        "success":   True,
        "queue":     _img_queue.qsize(),
        "running":   sum(1 for t in tasks if t.status == "running"),
        "tasks":     [t.to_dict() for t in tasks],
    }


@app.get("/api/image/tasks/{task_id}")
def api_image_task_one(task_id: str, x_api_key: str = Header(default="")):
    verify_api_key(x_api_key)
    with _img_tasks_lk:
        task = _img_tasks.get(task_id)
    if not task:
        raise HTTPException(404, f"Task not found: {task_id}")
    return task.to_dict()


@app.get("/api/image/stream")
async def api_image_stream(request: Request):
    """SSE stream — push realtime updates tới dashboard."""
    q: asyncio.Queue = asyncio.Queue(maxsize=200)
    with _sse_lock:
        _sse_clients.append(q)

    async def event_gen():
        # Gửi snapshot hiện tại ngay khi connect
        with _img_tasks_lk:
            snap = sorted(_img_tasks.values(),
                          key=lambda t: t.created_at, reverse=True)[:50]
        yield f"event: snapshot\ndata: {json.dumps([t.to_dict() for t in snap])}\n\n"
        yield f"event: queue_size\ndata: {json.dumps({'q': _img_queue.qsize()})}\n\n"

        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=25)
                    yield msg
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            with _sse_lock:
                try:
                    _sse_clients.remove(q)
                except ValueError:
                    pass

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control":               "no-cache",
            "X-Accel-Buffering":           "no",
            "Access-Control-Allow-Origin": "*",
        },
    )


