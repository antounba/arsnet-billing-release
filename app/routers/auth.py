"""Login, logout, password change and PIN login management."""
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
    return render(request, "auth/login.html", {"error": None, "username": "", "login_mode": "password", "remember": False})


@router.post("/login")
async def login_submit(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    username = str(form.get("username", "")).strip()[:50]
    login_mode = str(form.get("login_mode", "password")).strip().lower()
    if login_mode not in ("password", "pin"):
        login_mode = "password"
    password = str(form.get("password", ""))[:256]
    pin = str(form.get("pin", "")).strip()[:10]
    remember = str(form.get("remember", "")).lower() in ("true", "1", "on", "yes")

    limiter = get_login_limiter()
    key = f"{client_ip(request)}|{username.lower()}"

    if limiter.is_blocked(key):
        wait = limiter.retry_after(key)
        return render(
            request,
            "auth/login.html",
            {
                "error": f"Terlalu banyak percobaan. Coba lagi dalam {wait} detik.",
                "username": username,
                "login_mode": login_mode,
                "remember": remember,
            },
            status_code=429,
        )

    if login_mode == "pin":
        user = auth_service.authenticate_pin(db, username, pin) if username and pin else None
        fail_msg = "Username atau PIN salah (pastikan PIN sudah diaktifkan di Profil & Keamanan)."
    else:
        user = auth_service.authenticate(db, username, password) if username and password else None
        fail_msg = "Username atau password salah."

    if user is None:
        limiter.hit(key)
        audit(db, "auth.login_failed", f"Login ({login_mode}) gagal untuk '{username}'", request=request, commit=True)
        return render(
            request,
            "auth/login.html",
            {"error": fail_msg, "username": username, "login_mode": login_mode, "remember": remember},
            status_code=401,
        )

    limiter.reset(key)
    auth_service.login_session(request, user, remember=remember)
    audit(
        db,
        "auth.login",
        f"Login berhasil ({login_mode}{', ingat saya' if remember else ''})",
        user=user,
        request=request,
        commit=True,
    )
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
    auth_service.login_session(request, user, remember=bool(request.session.get("rem")))
    return toast_response("Password berhasil diganti. Sesi di perangkat lain telah dikeluarkan.", close_modal=False,
                          events=["passwordChanged"])


@router.post("/profile/pin")
async def save_pin(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    form = await request.form()
    err = auth_service.set_pin(
        db,
        user,
        str(form.get("current_password", "")),
        str(form.get("new_pin", "")),
        str(form.get("confirm_pin", "")),
        request,
    )
    if err:
        return toast_response(err, "error", close_modal=False)
    return toast_response("PIN login berhasil disimpan.", close_modal=False, redirect="/profile")


@router.post("/profile/pin/remove")
async def delete_pin(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    form = await request.form()
    err = auth_service.remove_pin(db, user, str(form.get("current_password", "")), request)
    if err:
        return toast_response(err, "error", close_modal=False)
    return toast_response("PIN login berhasil dinonaktifkan.", close_modal=False, redirect="/profile")
