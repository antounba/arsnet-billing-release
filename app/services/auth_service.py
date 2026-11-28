"""Authentication service (password, PIN login, remember-me sessions)."""
from __future__ import annotations

import time

from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import User
from app.security import hash_password, password_needs_rehash, validate_password_strength, verify_password
from app.services.audit_service import audit
from app.utils.timeutil import now

# Dummy hash for constant-time behaviour when the username does not exist
_DUMMY_HASH = hash_password("dummy-password-for-timing-1")
REMEMBER_MAX_AGE = 30 * 86400  # 30 days


def authenticate(db: Session, username: str, password: str) -> User | None:
    user = db.scalar(select(User).where(func.lower(User.username) == username.strip().lower()))
    if user is None:
        verify_password(password, _DUMMY_HASH)
        return None
    if not verify_password(password, user.password_hash) or not user.is_active:
        return None
    if password_needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
    user.last_login_at = now()
    db.commit()
    return user


def authenticate_pin(db: Session, username: str, pin: str) -> User | None:
    clean_pin = (pin or "").strip()
    user = db.scalar(select(User).where(func.lower(User.username) == username.strip().lower()))
    if user is None or not user.pin_hash or not clean_pin.isdigit() or not (4 <= len(clean_pin) <= 6):
        verify_password(clean_pin or "000000", _DUMMY_HASH)
        return None
    if not verify_password(clean_pin, user.pin_hash) or not user.is_active:
        return None
    user.last_login_at = now()
    db.commit()
    return user


def login_session(request: Request, user: User, *, remember: bool = False) -> None:
    ttl = REMEMBER_MAX_AGE if remember else get_settings().session_max_age
    request.session.clear()  # prevent session fixation
    request.session["uid"] = user.id
    request.session["sv"] = user.session_version
    request.session["exp"] = int(time.time()) + int(ttl)
    request.session["rem"] = bool(remember)


def change_password(db: Session, user: User, current: str, new: str, confirm: str, request: Request | None = None) -> str | None:
    if not verify_password(current, user.password_hash):
        return "Password saat ini salah."
    if new != confirm:
        return "Konfirmasi password tidak sama."
    err = validate_password_strength(new)
    if err:
        return err
    user.password_hash = hash_password(new)
    user.session_version = (user.session_version or 1) + 1  # invalidate other sessions
    audit(db, "user.password", "Ganti password", user=user, request=request, entity_type="user", entity_id=user.id)
    db.commit()
    return None


def set_pin(
    db: Session,
    user: User,
    current_password: str,
    new_pin: str,
    confirm_pin: str,
    request: Request | None = None,
) -> str | None:
    if not verify_password(current_password, user.password_hash):
        return "Password saat ini salah."
    pin = (new_pin or "").strip()
    if not pin.isdigit() or not (4 <= len(pin) <= 6):
        return "PIN harus berupa 4 sampai 6 digit angka."
    if pin != (confirm_pin or "").strip():
        return "Konfirmasi PIN tidak sama."
    user.pin_hash = hash_password(pin)
    audit(db, "user.pin", "Atur / perbarui PIN login", user=user, request=request, entity_type="user", entity_id=user.id)
    db.commit()
    return None


def remove_pin(
    db: Session,
    user: User,
    current_password: str,
    request: Request | None = None,
) -> str | None:
    if not verify_password(current_password, user.password_hash):
        return "Password saat ini salah."
    user.pin_hash = None
    audit(db, "user.pin", "Nonaktifkan PIN login", user=user, request=request, entity_type="user", entity_id=user.id)
    db.commit()
    return None
