"""Security helpers: password hashing, secret encryption, CSRF tokens, rate limiting."""
from __future__ import annotations

import hmac
import secrets
import threading
import time
from collections import defaultdict, deque

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from cryptography.fernet import Fernet, InvalidToken

from app.config import get_settings

# --------------------------------------------------------------------------- passwords
_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def password_needs_rehash(password_hash: str) -> bool:
    try:
        return _hasher.check_needs_rehash(password_hash)
    except InvalidHashError:
        return True


def validate_password_strength(password: str) -> str | None:
    """Return an error message or None when acceptable."""
    if len(password) < 8:
        return "Password minimal 8 karakter."
    if password.isdigit() or password.isalpha():
        return "Password harus kombinasi huruf dan angka/simbol."
    return None


# --------------------------------------------------------------------------- encryption
_fernet: Fernet | None = None


def _get_fernet() -> Fernet:
    global _fernet
    if _fernet is None:
        _fernet = Fernet(get_settings().encryption_key.encode())
    return _fernet


def reset_crypto() -> None:
    global _fernet
    _fernet = None


def encrypt_secret(plain: str | None) -> str | None:
    if plain is None or plain == "":
        return None
    return _get_fernet().encrypt(plain.encode()).decode()


def decrypt_secret(token: str | None) -> str | None:
    if not token:
        return None
    try:
        return _get_fernet().decrypt(token.encode()).decode()
    except InvalidToken as exc:
        raise ValueError("Gagal mendekripsi secret: APP_ENCRYPTION_KEY tidak cocok") from exc


def mask_secret(value: str | None, visible: int = 2) -> str:
    if not value:
        return ""
    if len(value) <= visible:
        return "*" * len(value)
    return value[:visible] + "*" * (len(value) - visible)


# --------------------------------------------------------------------------- CSRF
CSRF_SESSION_KEY = "csrf_token"


def get_or_create_csrf_token(session: dict) -> str:
    token = session.get(CSRF_SESSION_KEY)
    if not token:
        token = secrets.token_urlsafe(32)
        session[CSRF_SESSION_KEY] = token
    return token


def csrf_tokens_match(expected: str | None, provided: str | None) -> bool:
    if not expected or not provided:
        return False
    return hmac.compare_digest(expected, provided)


# --------------------------------------------------------------------------- rate limiting
class RateLimiter:
    """Simple in-memory sliding-window limiter (per process)."""

    def __init__(self, max_attempts: int, window_seconds: int) -> None:
        self.max_attempts = max_attempts
        self.window = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> deque[float]:
        q = self._hits[key]
        while q and now - q[0] > self.window:
            q.popleft()
        return q

    def is_blocked(self, key: str) -> bool:
        with self._lock:
            return len(self._prune(key, time.monotonic())) >= self.max_attempts

    def hit(self, key: str) -> None:
        with self._lock:
            now = time.monotonic()
            self._prune(key, now).append(now)

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)

    def retry_after(self, key: str) -> int:
        with self._lock:
            q = self._prune(key, time.monotonic())
            if not q:
                return 0
            return max(1, int(self.window - (time.monotonic() - q[0])))


_login_limiter: RateLimiter | None = None


def get_login_limiter() -> RateLimiter:
    global _login_limiter
    if _login_limiter is None:
        s = get_settings()
        _login_limiter = RateLimiter(s.login_max_attempts, s.login_window_seconds)
    return _login_limiter
