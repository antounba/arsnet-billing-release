"""FastAPI dependencies: authentication, RBAC and CSRF."""
from __future__ import annotations

import time
from collections.abc import Callable

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import User
from app.security import CSRF_SESSION_KEY, csrf_tokens_match

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


class NotAuthenticated(Exception):
    pass


class PermissionDenied(Exception):
    def __init__(self, permission: str) -> None:
        super().__init__(permission)
        self.permission = permission


def load_session_user(request: Request, db: Session) -> User | None:
    uid = request.session.get("uid")
    ver = request.session.get("sv")
    exp = request.session.get("exp")
    if not uid:
        return None
    if exp and int(time.time()) > int(exp):
        request.session.clear()
        return None
    user = db.get(User, uid)
    if user is None or not user.is_active or user.session_version != ver:
        request.session.clear()
        return None
    return user


def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    user = load_session_user(request, db)
    if user is None:
        raise NotAuthenticated()
    request.state.user = user
    return user


def require_permission(code: str) -> Callable[..., User]:
    def checker(user: User = Depends(get_current_user)) -> User:
        if not user.has_permission(code):
            raise PermissionDenied(code)
        return user

    return checker


async def csrf_protect(request: Request) -> None:
    """Validate CSRF token for state-changing requests (header or form field)."""
    if request.method in SAFE_METHODS:
        return
    expected = request.session.get(CSRF_SESSION_KEY)
    provided = request.headers.get("X-CSRF-Token")
    if not provided:
        ctype = request.headers.get("content-type", "")
        if "form" in ctype:
            form = await request.form()
            provided = form.get("csrf_token")  # type: ignore[assignment]
    if not csrf_tokens_match(expected, provided if isinstance(provided, str) else None):
        raise HTTPException(status_code=403, detail="CSRF token tidak valid. Muat ulang halaman.")
