"""Authentication service."""
from __future__ import annotations

from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import User
from app.security import hash_password, password_needs_rehash, validate_password_strength, verify_password
from app.services.audit_service import audit
from app.utils.timeutil import now

# Dummy hash for constant-time behaviour when the username does not exist
_DUMMY_HASH = hash_password("dummy-password-for-timing-1")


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


def login_session(request: Request, user: User) -> None:
    request.session.clear()  # prevent session fixation
    request.session["uid"] = user.id
    request.session["sv"] = user.session_version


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
