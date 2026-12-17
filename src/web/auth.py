"""Lightweight, zero-dependency session authentication for Trading Desk Web."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

SESSION_COOKIE_NAME = "td_session"
PBKDF2_ITERATIONS = 260_000
DEFAULT_AUTH_CONFIG_PATH = Path("data/auth_config.json")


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


class WebAuthManager:
    """Manages login verification, signed HttpOnly session cookies, and brute-force throttling."""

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

    def _get_effective_state(self) -> dict[str, Any]:
        file_cfg = self._read_file_config()
        env_user = (os.getenv("WEB_AUTH_USER") or "haihoang").strip() or "haihoang"
        env_pwd_hash = (os.getenv("WEB_AUTH_PASSWORD_HASH") or "").strip()
        env_pwd_plain = (os.getenv("WEB_AUTH_PASSWORD") or "").strip()
        env_secret = (os.getenv("WEB_AUTH_SECRET") or "").strip()

        username = str(file_cfg.get("username") or env_user).strip() or "haihoang"
        password_hash = str(file_cfg.get("password_hash") or env_pwd_hash).strip()

        if not password_hash and env_pwd_plain:
            if self._cached_env_hash and self._cached_env_hash[0] == env_pwd_plain:
                password_hash = self._cached_env_hash[1]
            else:
                # Deterministic salt derived from secret+username so restarts keep valid sessions
                salt_src = f"{env_secret or self._fallback_secret}:{username}".encode("utf-8")
                salt_hex = hashlib.sha256(salt_src).hexdigest()[:32]
                password_hash = hash_password(env_pwd_plain, salt_hex=salt_hex)
                self._cached_env_hash = (env_pwd_plain, password_hash)

        enabled_flag = file_cfg.get("enabled")
        if enabled_flag is False:
            enabled = False
        else:
            enabled = bool(password_hash)

        secret = str(file_cfg.get("secret") or env_secret or "").strip()
        if not secret:
            secret = hashlib.sha256(f"{password_hash}:{self._fallback_secret}".encode("utf-8")).hexdigest()

        session_days = int(os.getenv("WEB_AUTH_SESSION_DAYS") or "30")
        return {
            "enabled": enabled,
            "username": username,
            "password_hash": password_hash,
            "secret": secret,
            "session_days": max(1, min(90, session_days)),
        }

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

    def create_session_token(self, username: str, remember: bool = True) -> tuple[str, int]:
        st = self._get_effective_state()
        ttl_sec = st["session_days"] * 86400 if remember else 12 * 3600
        exp = int(time.time()) + ttl_sec
        payload = {
            "u": username,
            "exp": exp,
            "fp": self._password_fingerprint(st["password_hash"]),
        }
        payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        sig = self._sign(payload_b64, st["secret"])
        return f"{payload_b64}.{sig}", ttl_sec

    def verify_session_token(self, token: str | None) -> str | None:
        st = self._get_effective_state()
        if not st["enabled"]:
            return st["username"]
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
            if payload.get("u") != st["username"]:
                return None
            if not hmac.compare_digest(
                str(payload.get("fp") or ""),
                self._password_fingerprint(st["password_hash"]),
            ):
                return None
            return str(payload["u"])
        except Exception:
            return None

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

    def authenticate(self, username: str, password: str, client_ip: str = "local") -> tuple[bool, str]:
        limited, retry_after = self.is_rate_limited(client_ip)
        if limited:
            return False, f"Đăng nhập sai quá nhiều lần. Vui lòng thử lại sau {retry_after} giây."

        st = self._get_effective_state()
        if not st["enabled"]:
            return True, st["username"]

        user_ok = hmac.compare_digest(str(username or "").strip(), st["username"])
        pwd_ok = verify_password(str(password or ""), st["password_hash"])
        if user_ok and pwd_ok:
            self.clear_failures(client_ip)
            return True, st["username"]

        self.record_failure(client_ip)
        return False, "Sai tên đăng nhập hoặc mật khẩu."

    def change_password(
        self,
        current_password: str,
        new_password: str,
        new_username: str | None = None,
    ) -> tuple[bool, str]:
        st = self._get_effective_state()
        if st["enabled"] and not verify_password(str(current_password or ""), st["password_hash"]):
            return False, "Mật khẩu hiện tại không chính xác."
        clean_new = str(new_password or "")
        if len(clean_new) < 6:
            return False, "Mật khẩu mới phải có ít nhất 6 ký tự."
        target_user = str(new_username or st["username"]).strip() or st["username"]
        if len(target_user) < 2 or len(target_user) > 40:
            return False, "Tên đăng nhập phải từ 2 đến 40 ký tự."

        new_hash = hash_password(clean_new)
        file_cfg = self._read_file_config()
        secret = str(file_cfg.get("secret") or os.getenv("WEB_AUTH_SECRET") or secrets.token_hex(32))
        payload = {
            "enabled": True,
            "username": target_user,
            "password_hash": new_hash,
            "secret": secret,
            "updated_at": int(time.time()),
        }
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.config_path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp_path.replace(self.config_path)
        try:
            os.chmod(self.config_path, 0o600)
        except Exception:
            pass
        return True, target_user
