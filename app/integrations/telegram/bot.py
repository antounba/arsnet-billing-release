"""Telegram Bot handler (DB/env token, getMe, setWebhook, setMyCommands, Interactive Menu, Online/Offline/Tunggakan/Lunas)."""
from __future__ import annotations

import logging
import threading
import time
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.integrations.ai.agent import approve_ai_command, process_ai_command, reject_ai_command
from app.models import AICommandLog, Customer, HotspotVoucher, Invoice, Payment, Router, TelegramUser, User
from app.services import settings_service, topology_service
from app.templating import get_brand, rupiah
from app.utils.timeutil import today

log = logging.getLogger(__name__)

BOT_COMMANDS: list[dict[str, str]] = [
    {"command": "menu", "description": "Tampilkan tombol menu utama bot"},
    {"command": "online", "description": "Daftar alat jaringan yang sedang ONLINE"},
    {"command": "offline", "description": "Daftar alat jaringan yang sedang OFFLINE"},
    {"command": "topologi", "description": "Ringkasan Map & status semua alat"},
    {"command": "scan", "description": "Ping cek ulang semua alat sekarang"},
    {"command": "tunggakan", "description": "Daftar pelanggan belum bayar / menunggak"},
    {"command": "lunas", "description": "Daftar pembayaran lunas terbaru"},
    {"command": "pendapatan", "description": "Ringkasan pendapatan hari ini & bulan ini"},
    {"command": "router", "description": "Status semua router MikroTik"},
    {"command": "voucher", "description": "Cek stok voucher atau buat voucher"},
    {"command": "dashboard", "description": "Ringkasan operasional lengkap"},
]

ADMIN_MENU_MARKUP: dict[str, Any] = {
    "inline_keyboard": [
        [
            {"text": "🟢 Alat Online", "callback_data": "/online"},
            {"text": "🔴 Alat Offline", "callback_data": "/offline"},
        ],
        [
            {"text": "🗺️ Semua Map", "callback_data": "/topologi"},
            {"text": "🔄 Scan Alat", "callback_data": "/scan"},
        ],
        [
            {"text": "⏳ Tunggakan", "callback_data": "/tunggakan"},
            {"text": "✅ Sudah Lunas", "callback_data": "/lunas"},
        ],
        [
            {"text": "📡 Status Router", "callback_data": "/router"},
            {"text": "💰 Pendapatan", "callback_data": "/pendapatan"},
        ],
        [
            {"text": "📊 Dashboard", "callback_data": "/dashboard"},
            {"text": "🎫 Stok Voucher", "callback_data": "/voucher"},
        ],
    ]
}


def get_bot_token(db: Session | None = None) -> str:
    """Read Telegram Bot token from encrypted DB settings first, falling back to .env."""
    try:
        if db is not None:
            tok = settings_service.get_setting(db, "telegram_bot_token", "").strip()
            if tok:
                return tok
        else:
            from app.database import SessionLocal

            with SessionLocal() as sess:
                tok = settings_service.get_setting(sess, "telegram_bot_token", "").strip()
                if tok:
                    return tok
    except Exception:
        pass
    return get_settings().telegram_bot_token.strip()


def get_webhook_secret(db: Session | None = None) -> str:
    try:
        if db is not None:
            sec = settings_service.get_setting(db, "telegram_webhook_secret", "").strip()
            if sec:
                return sec
        else:
            from app.database import SessionLocal

            with SessionLocal() as sess:
                sec = settings_service.get_setting(sess, "telegram_webhook_secret", "").strip()
                if sec:
                    return sec
    except Exception:
        pass
    return get_settings().telegram_webhook_secret.strip()


def is_bot_configured(db: Session | None = None) -> bool:
    return bool(get_bot_token(db)) and not get_settings().is_testing


def send_telegram_message_sync(
    chat_id: str | int,
    text: str,
    *,
    reply_markup: dict[str, Any] | None = None,
    db: Session | None = None,
) -> tuple[bool, str]:
    s = get_settings()
    token = get_bot_token(db)
    if not token or s.is_testing:
        return True, f"[SIMULASI] Telegram ke {chat_id} dicatat (Token Bot belum dikonfigurasi)"
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        resp = httpx.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json=payload,
            timeout=15,
        )
        data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
        ok = resp.status_code < 400 and bool(data.get("ok", False))
        return ok, "Terkirim" if ok else str(data.get("description") or resp.text[:250])
    except Exception as exc:
        return False, f"Telegram error: {exc}"


def answer_callback_query_sync(callback_query_id: str, db: Session | None = None) -> None:
    token = get_bot_token(db)
    if not token or get_settings().is_testing or not callback_query_id:
        return
    try:
        httpx.post(
            f"https://api.telegram.org/bot{token}/answerCallbackQuery",
            json={"callback_query_id": callback_query_id},
            timeout=8,
        )
    except Exception:
        pass


def check_bot_info(db: Session | None = None) -> tuple[bool, str]:
    token = get_bot_token(db)
    if not token or get_settings().is_testing:
        return False, "Token Bot Telegram belum diisi (atau sedang mode testing)."
    try:
        resp = httpx.get(f"https://api.telegram.org/bot{token}/getMe", timeout=15)
        data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
        if resp.status_code < 400 and data.get("ok"):
            me = data.get("result") or {}
            return True, f"Terhubung ke Bot: {me.get('first_name', '-')} (@{me.get('username', '-')}) · ID: {me.get('id', '-')}"
        return False, str(data.get("description") or f"HTTP {resp.status_code}")
    except Exception as exc:
        return False, f"Gagal menghubungi API Telegram: {exc}"


def set_bot_webhook(url: str, secret: str = "", db: Session | None = None) -> tuple[bool, str]:
    token = get_bot_token(db)
    if not token or get_settings().is_testing:
        return False, "Token Bot Telegram belum diisi."
    payload: dict[str, Any] = {"url": url.strip()}
    if secret.strip():
        payload["secret_token"] = secret.strip()
    try:
        resp = httpx.post(f"https://api.telegram.org/bot{token}/setWebhook", json=payload, timeout=15)
        data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
        if resp.status_code < 400 and data.get("ok"):
            return True, f"Webhook berhasil didaftarkan ke {url}"
        return False, str(data.get("description") or f"HTTP {resp.status_code}")
    except Exception as exc:
        return False, f"Gagal set webhook: {exc}"


def sync_bot_commands(db: Session | None = None) -> tuple[bool, str]:
    token = get_bot_token(db)
    if not token or get_settings().is_testing:
        return False, "Token Bot Telegram belum diisi."
    try:
        resp = httpx.post(
            f"https://api.telegram.org/bot{token}/setMyCommands",
            json={"commands": BOT_COMMANDS},
            timeout=15,
        )
        data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
        if resp.status_code < 400 and data.get("ok"):
            return True, f"{len(BOT_COMMANDS)} perintah menu berhasil disinkronkan ke tombol Menu Telegram"
        return False, str(data.get("description") or f"HTTP {resp.status_code}")
    except Exception as exc:
        return False, f"Gagal sync perintah: {exc}"


def handle_telegram_update(db: Session, update: dict[str, Any]) -> dict[str, Any]:
    """Process an incoming Telegram webhook update (message or inline callback_query) with strict RBAC."""
    cb = update.get("callback_query")
    if cb:
        sender = cb.get("from") or {}
        chat = (cb.get("message") or {}).get("chat") or {}
        tg_uid = sender.get("id")
        chat_id = chat.get("id") or tg_uid
        text = str(cb.get("data") or "").strip()
        cb_id = str(cb.get("id") or "")
        if cb_id:
            answer_callback_query_sync(cb_id, db=db)
    else:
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
            f"Akses ditolak. Telegram User ID Anda ({tg_uid}) belum terdaftar di {get_brand()['app_title']}. "
            "Hubungi admin untuk mendaftarkan ID Anda."
        )
        return {"ok": False, "authorized": False, "chat_id": chat_id, "reply": reply}

    # Customer role commands
    if tg_user.role == "customer":
        reply = _handle_customer_command(db, tg_user, text)
        return {"ok": True, "authorized": True, "role": "customer", "chat_id": chat_id, "reply": reply}

    # Admin role commands
    linked_user = db.get(User, tg_user.user_id) if tg_user.user_id else None
    reply, markup = _handle_admin_command(db, tg_user, linked_user, text)
    out: dict[str, Any] = {"ok": True, "authorized": True, "role": "admin", "chat_id": chat_id, "reply": reply}
    if markup:
        out["reply_markup"] = markup
    return out


def _handle_customer_command(db: Session, tg_user: TelegramUser, text: str) -> str:
    low = text.lower().strip()
    cust = db.get(Customer, tg_user.customer_id) if tg_user.customer_id else None
    if not cust:
        return "Akun Telegram Anda belum ditautkan ke data pelanggan."

    if low.startswith(("/tagihan", "/invoice", "/tunggakan", "cek tagihan")):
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


def _format_tunggakan(db: Session) -> str:
    brand = get_brand()["name"]
    invs = list(
        db.scalars(
            select(Invoice)
            .where(Invoice.status.in_(("unpaid", "partial", "overdue")))
            .order_by(Invoice.due_date.asc())
            .limit(30)
        )
    )
    if not invs:
        return f"⏳ TUNGGAKAN ({brand})\nMantap! Tidak ada tagihan yang belum dibayar saat ini."
    cust_ids = {i.customer_id for i in invs if i.customer_id}
    cmap = {c.id: c.name for c in db.scalars(select(Customer).where(Customer.id.in_(cust_ids)))} if cust_ids else {}
    total_due = sum((Decimal(i.outstanding or 0) for i in invs), Decimal(0))
    lines = [f"⏳ DAFTAR TUNGGAKAN / BELUM BAYAR ({brand})", f"Total: {len(invs)} invoice · {rupiah(total_due)}", ""]
    for idx, i in enumerate(invs, 1):
        nm = cmap.get(i.customer_id, i.buyer_name or "-")
        st = "OVERDUE" if i.status == "overdue" else i.status.upper()
        lines.append(f"{idx}. {nm} · {rupiah(i.outstanding)}\n   {i.invoice_number} ({i.period or '-'}) · Tempo {i.due_date} [{st}]")
    return "\n".join(lines)


def _format_lunas(db: Session) -> str:
    brand = get_brand()["name"]
    pays = list(
        db.scalars(
            select(Payment)
            .where(Payment.status == "paid")
            .order_by(Payment.paid_at.desc(), Payment.id.desc())
            .limit(20)
        )
    )
    if not pays:
        return f"✅ PEMBAYARAN LUNAS ({brand})\nBelum ada transaksi pembayaran lunas tercatat."
    inv_ids = {p.invoice_id for p in pays if p.invoice_id}
    imap = {i.id: i for i in db.scalars(select(Invoice).where(Invoice.id.in_(inv_ids)))} if inv_ids else {}
    cust_ids = {i.customer_id for i in imap.values() if i.customer_id}
    cmap = {c.id: c.name for c in db.scalars(select(Customer).where(Customer.id.in_(cust_ids)))} if cust_ids else {}
    total_paid = sum((Decimal(p.amount or 0) for p in pays), Decimal(0))
    lines = [f"✅ PEMBAYARAN LUNAS TERBARU ({brand})", f"20 transaksi terakhir · Total: {rupiah(total_paid)}", ""]
    for idx, p in enumerate(pays, 1):
        inv = imap.get(p.invoice_id)
        nm = cmap.get(inv.customer_id, inv.buyer_name or "-") if inv else "-"
        dt = p.paid_at.strftime("%d/%m %H:%M") if p.paid_at else "-"
        lines.append(f"{idx}. {nm} · {rupiah(p.amount)} ({(p.method or '-').upper()})\n   {p.payment_number} · {dt}")
    return "\n".join(lines)


def _handle_admin_command(db: Session, tg_user: TelegramUser, user: User | None, text: str) -> tuple[str, dict[str, Any] | None]:
    parts = text.split(maxsplit=1)
    cmd = parts[0].lower().split("@")[0]  # strip @botusername suffix
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/start", "/menu", "/help"):
        return (
            f"🤖 {get_brand()['app_title']} — Menu Admin\n"
            "Pilih tombol menu di bawah ini:\n"
            "• 🟢 /online — Alat jaringan ONLINE\n"
            "• 🔴 /offline — Alat jaringan OFFLINE\n"
            "• 🗺️ /topologi — Ringkasan semua Map\n"
            "• 🔄 /scan — Ping cek ulang semua alat\n"
            "• ⏳ /tunggakan — Tagihan belum bayar\n"
            "• ✅ /lunas — Pembayaran lunas terbaru\n"
            "• 📡 /router — Status Router MikroTik\n"
            "• 💰 /pendapatan — Ringkasan pemasukan\n"
            "• 🎫 /voucher — Stok voucher Hotspot",
            ADMIN_MENU_MARKUP,
        )

    if cmd == "/online":
        devs = topology_service.list_devices(db, status="online")
        if not devs:
            return f"🟢 ALAT ONLINE ({get_brand()['name']})\nBelum ada alat berstatus ONLINE. Tekan /scan untuk ping ulang.", ADMIN_MENU_MARKUP
        routers_map = {r.id: r.name for r in db.scalars(select(Router))}
        lines = [f"🟢 DAFTAR ALAT ONLINE ({get_brand()['name']})", f"Total online: {len(devs)} alat", ""]
        for idx, d in enumerate(devs[:30], 1):
            lat = f" ({d.latency_ms}ms)" if d.latency_ms else ""
            rname = routers_map.get(d.router_id, "-") if d.router_id else "-"
            lines.append(f"{idx}. {d.name} [{d.ip_address}]{lat} · {rname}")
        return "\n".join(lines), ADMIN_MENU_MARKUP

    if cmd == "/offline":
        off_devs = topology_service.list_devices(db, status="offline")
        return topology_service.format_offline_report(db, off_devs), ADMIN_MENU_MARKUP

    if cmd in ("/topologi", "/map"):
        devs = topology_service.list_devices(db)
        if not devs:
            return "Belum ada alat di Topologi Map. Buka menu Topologi & Map di web lalu klik Tarik atau kirim dari Binding.", ADMIN_MENU_MARKUP
        on_n = sum(1 for d in devs if d.status == "online")
        off_n = sum(1 for d in devs if d.status == "offline")
        unk_n = len(devs) - on_n - off_n
        routers_map = {r.id: r.name for r in db.scalars(select(Router))}
        lines = [
            f"🗺️ STATUS TOPOLOGI ({get_brand()['name']})",
            f"Total: {len(devs)} | 🟢 Online: {on_n} | 🔴 Offline: {off_n} | ⚪ Idle: {unk_n}",
            "",
        ]
        for d in devs[:25]:
            ico = "🟢" if d.status == "online" else ("🔴" if d.status == "offline" else "⚪")
            lat = f" ({d.latency_ms}ms)" if d.status == "online" and d.latency_ms else ""
            rname = routers_map.get(d.router_id, "-") if d.router_id else "-"
            lines.append(f"{ico} {d.name} [{d.ip_address}]{lat} · {rname}")
        return "\n".join(lines), ADMIN_MENU_MARKUP

    if cmd == "/scan":
        res = topology_service.scan_all_devices(db, notify_admin=False, user=user)
        off_devs = topology_service.list_devices(db, status="offline")
        header = f"🔄 Scan Topologi Selesai\nTotal: {res['total']} | 🟢 Online: {res['online']} | 🔴 Offline: {res['offline']}"
        if off_devs:
            return header + "\n\n" + topology_service.format_offline_report(db, off_devs), ADMIN_MENU_MARKUP
        return header + "\nSemua alat dalam kondisi ONLINE.", ADMIN_MENU_MARKUP

    if cmd in ("/tunggakan", "/belumbayar"):
        return _format_tunggakan(db), ADMIN_MENU_MARKUP

    if cmd == "/lunas":
        return _format_lunas(db), ADMIN_MENU_MARKUP

    if cmd == "/voucher" and not arg:
        avail = db.scalar(select(func.count(HotspotVoucher.id)).where(HotspotVoucher.status == "available")) or 0
        sold = db.scalar(select(func.count(HotspotVoucher.id)).where(HotspotVoucher.status == "sold")) or 0
        return (
            f"🎫 STOK VOUCHER HOTSPOT ({get_brand()['name']})\n"
            f"• Tersedia (Available): {avail} voucher\n"
            f"• Terjual (Sold): {sold} voucher\n\n"
            "Ketik `/voucher 5` untuk membuat 5 voucher baru.",
            ADMIN_MENU_MARKUP,
        )

    if cmd == "/approve" and arg.isdigit():
        entry = db.get(AICommandLog, int(arg))
        if not entry:
            return f"Log AI #{arg} tidak ditemukan.", None
        res = approve_ai_command(db, entry, approver_user=user, approver_telegram_id=tg_user.telegram_user_id)
        return f"[APPROVED #{res.id}] {res.result_text}", None

    if cmd == "/reject" and arg.isdigit():
        entry = db.get(AICommandLog, int(arg))
        if not entry:
            return f"Log AI #{arg} tidak ditemukan.", None
        res = reject_ai_command(db, entry, approver_user=user, approver_telegram_id=tg_user.telegram_user_id)
        return f"[REJECTED #{res.id}] {res.result_text}", None

    mapping = {
        "/dashboard": "dashboard",
        "/pendapatan": "tampilkan pendapatan hari ini",
        "/pelanggan": f"cari pelanggan {arg}" if arg else "dashboard",
        "/invoice": f"invoice {arg}" if arg else "berapa pelanggan yang belum membayar",
        "/router": f"cek router {arg}".strip(),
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
        return f"{entry.result_text}\nKetik /approve {entry.id} untuk menyetujui atau /reject {entry.id} untuk menolak.", None
    return entry.result_text or "Selesai.", ADMIN_MENU_MARKUP


# --------------------------------------------------------------------------- Background Long-Polling (works on localhost & STB!)
_poll_thread: threading.Thread | None = None
_poll_stop = threading.Event()


def _polling_loop() -> None:
    from app.database import session_scope

    offset = 0
    webhook_cleared_for: str = ""
    while not _poll_stop.is_set():
        try:
            with session_scope() as db:
                token = get_bot_token(db)
                mode = settings_service.get_setting(db, "telegram_mode", "polling").strip().lower()
                wh_url = settings_service.get_setting(db, "telegram_webhook_url", "").strip()
            # Only poll when token exists and mode is polling (or no public HTTPS webhook configured)
            if not token or (mode == "webhook" and wh_url.startswith("https://")):
                _poll_stop.wait(4.0)
                continue

            if webhook_cleared_for != token:
                try:
                    httpx.post(f"https://api.telegram.org/bot{token}/deleteWebhook", json={"drop_pending_updates": False}, timeout=10)
                except Exception:
                    pass
                webhook_cleared_for = token

            resp = httpx.get(
                f"https://api.telegram.org/bot{token}/getUpdates",
                params={"offset": offset, "timeout": 15, "allowed_updates": '["message","callback_query"]'},
                timeout=22,
            )
            if resp.status_code != 200:
                _poll_stop.wait(5.0)
                continue
            data = resp.json()
            if not data.get("ok"):
                _poll_stop.wait(5.0)
                continue
            for upd in data.get("result") or []:
                uid = int(upd.get("update_id") or 0)
                if uid >= offset:
                    offset = uid + 1
                try:
                    with session_scope() as db:
                        res = handle_telegram_update(db, upd)
                        if res.get("chat_id") and res.get("reply"):
                            send_telegram_message_sync(
                                res["chat_id"],
                                res["reply"],
                                reply_markup=res.get("reply_markup"),
                                db=db,
                            )
                except Exception as exc:
                    log.warning("Telegram polling update error: %s", exc)
        except Exception as exc:
            log.debug("Telegram polling loop sleep after error: %s", exc)
            _poll_stop.wait(5.0)


def start_telegram_polling() -> None:
    global _poll_thread
    if get_settings().is_testing:
        return
    if _poll_thread is not None and _poll_thread.is_alive():
        return
    _poll_stop.clear()
    _poll_thread = threading.Thread(target=_polling_loop, name="telegram-polling", daemon=True)
    _poll_thread.start()
    log.info("Telegram Bot long-polling thread started")


def stop_telegram_polling() -> None:
    global _poll_thread
    _poll_stop.set()
    _poll_thread = None
