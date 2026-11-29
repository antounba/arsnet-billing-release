"""Application settings stored in SQLite (with optional Fernet encryption for secrets)."""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Setting
from app.security import decrypt_secret, encrypt_secret
from app.utils.timeutil import now

DEFAULT_SETTINGS: dict[str, str] = {
    "company_name": "",
    "company_tagline": "Smart Billing",
    "billing_grace_days": "3",
    "auto_billing_day": "1",
    "auto_suspend_enabled": "true",
    "auto_reactivate_enabled": "true",
    "reminder_days": "-7,-3,-1,1,3",
    "reminder_hour": "9",
    "company_address": "RT/RW Net Lokal",
    "company_phone": "",
    "receipt_footer": "Terima kasih telah menggunakan layanan kami.",
    "printer_ip": "",
    "printer_port": "9100",
    # WhatsApp Fonnte Gateway (token stored encrypted with is_secret=True)
    "fonnte_api_url": "https://api.fonnte.com/send",
    "fonnte_device_url": "https://api.fonnte.com/device",
    "fonnte_country_code": "62",
    "fonnte_gateway_phone": "",
    "fonnte_delay": "2-5",
    "wa_auto_invoice": "true",
    "wa_auto_paid": "true",
    "wa_auto_reminder": "true",
    "wa_auto_suspend": "true",
    "wa_auto_reactivate": "true",
    "admin_alert_phone": "",
    "topology_alert_enabled": "true",
    # Telegram Bot (token & webhook secret stored encrypted with is_secret=True)
    "telegram_mode": "polling",
    "telegram_webhook_url": "",
    "telegram_admin_chat_id": "",
    # WhatsApp Message Templates
    "tpl_invoice": "Halo {nama}, tagihan internet {company} periode {periode} sebesar {total} (No: {invoice}) jatuh tempo {jatuh_tempo}. Terima kasih.",
    "tpl_reminder": "Pengingat {company}: Tagihan {invoice} atas nama {nama} sebesar {sisa} jatuh tempo {jatuh_tempo}. Mohon segera lakukan pembayaran.",
    "tpl_paid": "Pembayaran DITERIMA! Terima kasih {nama}, tagihan {invoice} sebesar {nominal} telah LUNAS pada {tanggal}.",
    "tpl_voucher": "Voucher Hotspot {company}\nPaket: {paket}\nHarga: {harga}\nDurasi: {durasi}\nUsername: {username}\nPassword: {password}\nMasa berlaku: {berlaku}",
    "tpl_suspend": "[ISOLIR {company}] Halo {nama}, layanan internet Anda sementara dinonaktifkan karena tagihan {invoice} melewati jatuh tempo. Mohon lakukan pembayaran agar otomatis aktif kembali.",
    "tpl_reactivate": "[AKTIF KEMBALI {company}] Halo {nama}, terima kasih atas pembayarannya! Layanan internet Anda sudah aktif kembali.",
    "tpl_outage": "[INFO GANGGUAN {company}] {pesan}",
    "tpl_maintenance": "[INFO MAINTENANCE {company}] {pesan}",
    # Visual Voucher Design
    "voucher_theme": "classic",
    "voucher_accent_color": "#3B82F6",
    "voucher_header_text": "{company} HOTSPOT",
    "voucher_footer_text": "Terima kasih telah menggunakan layanan kami.",
    "voucher_show_qr": "true",
    "voucher_show_price": "true",
    "voucher_show_duration": "true",
    "voucher_show_quota": "true",
    "voucher_width_mm": "58",
    "voucher_layout": "vertical",
    "voucher_header_align": "center",
    "voucher_price_pos": "top_center",
    "voucher_padding_top": "4",
    "voucher_padding_x": "8",
    "voucher_font_scale": "100",
    "voucher_qr_size": "96",
    # Visual Receipt / Kuitansi Design
    "receipt_theme": "classic",
    "receipt_accent_color": "#0F172A",
    "receipt_title": "KUITANSI PEMBAYARAN",
    "receipt_show_qr": "true",
    "receipt_show_address": "true",
    "receipt_show_phone": "true",
    "receipt_width_mm": "58",
    "receipt_header_align": "center",
    "receipt_qr_pos": "bottom_center",
    "receipt_padding_top": "4",
    "receipt_font_scale": "100",
    "receipt_qr_size": "100",
}


def get_setting(db: Session, key: str, default: str | None = None) -> str:
    row = db.scalar(select(Setting).where(Setting.key == key))
    if row is None or row.value is None:
        return default if default is not None else DEFAULT_SETTINGS.get(key, "")
    if row.is_secret:
        try:
            return decrypt_secret(row.value) or ""
        except ValueError:
            return ""
    return row.value


def get_bool_setting(db: Session, key: str, default: bool = False) -> bool:
    val = get_setting(db, key, "true" if default else "false")
    return val.strip().lower() in {"1", "true", "yes", "on"}


def get_int_setting(db: Session, key: str, default: int = 0) -> int:
    try:
        return int(get_setting(db, key, str(default)))
    except ValueError:
        return default


def set_setting(db: Session, key: str, value: str | None, *, is_secret: bool = False, commit: bool = False) -> Setting:
    row = db.scalar(select(Setting).where(Setting.key == key))
    stored = encrypt_secret(value) if (is_secret and value) else value
    if row is None:
        row = Setting(key=key, value=stored, is_secret=is_secret, updated_at=now())
        db.add(row)
    else:
        row.value = stored
        row.is_secret = is_secret
        row.updated_at = now()
    if commit:
        db.commit()
    return row


def all_settings(db: Session) -> dict[str, str]:
    out = dict(DEFAULT_SETTINGS)
    for row in db.scalars(select(Setting)):
        if not row.is_secret and row.value is not None:
            out[row.key] = row.value
    return out


def reminder_offsets(db: Session) -> list[int]:
    raw = get_setting(db, "reminder_days", "-7,-3,-1,1,3")
    res: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            res.append(int(part))
        except ValueError:
            pass
    return res or [-7, -3, -1, 1, 3]
