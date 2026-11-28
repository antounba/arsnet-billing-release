"""Telegram Bot handler (Admin & Customer RBAC by telegram_user_id) + Bot API sender."""
from __future__ import annotations

import logging
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.integrations.ai.agent import approve_ai_command, process_ai_command, reject_ai_command
from app.models import AICommandLog, Customer, Invoice, TelegramUser, User
from app.templating import rupiah

log = logging.getLogger(__name__)


def send_telegram_message_sync(chat_id: str | int, text: str) -> tuple[bool, str]:
    s = get_settings()
    token = s.telegram_bot_token.strip()
    if not token or s.is_testing:
        return True, f"[SIMULASI] Telegram ke {chat_id} dicatat (TELEGRAM_BOT_TOKEN belum dikonfigurasi)"
    try:
        resp = httpx.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=15,
        )
        ok = resp.status_code < 400 and resp.json().get("ok", False)
        return ok, "Terkirim" if ok else resp.text[:300]
    except Exception as exc:
        return False, f"Telegram error: {exc}"


def handle_telegram_update(db: Session, update: dict[str, Any]) -> dict[str, Any]:
    """Process an incoming Telegram webhook update with strict telegram_user_id authorization."""
    msg = update.get("message") or update.get("edited_message") or {}
    sender = msg.get("from") or {}
    chat = msg.get("chat") or {}
    tg_uid = sender.get("id")
    chat_id = chat.get("id") or tg_uid
    text = str(msg.get("text") or "").strip()

    if not tg_uid or not text:
        return {"ok": False, "reply": "Pesan tidak valid"}

    tg_user = db.scalar(
        select(TelegramUser).where(TelegramUser.telegram_user_id == int(tg_uid), TelegramUser.is_active.is_(True))
    )
    if tg_user is None:
        reply = (
            f"Akses ditolak. Telegram User ID Anda ({tg_uid}) belum terdaftar di ARS NET Smart Billing. "
            "Hubungi admin untuk mendaftarkan ID Anda."
        )
        return {"ok": False, "authorized": False, "chat_id": chat_id, "reply": reply}

    # Customer role commands
    if tg_user.role == "customer":
        reply = _handle_customer_command(db, tg_user, text)
        return {"ok": True, "authorized": True, "role": "customer", "chat_id": chat_id, "reply": reply}

    # Admin role commands
    linked_user = db.get(User, tg_user.user_id) if tg_user.user_id else None
    reply = _handle_admin_command(db, tg_user, linked_user, text)
    return {"ok": True, "authorized": True, "role": "admin", "chat_id": chat_id, "reply": reply}


def _handle_customer_command(db: Session, tg_user: TelegramUser, text: str) -> str:
    low = text.lower().strip()
    cust = db.get(Customer, tg_user.customer_id) if tg_user.customer_id else None
    if not cust:
        return "Akun Telegram Anda belum ditautkan ke data pelanggan."

    if low.startswith(("/tagihan", "/invoice", "cek tagihan")):
        invs = list(
            db.scalars(
                select(Invoice)
                .where(Invoice.customer_id == cust.id, Invoice.status.in_(("unpaid", "partial", "overdue")))
                .order_by(Invoice.due_date)
            )
        )
        if not invs:
            return f"Halo {cust.name}, tidak ada tagihan yang belum dibayar. Terima kasih!"
        lines = [f"- {i.invoice_number} ({i.period or '-'}): sisa {rupiah(i.outstanding)}, tempo {i.due_date}" for i in invs]
        return f"Tagihan belum lunas untuk {cust.name}:\n" + "\n".join(lines)

    if low.startswith(("/status", "/paket", "cek paket")):
        pkg = cust.pppoe.package.name if (cust.pppoe and cust.pppoe.package) else "-"
        return f"Pelanggan: {cust.name} ({cust.customer_code})\nStatus: {cust.status_label}\nPaket: {pkg}\nTarif: {rupiah(cust.monthly_fee)}/bln"

    return "Perintah pelanggan tersedia: /tagihan, /status, /paket"


def _handle_admin_command(db: Session, tg_user: TelegramUser, user: User | None, text: str) -> str:
    parts = text.split(maxsplit=1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/start", "/help"):
        return (
            "ARS NET Smart Billing Bot (Admin)\n"
            "Perintah: /dashboard, /pendapatan, /pelanggan <nama>, /invoice <no>, /router [nama], "
            "/offline, /voucher <qty> [paket], /reminder, /suspend <kode>, /aktifkan <kode>, /backup, "
            "/approve <id>, /reject <id>\nAtau ketik bahasa natural untuk AI Agent."
        )

    if cmd == "/approve" and arg.isdigit():
        entry = db.get(AICommandLog, int(arg))
        if not entry:
            return f"Log AI #{arg} tidak ditemukan."
        res = approve_ai_command(db, entry, approver_user=user, approver_telegram_id=tg_user.telegram_user_id)
        return f"[APPROVED #{res.id}] {res.result_text}"

    if cmd == "/reject" and arg.isdigit():
        entry = db.get(AICommandLog, int(arg))
        if not entry:
            return f"Log AI #{arg} tidak ditemukan."
        res = reject_ai_command(db, entry, approver_user=user, approver_telegram_id=tg_user.telegram_user_id)
        return f"[REJECTED #{res.id}] {res.result_text}"

    # Map slash commands to natural AI Agent commands so all executions share whitelist, approval & audit logs
    mapping = {
        "/dashboard": "dashboard",
        "/pendapatan": "tampilkan pendapatan hari ini",
        "/pelanggan": f"cari pelanggan {arg}" if arg else "dashboard",
        "/invoice": f"invoice {arg}" if arg else "berapa pelanggan yang belum membayar",
        "/router": f"cek router {arg}".strip(),
        "/offline": "periksa pelanggan yang sedang offline",
        "/voucher": f"buat {arg or '1'} voucher",
        "/reminder": "kirim reminder tagihan",
        "/suspend": f"jalankan suspend pelanggan {arg}" if arg else "suspend",
        "/aktifkan": f"aktifkan pelanggan {arg}" if arg else "aktifkan",
        "/backup": "jalankan backup database",
    }
    prompt = mapping.get(cmd, text)
    entry = process_ai_command(
        db,
        prompt,
        channel="telegram",
        user=user,
        telegram_user_id=tg_user.telegram_user_id,
    )
    if entry.status == "pending_approval":
        return f"{entry.result_text}\nKetik /approve {entry.id} untuk menyetujui atau /reject {entry.id} untuk menolak."
    return entry.result_text or "Selesai."
