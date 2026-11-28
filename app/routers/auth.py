"""Login, logout and password change."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import csrf_protect, get_current_user, load_session_user
from app.models import User
from app.security import get_login_limiter
from app.services import auth_service
from app.services.audit_service import audit, client_ip
from app.templating import render
from app.utils.htmx import toast_response

router = APIRouter(dependencies=[Depends(csrf_protect)])


@router.get("/login")
def login_page(request: Request, db: Session = Depends(get_db)):
    if load_session_user(request, db):
        return RedirectResponse("/", status_code=303)
    return render(request, "auth/login.html", {"error": None, "username": ""})


@router.post("/login")
async def login_submit(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    username = str(form.get("username", "")).strip()[:50]
    password = str(form.get("password", ""))[:256]
    limiter = get_login_limiter()
    key = f"{client_ip(request)}|{username.lower()}"

    if limiter.is_blocked(key):
        wait = limiter.retry_after(key)
        return render(
            request,
            "auth/login.html",
            {"error": f"Terlalu banyak percobaan. Coba lagi dalam {wait} detik.", "username": username},
            status_code=429,
        )

    user = auth_service.authenticate(db, username, password) if username and password else None
    if user is None:
        limiter.hit(key)
        audit(db, "auth.login_failed", f"Login gagal untuk '{username}'", request=request, commit=True)
        return render(
            request, "auth/login.html", {"error": "Username atau password salah.", "username": username}, status_code=401
        )

    limiter.reset(key)
    auth_service.login_session(request, user)
    audit(db, "auth.login", "Login berhasil", user=user, request=request, commit=True)
    return RedirectResponse("/", status_code=303)


@router.post("/logout")
def logout(request: Request, db: Session = Depends(get_db)):
    user = load_session_user(request, db)
    if user:
        audit(db, "auth.logout", "Logout", user=user, request=request, commit=True)
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@router.get("/profile")
def profile_page(request: Request, user: User = Depends(get_current_user)):
    return render(request, "auth/profile.html", {"active_menu": "profile", "error": None})


@router.post("/profile/password")
async def change_password(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    form = await request.form()
    err = auth_service.change_password(
        db, user, str(form.get("current_password", "")), str(form.get("new_password", "")),
        str(form.get("confirm_password", "")), request,
    )
    if err:
        return toast_response(err, "error", close_modal=False)
    # session_version changed: refresh this session so the user stays logged in here
    auth_service.login_session(request, user)
    return toast_response("Password berhasil diganti. Sesi di perangkat lain telah dikeluarkan.", close_modal=False,
                          events=["passwordChanged"])
