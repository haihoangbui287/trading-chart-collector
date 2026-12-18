"""Lightweight, zero-dependency multi-user session authentication for Trading Desk Web."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

SESSION_COOKIE_NAME = "td_session"
PBKDF2_ITERATIONS = 260_000
DEFAULT_AUTH_CONFIG_PATH = Path("data/auth_config.json")
VALID_ROLES = frozenset({"admin", "viewer"})
VALID_STATUSES = frozenset({"approved", "pending"})
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{2,40}$")
TELEGRAM_CHAT_ID_RE = re.compile(r"^-?\d{5,20}$")
MAX_PENDING_REGISTRATIONS = 50


def hash_password(password: str, salt_hex: str | None = None, iterations: int = PBKDF2_ITERATIONS) -> str:
    """Hash a plaintext password with PBKDF2-HMAC-SHA256."""
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a PBKDF2-SHA256 hash using constant-time compare."""
    try:
        parts = str(stored_hash or "").split("$")
        if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
            return False
        iterations = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected = bytes.fromhex(parts[3])
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


def _validate_username(username: str) -> tuple[bool, str]:
    clean = str(username or "").strip()
    if len(clean) < 2 or len(clean) > 40:
        return False, "Tên đăng nhập phải từ 2 đến 40 ký tự."
    if not USERNAME_RE.match(clean):
        return False, "Tên đăng nhập chỉ dùng chữ cái, số và ký tự . _ -"
    return True, clean


def _validate_telegram_chat_id(chat_id: str | None) -> tuple[bool, str]:
    clean = str(chat_id or "").strip()
    if not clean:
        return True, ""
    if not TELEGRAM_CHAT_ID_RE.match(clean):
        return False, "Telegram Chat ID không hợp lệ (chỉ gồm chữ số, ví dụ lấy bằng lệnh /id trên bot)."
    return True, clean


def _public_user_dict(u: dict[str, Any]) -> dict[str, Any]:
    return {
        "username": u["username"],
        "role": u["role"],
        "status": u.get("status", "approved"),
        "note": u.get("note", ""),
        "active": bool(u.get("active", True)),
        "is_primary": bool(u.get("is_primary", False)),
        "telegram_chat_id": str(u.get("telegram_chat_id") or ""),
        "telegram_enabled": bool(u.get("telegram_enabled", False)),
        "created_at": int(u.get("created_at") or 0),
        "updated_at": int(u.get("updated_at") or 0),
    }


class WebAuthManager:
    """Manages multi-user login, self-registration approval queue, RBAC roles, and Telegram subscriber routing."""

    def __init__(
        self,
        config_path: Path | None = None,
        max_attempts: int = 8,
        window_sec: int = 300,
    ) -> None:
        self.config_path = config_path or DEFAULT_AUTH_CONFIG_PATH
        self.max_attempts = max_attempts
        self.window_sec = window_sec
        self._lock = threading.Lock()
        self._failed_attempts: dict[str, deque[float]] = {}
        self._reg_attempts: dict[str, deque[float]] = {}
        self._fallback_secret = secrets.token_hex(32)
        self._cached_env_hash: tuple[str, str] | None = None

    def _read_file_config(self) -> dict[str, Any]:
        if not self.config_path.exists():
            return {}
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_file_config(self, payload: dict[str, Any]) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.config_path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp_path.replace(self.config_path)
        try:
            os.chmod(self.config_path, 0o600)
        except Exception:
            pass

    def _get_effective_state(self) -> dict[str, Any]:
        file_cfg = self._read_file_config()
        env_user = (os.getenv("WEB_AUTH_USER") or "haihoang").strip() or "haihoang"
        env_pwd_hash = (os.getenv("WEB_AUTH_PASSWORD_HASH") or "").strip()
        env_pwd_plain = (os.getenv("WEB_AUTH_PASSWORD") or "").strip()
        env_secret = (os.getenv("WEB_AUTH_SECRET") or "").strip()

        primary_username = str(file_cfg.get("username") or env_user).strip() or "haihoang"
        primary_hash = str(file_cfg.get("password_hash") or env_pwd_hash).strip()

        if not primary_hash and env_pwd_plain:
            if self._cached_env_hash and self._cached_env_hash[0] == env_pwd_plain:
                primary_hash = self._cached_env_hash[1]
            else:
                salt_src = f"{env_secret or self._fallback_secret}:{primary_username}".encode("utf-8")
                salt_hex = hashlib.sha256(salt_src).hexdigest()[:32]
                primary_hash = hash_password(env_pwd_plain, salt_hex=salt_hex)
                self._cached_env_hash = (env_pwd_plain, primary_hash)

        users_by_lower: dict[str, dict[str, Any]] = {}
        if primary_hash:
            owner_tg = str(file_cfg.get("telegram_chat_id") or os.getenv("TELEGRAM_CHAT_ID") or "").strip()
            users_by_lower[primary_username.lower()] = {
                "username": primary_username,
                "password_hash": primary_hash,
                "role": "admin",
                "status": "approved",
                "note": "Chủ sở hữu (Admin chính)",
                "active": True,
                "is_primary": True,
                "telegram_chat_id": owner_tg,
                "telegram_enabled": bool(owner_tg),
                "created_at": int(file_cfg.get("created_at") or file_cfg.get("updated_at") or 0),
                "updated_at": int(file_cfg.get("updated_at") or 0),
            }

        raw_users = file_cfg.get("users")
        if isinstance(raw_users, list):
            for item in raw_users:
                if not isinstance(item, dict):
                    continue
                u = str(item.get("username") or "").strip()
                ph = str(item.get("password_hash") or "").strip()
                if not u or not ph:
                    continue
                role = str(item.get("role") or "viewer").strip().lower()
                if role not in VALID_ROLES:
                    role = "viewer"
                status = str(item.get("status") or "approved").strip().lower()
                if status not in VALID_STATUSES:
                    status = "approved"
                tg_id = str(item.get("telegram_chat_id") or "").strip()
                tg_en = bool(item.get("telegram_enabled", bool(tg_id))) and bool(tg_id)
                key = u.lower()
                if key == primary_username.lower() and key in users_by_lower:
                    users_by_lower[key]["note"] = str(item.get("note") or users_by_lower[key]["note"])
                    continue
                users_by_lower[key] = {
                    "username": u,
                    "password_hash": ph,
                    "role": role,
                    "status": status,
                    "note": str(item.get("note") or "").strip()[:120],
                    "active": bool(item.get("active", status == "approved")),
                    "is_primary": False,
                    "telegram_chat_id": tg_id,
                    "telegram_enabled": tg_en,
                    "created_at": int(item.get("created_at") or 0),
                    "updated_at": int(item.get("updated_at") or 0),
                }

        enabled_flag = file_cfg.get("enabled")
        if enabled_flag is False:
            enabled = False
        else:
            enabled = bool(users_by_lower)

        secret = str(file_cfg.get("secret") or env_secret or "").strip()
        if not secret:
            secret = hashlib.sha256(f"{primary_hash}:{self._fallback_secret}".encode("utf-8")).hexdigest()

        session_days = int(os.getenv("WEB_AUTH_SESSION_DAYS") or "30")
        return {
            "enabled": enabled,
            "username": primary_username,
            "password_hash": primary_hash,
            "users": users_by_lower,
            "secret": secret,
            "session_days": max(1, min(90, session_days)),
        }

    def _persist_state(self, st: dict[str, Any], users_map: dict[str, dict[str, Any]]) -> None:
        primary_key = st["username"].lower()
        primary = users_map.get(primary_key)
        if not primary:
            primary = next(
                (u for u in users_map.values() if u.get("role") == "admin" and u.get("active") and u.get("status") == "approved"),
                None,
            )
        if not primary:
            raise ValueError("Không thể lưu cấu hình khi không còn tài khoản quản trị.")

        file_cfg = self._read_file_config()
        secret = str(file_cfg.get("secret") or os.getenv("WEB_AUTH_SECRET") or st.get("secret") or secrets.token_hex(32))
        now = int(time.time())
        extra_users = [
            {
                "username": u["username"],
                "password_hash": u["password_hash"],
                "role": u["role"],
                "status": u.get("status", "approved"),
                "note": u.get("note", ""),
                "active": bool(u.get("active", True)),
                "telegram_chat_id": str(u.get("telegram_chat_id") or ""),
                "telegram_enabled": bool(u.get("telegram_enabled", False)) and bool(u.get("telegram_chat_id")),
                "created_at": int(u.get("created_at") or now),
                "updated_at": int(u.get("updated_at") or now),
            }
            for k, u in users_map.items()
            if k != primary["username"].lower()
        ]
        payload = {
            "enabled": True,
            "username": primary["username"],
            "password_hash": primary["password_hash"],
            "secret": secret,
            "updated_at": now,
            "users": extra_users,
        }
        self._write_file_config(payload)

    @property
    def is_enabled(self) -> bool:
        return bool(self._get_effective_state()["enabled"])

    @property
    def username(self) -> str:
        return str(self._get_effective_state()["username"])

    def _password_fingerprint(self, password_hash: str) -> str:
        return hashlib.sha256(password_hash.encode("utf-8")).hexdigest()[:16]

    def _sign(self, payload_b64: str, secret: str) -> str:
        sig = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
        return _b64url_encode(sig)

    def get_user_info(self, username: str) -> dict[str, Any] | None:
        st = self._get_effective_state()
        u = st["users"].get(str(username or "").strip().lower())
        return _public_user_dict(u) if u else None

    def list_users(self) -> list[dict[str, Any]]:
        st = self._get_effective_state()
        items = [_public_user_dict(u) for u in st["users"].values()]
        # Pending first so admins see new approval requests immediately, then primary admin, then others
        items.sort(
            key=lambda x: (
                0 if x["status"] == "pending" else 1,
                0 if x["is_primary"] else 1,
                0 if x["role"] == "admin" else 1,
                x["username"].lower(),
            )
        )
        return items

    def list_pending_users(self) -> list[dict[str, Any]]:
        return [u for u in self.list_users() if u.get("status") == "pending"]

    def get_approved_telegram_chat_ids(self, exclude_chat_id: str | None = None) -> list[str]:
        """Return all unique Telegram Chat IDs of approved, active, Telegram-enabled users."""
        st = self._get_effective_state()
        ex = str(exclude_chat_id or "").strip()
        seen: set[str] = set()
        result: list[str] = []
        for u in st["users"].values():
            if u.get("is_primary"):
                continue
            if u.get("status", "approved") != "approved" or not u.get("active", True):
                continue
            if not u.get("telegram_enabled", False):
                continue
            cid = str(u.get("telegram_chat_id") or "").strip()
            if not cid or cid == ex or cid in seen:
                continue
            seen.add(cid)
            result.append(cid)
        return result

    def get_user_by_telegram_chat_id(self, chat_id: str) -> dict[str, Any] | None:
        cid = str(chat_id or "").strip()
        if not cid:
            return None
        st = self._get_effective_state()
        for u in st["users"].values():
            if u.get("is_primary"):
                continue
            if u.get("status", "approved") != "approved" or not u.get("active", True):
                continue
            if str(u.get("telegram_chat_id") or "").strip() == cid:
                return _public_user_dict(u)
        return None

    def create_session_token(self, username: str, remember: bool = True) -> tuple[str, int]:
        st = self._get_effective_state()
        u = st["users"].get(str(username or "").strip().lower())
        pwd_hash = u["password_hash"] if u else st["password_hash"]
        canonical_user = u["username"] if u else username
        ttl_sec = st["session_days"] * 86400 if remember else 12 * 3600
        exp = int(time.time()) + ttl_sec
        payload = {
            "u": canonical_user,
            "exp": exp,
            "fp": self._password_fingerprint(pwd_hash),
        }
        payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        sig = self._sign(payload_b64, st["secret"])
        return f"{payload_b64}.{sig}", ttl_sec

    def verify_session(self, token: str | None) -> dict[str, Any] | None:
        """Verify session cookie and return {'username', 'role', 'is_primary'} or None."""
        st = self._get_effective_state()
        if not st["enabled"]:
            return {"username": st["username"], "role": "admin", "is_primary": True}
        if not token or "." not in token:
            return None
        try:
            payload_b64, sig = token.split(".", 1)
            expected_sig = self._sign(payload_b64, st["secret"])
            if not hmac.compare_digest(sig, expected_sig):
                return None
            payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
            if not isinstance(payload, dict):
                return None
            if int(payload.get("exp", 0)) < int(time.time()):
                return None
            uname = str(payload.get("u") or "").strip()
            u = st["users"].get(uname.lower())
            if not u or u.get("status", "approved") != "approved" or not u.get("active", True):
                return None
            if not hmac.compare_digest(uname, u["username"]):
                return None
            if not hmac.compare_digest(
                str(payload.get("fp") or ""),
                self._password_fingerprint(u["password_hash"]),
            ):
                return None
            return {
                "username": u["username"],
                "role": u["role"],
                "is_primary": bool(u.get("is_primary", False)),
            }
        except Exception:
            return None

    def verify_session_token(self, token: str | None) -> str | None:
        info = self.verify_session(token)
        return str(info["username"]) if info else None

    def is_rate_limited(self, client_ip: str) -> tuple[bool, int]:
        now = time.time()
        with self._lock:
            dq = self._failed_attempts.get(client_ip)
            if not dq:
                return False, 0
            while dq and now - dq[0] > self.window_sec:
                dq.popleft()
            if len(dq) >= self.max_attempts:
                retry_after = max(1, int(self.window_sec - (now - dq[0])))
                return True, retry_after
            return False, 0

    def record_failure(self, client_ip: str) -> None:
        now = time.time()
        with self._lock:
            dq = self._failed_attempts.setdefault(client_ip, deque())
            while dq and now - dq[0] > self.window_sec:
                dq.popleft()
            dq.append(now)

    def clear_failures(self, client_ip: str) -> None:
        with self._lock:
            self._failed_attempts.pop(client_ip, None)

    def _is_reg_rate_limited_locked(self, client_ip: str) -> tuple[bool, int]:
        now = time.time()
        dq = self._reg_attempts.get(client_ip)
        if not dq:
            return False, 0
        while dq and now - dq[0] > 600:
            dq.popleft()
        if len(dq) >= 5:
            return True, max(1, int(600 - (now - dq[0])))
        return False, 0

    def authenticate(self, username: str, password: str, client_ip: str = "local") -> tuple[bool, str]:
        limited, retry_after = self.is_rate_limited(client_ip)
        if limited:
            return False, f"Đăng nhập sai quá nhiều lần. Vui lòng thử lại sau {retry_after} giây."

        st = self._get_effective_state()
        if not st["enabled"]:
            return True, st["username"]

        clean_u = str(username or "").strip()
        user_rec = st["users"].get(clean_u.lower())
        if user_rec:
            if verify_password(str(password or ""), user_rec["password_hash"]):
                if user_rec.get("status") == "pending":
                    return False, "Tài khoản của bạn đã đăng ký và đang chờ quản trị viên phê duyệt."
                if not user_rec.get("active", True):
                    return False, "Tài khoản này đã bị tạm khóa bởi quản trị viên."
                self.clear_failures(client_ip)
                return True, user_rec["username"]

        self.record_failure(client_ip)
        return False, "Sai tên đăng nhập hoặc mật khẩu."

    def register_user(
        self,
        username: str,
        password: str,
        *,
        note: str = "",
        telegram_chat_id: str = "",
        client_ip: str = "local",
    ) -> tuple[bool, Any]:
        """Public self-registration: creates a pending account awaiting admin approval."""
        with self._lock:
            limited, retry_after = self._is_reg_rate_limited_locked(client_ip)
            if limited:
                return False, f"Bạn gửi yêu cầu đăng ký quá nhanh. Vui lòng thử lại sau {retry_after} giây."

            ok_u, clean_u = _validate_username(username)
            if not ok_u:
                return False, clean_u
            clean_pwd = str(password or "")
            if len(clean_pwd) < 6:
                return False, "Mật khẩu phải có ít nhất 6 ký tự."
            ok_tg, clean_tg = _validate_telegram_chat_id(telegram_chat_id)
            if not ok_tg:
                return False, clean_tg

            st = self._get_effective_state()
            users = dict(st["users"])
            if not users:
                return False, "Hệ thống chưa kích hoạt chế độ tài khoản."
            if clean_u.lower() in users:
                return False, f"Tên đăng nhập '{clean_u}' đã tồn tại. Vui lòng chọn tên khác."

            pending_cnt = sum(1 for u in users.values() if u.get("status") == "pending")
            if pending_cnt >= MAX_PENDING_REGISTRATIONS:
                return False, "Danh sách chờ duyệt hiện đã đầy. Vui lòng liên hệ quản trị viên."

            now = int(time.time())
            rec = {
                "username": clean_u,
                "password_hash": hash_password(clean_pwd),
                "role": "viewer",
                "status": "pending",
                "note": str(note or "").strip()[:120],
                "active": False,
                "is_primary": False,
                "telegram_chat_id": clean_tg,
                "telegram_enabled": bool(clean_tg),
                "created_at": now,
                "updated_at": now,
            }
            users[clean_u.lower()] = rec
            self._persist_state(st, users)
            dq = self._reg_attempts.setdefault(client_ip, deque())
            dq.append(time.time())
            return True, _public_user_dict(rec)

    def approve_user(
        self,
        username: str,
        *,
        role: str = "viewer",
        telegram_enabled: bool | None = None,
    ) -> tuple[bool, Any]:
        """Approve a pending user and activate their login + optional Telegram notifications."""
        with self._lock:
            clean_role = str(role or "viewer").strip().lower()
            if clean_role not in VALID_ROLES:
                return False, "Vai trò chỉ hỗ trợ 'viewer' hoặc 'admin'."
            st = self._get_effective_state()
            users = dict(st["users"])
            key = str(username or "").strip().lower()
            target = users.get(key)
            if not target:
                return False, f"Không tìm thấy tài khoản '{username}'."
            if target.get("is_primary"):
                return True, _public_user_dict(target)

            updated = dict(target)
            updated["status"] = "approved"
            updated["active"] = True
            updated["role"] = clean_role
            if telegram_enabled is not None:
                updated["telegram_enabled"] = bool(telegram_enabled) and bool(updated.get("telegram_chat_id"))
            else:
                updated["telegram_enabled"] = bool(updated.get("telegram_chat_id"))
            updated["updated_at"] = int(time.time())
            users[key] = updated
            self._persist_state(st, users)
            return True, _public_user_dict(updated)

    def reject_user(self, username: str) -> tuple[bool, Any]:
        """Reject and remove a pending registration."""
        with self._lock:
            st = self._get_effective_state()
            users = dict(st["users"])
            key = str(username or "").strip().lower()
            target = users.get(key)
            if not target:
                return False, f"Không tìm thấy yêu cầu đăng ký '{username}'."
            if target.get("is_primary") or target.get("status") != "pending":
                return False, "Chỉ có thể từ chối các tài khoản đang ở trạng thái chờ duyệt."
            info = _public_user_dict(target)
            del users[key]
            self._persist_state(st, users)
            return True, info

    def create_user(
        self,
        username: str,
        password: str,
        role: str = "viewer",
        note: str = "",
        telegram_chat_id: str = "",
        telegram_enabled: bool | None = None,
    ) -> tuple[bool, Any]:
        with self._lock:
            ok_u, clean_u = _validate_username(username)
            if not ok_u:
                return False, clean_u
            clean_pwd = str(password or "")
            if len(clean_pwd) < 6:
                return False, "Mật khẩu phải có ít nhất 6 ký tự."
            clean_role = str(role or "viewer").strip().lower()
            if clean_role not in VALID_ROLES:
                return False, "Vai trò chỉ hỗ trợ 'viewer' (chỉ xem) hoặc 'admin' (quản trị)."
            ok_tg, clean_tg = _validate_telegram_chat_id(telegram_chat_id)
            if not ok_tg:
                return False, clean_tg

            st = self._get_effective_state()
            users = dict(st["users"])
            if not users:
                return False, "Chưa kích hoạt tài khoản quản trị chính."
            if clean_u.lower() in users:
                return False, f"Tên đăng nhập '{clean_u}' đã tồn tại."

            now = int(time.time())
            tg_en = bool(clean_tg) if telegram_enabled is None else (bool(telegram_enabled) and bool(clean_tg))
            rec = {
                "username": clean_u,
                "password_hash": hash_password(clean_pwd),
                "role": clean_role,
                "status": "approved",
                "note": str(note or "").strip()[:120],
                "active": True,
                "is_primary": False,
                "telegram_chat_id": clean_tg,
                "telegram_enabled": tg_en,
                "created_at": now,
                "updated_at": now,
            }
            users[clean_u.lower()] = rec
            self._persist_state(st, users)
            return True, _public_user_dict(rec)

    def update_user(
        self,
        username: str,
        *,
        password: str | None = None,
        role: str | None = None,
        active: bool | None = None,
        note: str | None = None,
        telegram_chat_id: str | None = None,
        telegram_enabled: bool | None = None,
    ) -> tuple[bool, Any]:
        with self._lock:
            st = self._get_effective_state()
            users = dict(st["users"])
            key = str(username or "").strip().lower()
            target = users.get(key)
            if not target:
                return False, f"Không tìm thấy tài khoản '{username}'."

            updated = dict(target)
            if target.get("is_primary"):
                if role is not None and str(role).strip().lower() != "admin":
                    return False, "Không thể hạ quyền tài khoản quản trị chính."
                if active is False:
                    return False, "Không thể khóa tài khoản quản trị chính."

            if role is not None:
                clean_role = str(role).strip().lower()
                if clean_role not in VALID_ROLES:
                    return False, "Vai trò không hợp lệ."
                updated["role"] = clean_role
            if active is not None:
                updated["active"] = bool(active)
                if active and updated.get("status") == "pending":
                    updated["status"] = "approved"
            if note is not None:
                updated["note"] = str(note).strip()[:120]
            if telegram_chat_id is not None:
                ok_tg, clean_tg = _validate_telegram_chat_id(telegram_chat_id)
                if not ok_tg:
                    return False, clean_tg
                updated["telegram_chat_id"] = clean_tg
                if clean_tg and telegram_enabled is None:
                    updated["telegram_enabled"] = True
                elif not clean_tg:
                    updated["telegram_enabled"] = False
            if telegram_enabled is not None:
                updated["telegram_enabled"] = bool(telegram_enabled) and bool(updated.get("telegram_chat_id"))
            if password is not None and password != "":
                if len(password) < 6:
                    return False, "Mật khẩu mới phải có ít nhất 6 ký tự."
                updated["password_hash"] = hash_password(password)

            users[key] = updated
            active_admins = [
                u for u in users.values()
                if u.get("role") == "admin" and u.get("active", True) and u.get("status", "approved") == "approved"
            ]
            if not active_admins:
                return False, "Hệ thống phải còn ít nhất 1 tài khoản quản trị đang hoạt động."

            updated["updated_at"] = int(time.time())
            users[key] = updated
            self._persist_state(st, users)
            return True, _public_user_dict(updated)

    def delete_user(self, username: str) -> tuple[bool, str]:
        with self._lock:
            st = self._get_effective_state()
            users = dict(st["users"])
            key = str(username or "").strip().lower()
            target = users.get(key)
            if not target:
                return False, f"Không tìm thấy tài khoản '{username}'."
            if target.get("is_primary"):
                return False, "Không thể xóa tài khoản quản trị chính."
            del users[key]
            active_admins = [
                u for u in users.values()
                if u.get("role") == "admin" and u.get("active", True) and u.get("status", "approved") == "approved"
            ]
            if not active_admins:
                return False, "Hệ thống phải còn ít nhất 1 tài khoản quản trị đang hoạt động."
            self._persist_state(st, users)
            return True, f"Đã xóa tài khoản '{target['username']}'."

    def change_password(
        self,
        current_password: str,
        new_password: str,
        new_username: str | None = None,
        actor_username: str | None = None,
    ) -> tuple[bool, str]:
        with self._lock:
            st = self._get_effective_state()
            users = dict(st["users"])
            clean_new = str(new_password or "")
            if len(clean_new) < 6:
                return False, "Mật khẩu mới phải có ít nhất 6 ký tự."

            actor_key = str(actor_username or st["username"]).strip().lower()
            target = users.get(actor_key)

            if not target and not st["enabled"]:
                ok_u, target_user = _validate_username(new_username or st["username"])
                if not ok_u:
                    return False, target_user
                now = int(time.time())
                users[target_user.lower()] = {
                    "username": target_user,
                    "password_hash": hash_password(clean_new),
                    "role": "admin",
                    "status": "approved",
                    "note": "Chủ sở hữu (Admin chính)",
                    "active": True,
                    "is_primary": True,
                    "telegram_chat_id": "",
                    "telegram_enabled": False,
                    "created_at": now,
                    "updated_at": now,
                }
                st["username"] = target_user
                self._persist_state(st, users)
                return True, target_user

            if not target:
                return False, "Không tìm thấy tài khoản đang đăng nhập."
            if st["enabled"] and not verify_password(str(current_password or ""), target["password_hash"]):
                return False, "Mật khẩu hiện tại không chính xác."

            requested_user = str(new_username or target["username"]).strip() or target["username"]
            ok_u, clean_target_u = _validate_username(requested_user)
            if not ok_u:
                return False, clean_target_u

            if (not target.get("is_primary")) and clean_target_u.lower() != target["username"].lower():
                return False, "Chỉ quản trị viên chính mới được đổi tên đăng nhập."
            if clean_target_u.lower() != actor_key and clean_target_u.lower() in users:
                return False, f"Tên đăng nhập '{clean_target_u}' đã được dùng bởi tài khoản khác."

            now = int(time.time())
            updated = dict(target)
            updated["username"] = clean_target_u
            updated["password_hash"] = hash_password(clean_new)
            updated["updated_at"] = now
            del users[actor_key]
            users[clean_target_u.lower()] = updated
            if updated.get("is_primary"):
                st["username"] = clean_target_u
            self._persist_state(st, users)
            return True, clean_target_u
