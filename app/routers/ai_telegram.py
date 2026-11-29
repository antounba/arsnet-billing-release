"""Telegram Bot configuration, interactive menu management, AI Agent console & approval routes."""
from __future__ import annotations

import hmac
from html import escape

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.dependencies import csrf_protect, require_permission
from app.integrations.ai import approve_ai_command, process_ai_command, reject_ai_command
from app.integrations.telegram.bot import (
    ADMIN_MENU_MARKUP,
    BOT_COMMANDS,
    _handle_admin_command,
    check_bot_info,
    get_bot_token,
    get_webhook_secret,
    handle_telegram_update,
    is_bot_configured,
    send_telegram_message_sync,
    set_bot_webhook,
    sync_bot_commands,
)
from app.models import AICommandLog, Customer, TelegramUser, User
from app.services import settings_service
from app.services.audit_service import audit
from app.templating import get_brand, render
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
    cfg = settings_service.all_settings(db)
    s = get_settings()
    has_token = bool(get_bot_token(db))
    has_secret = bool(get_webhook_secret(db))
    default_webhook = cfg.get("telegram_webhook_url") or f"{str(request.base_url).rstrip('/')}/api/webhooks/telegram"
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
            "cfg": cfg,
            "default_webhook": default_webhook,
            "bot_commands": BOT_COMMANDS,
            "tg_configured": is_bot_configured(db),
            "has_tg_token": has_token,
            "has_tg_secret": has_secret,
            "llm_configured": bool(s.llm_api_base and s.llm_api_key),
        },
    )


@router.post("/bot/config")
async def save_bot_config(request: Request, user: User = Depends(require_permission("settings.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    new_token = str(form.get("telegram_bot_token") or "").strip()
    clear_token = str(form.get("clear_token") or "").lower() in ("true", "1", "on", "yes")
    new_secret = str(form.get("telegram_webhook_secret") or "").strip()
    webhook_url = str(form.get("telegram_webhook_url") or "").strip()
    admin_chat = "".join(ch for ch in str(form.get("telegram_admin_chat_id") or "") if ch.isdigit() or ch == "-")[:24]

    if webhook_url and not webhook_url.startswith(("http://", "https://")):
        return toast_response("URL Webhook harus diawali https://", "error", close_modal=False)

    settings_service.set_setting(db, "telegram_webhook_url", webhook_url)
    settings_service.set_setting(db, "telegram_admin_chat_id", admin_chat)

    if clear_token:
        settings_service.set_setting(db, "telegram_bot_token", "", is_secret=True)
    elif new_token:
        settings_service.set_setting(db, "telegram_bot_token", new_token, is_secret=True)

    if new_secret:
        settings_service.set_setting(db, "telegram_webhook_secret", new_secret, is_secret=True)

    # Auto-register admin_chat into TelegramUser whitelist if provided and not yet listed
    if admin_chat and admin_chat.lstrip("-").isdigit():
        uid_int = int(admin_chat)
        if uid_int > 0 and not db.scalar(select(TelegramUser.id).where(TelegramUser.telegram_user_id == uid_int)):
            db.add(
                TelegramUser(
                    telegram_user_id=uid_int,
                    full_name=user.full_name or user.username,
                    role="admin",
                    user_id=user.id,
                    is_active=True,
                )
            )

    audit(db, "telegram.config", "Perbarui pengaturan Token & Webhook Bot Telegram", user=user, request=request)
    db.commit()
    return toast_response("Pengaturan Bot Telegram berhasil disimpan", close_modal=False, redirect="/ai-telegram")


@router.post("/bot/check")
def bot_check(request: Request, user: User = Depends(require_permission("settings.manage")), db: Session = Depends(get_db)):
    ok, detail = check_bot_info(db=db)
    cls = (
        "border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300"
        if ok
        else "border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-300"
    )
    html = (
        f'<div class="rounded-xl border {cls} p-3 text-xs space-y-1">'
        f'<div class="font-bold">Status Bot Telegram: {"ONLINE" if ok else "BELUM TERHUBUNG"}</div>'
        f'<div class="break-words">{escape(detail)}</div>'
        f'</div>'
    )
    return Response(content=html, media_type="text/html")


@router.post("/bot/set-webhook")
async def bot_set_webhook(request: Request, user: User = Depends(require_permission("settings.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    url = str(form.get("telegram_webhook_url") or settings_service.get_setting(db, "telegram_webhook_url", "")).strip()
    if not url.startswith("https://"):
        return toast_response("Webhook Telegram wajib menggunakan URL HTTPS publik (misal via Cloudflare Tunnel)", "warning", close_modal=False)
    ok, msg = set_bot_webhook(url, get_webhook_secret(db), db=db)
    audit(db, "telegram.webhook", f"Set webhook Telegram ({'OK' if ok else 'GAGAL'})", user=user, request=request, commit=True)
    return toast_response(msg, "success" if ok else "error", close_modal=False)


@router.post("/bot/sync-commands")
def bot_sync_commands(request: Request, user: User = Depends(require_permission("settings.manage")), db: Session = Depends(get_db)):
    ok, msg = sync_bot_commands(db=db)
    return toast_response(msg, "success" if ok else "warning", close_modal=False)


@router.post("/bot/test")
async def bot_test_send(request: Request, user: User = Depends(require_permission("settings.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    chat_id = str(form.get("chat_id") or settings_service.get_setting(db, "telegram_admin_chat_id", "")).strip()
    if not chat_id or not chat_id.lstrip("-").isdigit():
        return toast_response("Masukkan Telegram User ID / Chat ID (angka) untuk tes kirim", "warning", close_modal=False)
    brand = get_brand()["app_title"]
    text = (
        f"🤖 [TES KONEKSI {brand}]\n"
        "Bot Telegram berhasil terhubung!\n"
        "Silakan coba klik tombol menu interaktif di bawah ini:"
    )
    ok, msg = send_telegram_message_sync(int(chat_id), text, reply_markup=ADMIN_MENU_MARKUP, db=db)
    return toast_response(f"Tes Telegram ke {chat_id}: {msg}", "success" if ok else "error", close_modal=False)


@router.post("/bot/preview-cmd")
async def preview_bot_cmd(request: Request, user: User = Depends(require_permission("settings.manage")), db: Session = Depends(get_db)):
    """Execute a bot menu command directly in the web preview panel so admin can see exact live output."""
    form = await request.form()
    cmd = str(form.get("cmd") or "/menu").strip()
    dummy_tg = TelegramUser(telegram_user_id=0, full_name=user.full_name or user.username, role="admin", user_id=user.id, is_active=True)
    reply, _ = _handle_admin_command(db, dummy_tg, user, cmd)
    html = (
        f'<div class="space-y-2">'
        f'<div class="ml-auto w-fit max-w-[85%] rounded-2xl rounded-tr-sm bg-sky-600 px-3 py-1.5 text-xs font-mono text-white">{escape(cmd)}</div>'
        f'<div class="mr-auto max-w-[95%] rounded-2xl rounded-tl-sm bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 px-3.5 py-2.5 text-xs text-slate-800 dark:text-slate-100 whitespace-pre-wrap break-words leading-relaxed shadow-sm">{escape(reply)}</div>'
        f'</div>'
    )
    return Response(content=html, media_type="text/html")


@router.post("/command")
async def run_ai_command(request: Request, user: User = Depends(require_permission("settings.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    cmd = str(form.get("command") or "").strip()
    if not cmd:
        return toast_response("Perintah tidak boleh kosong", "error", close_modal=False)
    entry = process_ai_command(db, cmd, channel="web", user=user)
    lvl = "warning" if entry.status == "pending_approval" else ("error" if entry.status in ("failed", "rejected") else "success")
    return toast_response(entry.result_text or "Selesai", lvl, close_modal=False, redirect="/ai-telegram#konsol")


@router.post("/logs/{log_id}/approve")
def approve(request: Request, log_id: int, user: User = Depends(require_permission("settings.manage")), db: Session = Depends(get_db)):
    entry = db.get(AICommandLog, log_id)
    if not entry:
        raise HTTPException(404, "Log AI tidak ditemukan")
    res = approve_ai_command(db, entry, approver_user=user)
    audit(db, "ai.approve", f"Setujui perintah AI #{res.id} ({res.function_name})", user=user, request=request, commit=True)
    return toast_response(res.result_text or "Disetujui", close_modal=False, redirect="/ai-telegram#konsol")


@router.post("/logs/{log_id}/reject")
def reject(request: Request, log_id: int, user: User = Depends(require_permission("settings.manage")), db: Session = Depends(get_db)):
    entry = db.get(AICommandLog, log_id)
    if not entry:
        raise HTTPException(404, "Log AI tidak ditemukan")
    reject_ai_command(db, entry, approver_user=user)
    audit(db, "ai.reject", f"Tolak perintah AI #{entry.id}", user=user, request=request, commit=True)
    return toast_response("Perintah AI ditolak", "warning", close_modal=False, redirect="/ai-telegram#konsol")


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
    return toast_response(f"Telegram ID {tg_id} terdaftar", close_modal=False, redirect="/ai-telegram#whitelist")


@router.post("/telegram-users/{row_id}/delete")
def del_tg_user(request: Request, row_id: int, user: User = Depends(require_permission("settings.manage")), db: Session = Depends(get_db)):
    row = db.get(TelegramUser, row_id)
    if row:
        db.delete(row)
        audit(db, "telegram.delete_user", f"Hapus Telegram ID {row.telegram_user_id}", user=user, request=request)
        db.commit()
    return toast_response("User Telegram dihapus", close_modal=False, redirect="/ai-telegram#whitelist")


@tg_webhook_router.post("/api/webhooks/telegram")
async def telegram_webhook(request: Request, db: Session = Depends(get_db)):
    secret = get_webhook_secret(db)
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
        send_telegram_message_sync(res["chat_id"], res["reply"], reply_markup=res.get("reply_markup"), db=db)
    return JSONResponse(res)
