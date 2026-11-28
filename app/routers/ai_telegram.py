"""Telegram Bot management, AI Agent console & approval routes."""
from __future__ import annotations

import hmac

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.dependencies import csrf_protect, require_permission
from app.integrations.ai import approve_ai_command, process_ai_command, reject_ai_command
from app.integrations.telegram import handle_telegram_update, send_telegram_message_sync
from app.models import AICommandLog, Customer, TelegramUser, User
from app.services.audit_service import audit
from app.templating import render
from app.utils.htmx import int_or_none, toast_response

router = APIRouter(prefix="/ai-telegram", dependencies=[Depends(csrf_protect)])
tg_webhook_router = APIRouter(tags=["webhooks"])


@router.get("")
def index(request: Request, user: User = Depends(require_permission("settings.manage")), db: Session = Depends(get_db)):
    tg_users = list(db.scalars(select(TelegramUser).order_by(TelegramUser.id.desc())))
    ai_logs = list(db.scalars(select(AICommandLog).order_by(AICommandLog.id.desc()).limit(40)))
    pending = [l for l in ai_logs if l.status == "pending_approval"]
    customers = list(db.scalars(select(Customer).order_by(Customer.name).limit(200)))
    users = list(db.scalars(select(User).order_by(User.username)))
    s = get_settings()
    return render(
        request,
        "ai_telegram/index.html",
        {
            "active_menu": "ai_telegram",
            "tg_users": tg_users,
            "ai_logs": ai_logs,
            "pending": pending,
            "customers": customers,
            "users": users,
            "tg_configured": bool(s.telegram_bot_token),
            "llm_configured": bool(s.llm_api_base and s.llm_api_key),
        },
    )


@router.post("/command")
async def run_ai_command(request: Request, user: User = Depends(require_permission("settings.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    cmd = str(form.get("command") or "").strip()
    if not cmd:
        return toast_response("Perintah tidak boleh kosong", "error", close_modal=False)
    entry = process_ai_command(db, cmd, channel="web", user=user)
    lvl = "warning" if entry.status == "pending_approval" else ("error" if entry.status in ("failed", "rejected") else "success")
    return toast_response(entry.result_text or "Selesai", lvl, close_modal=False, redirect="/ai-telegram")


@router.post("/logs/{log_id}/approve")
def approve(request: Request, log_id: int, user: User = Depends(require_permission("settings.manage")), db: Session = Depends(get_db)):
    entry = db.get(AICommandLog, log_id)
    if not entry:
        raise HTTPException(404, "Log AI tidak ditemukan")
    res = approve_ai_command(db, entry, approver_user=user)
    audit(db, "ai.approve", f"Setujui perintah AI #{res.id} ({res.function_name})", user=user, request=request, commit=True)
    return toast_response(res.result_text or "Disetujui", close_modal=False, redirect="/ai-telegram")


@router.post("/logs/{log_id}/reject")
def reject(request: Request, log_id: int, user: User = Depends(require_permission("settings.manage")), db: Session = Depends(get_db)):
    entry = db.get(AICommandLog, log_id)
    if not entry:
        raise HTTPException(404, "Log AI tidak ditemukan")
    reject_ai_command(db, entry, approver_user=user)
    audit(db, "ai.reject", f"Tolak perintah AI #{entry.id}", user=user, request=request, commit=True)
    return toast_response("Perintah AI ditolak", "warning", close_modal=False, redirect="/ai-telegram")


@router.post("/telegram-users")
async def add_tg_user(request: Request, user: User = Depends(require_permission("settings.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    tg_id = int_or_none(str(form.get("telegram_user_id") or "").strip())
    if not tg_id:
        return toast_response("Telegram User ID wajib berupa angka", "error", close_modal=False)
    if db.scalar(select(TelegramUser.id).where(TelegramUser.telegram_user_id == tg_id)):
        return toast_response("Telegram User ID sudah terdaftar", "error", close_modal=False)
    role = str(form.get("role") or "customer")
    if role not in ("admin", "customer"):
        role = "customer"
    row = TelegramUser(
        telegram_user_id=tg_id,
        telegram_username=str(form.get("telegram_username") or "").strip() or None,
        full_name=str(form.get("full_name") or "").strip() or None,
        role=role,
        user_id=int_or_none(str(form.get("user_id") or "")),
        customer_id=int_or_none(str(form.get("customer_id") or "")),
        is_active=True,
    )
    db.add(row)
    audit(db, "telegram.add_user", f"Daftar Telegram ID {tg_id} ({role})", user=user, request=request)
    db.commit()
    return toast_response(f"Telegram ID {tg_id} terdaftar", close_modal=False, redirect="/ai-telegram")


@router.post("/telegram-users/{row_id}/delete")
def del_tg_user(request: Request, row_id: int, user: User = Depends(require_permission("settings.manage")), db: Session = Depends(get_db)):
    row = db.get(TelegramUser, row_id)
    if row:
        db.delete(row)
        audit(db, "telegram.delete_user", f"Hapus Telegram ID {row.telegram_user_id}", user=user, request=request)
        db.commit()
    return toast_response("User Telegram dihapus", close_modal=False, redirect="/ai-telegram")


@tg_webhook_router.post("/api/webhooks/telegram")
async def telegram_webhook(request: Request, db: Session = Depends(get_db)):
    secret = get_settings().telegram_webhook_secret.strip()
    if secret:
        hdr = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(secret, hdr):
            return JSONResponse({"detail": "Invalid secret token"}, status_code=403)
    try:
        update = await request.json()
    except Exception:
        return JSONResponse({"detail": "Invalid JSON"}, status_code=400)
    res = handle_telegram_update(db, update)
    if res.get("chat_id") and res.get("reply"):
        send_telegram_message_sync(res["chat_id"], res["reply"])
    return JSONResponse(res)
