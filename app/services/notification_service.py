"""Notification queue, WhatsApp Fonnte templates, reminders and broadcast service."""
from __future__ import annotations

import logging
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.integrations.fonnte import FonnteClient
from app.models import Customer, HotspotVoucher, Invoice, NotificationJob, NotificationLog, Payment, TelegramUser, User
from app.services import settings_service, voucher_service
from app.services.audit_service import audit
from app.templating import rupiah
from app.utils.timeutil import now, today

log = logging.getLogger(__name__)


def _render_tpl(template: str, variables: dict) -> str:
    class _SafeDict(dict):
        def __missing__(self, key):
            return "{" + key + "}"

    return template.format_map(_SafeDict(**variables))


def enqueue_notification(
    db: Session,
    *,
    channel: str,
    recipient: str,
    message: str,
    template_code: str | None = None,
    customer_id: int | None = None,
    invoice_id: int | None = None,
    dedupe_key: str | None = None,
    attachment_path: str | None = None,
    commit: bool = True,
) -> NotificationJob | None:
    if not recipient:
        return None
    if dedupe_key:
        existing = db.scalar(select(NotificationJob).where(NotificationJob.dedupe_key == dedupe_key))
        if existing:
            return existing
    job = NotificationJob(
        channel=channel,
        recipient=recipient[:60],
        template_code=template_code,
        message=message,
        attachment_path=attachment_path,
        customer_id=customer_id,
        invoice_id=invoice_id,
        dedupe_key=dedupe_key,
        status="pending",
        next_run_at=now(),
    )
    db.add(job)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        return None
    if commit:
        db.commit()
    return job


def enqueue_payment_receipt(db: Session, invoice: Invoice, payment: Payment) -> NotificationJob | None:
    customer = db.get(Customer, invoice.customer_id) if invoice.customer_id else None
    phone = (customer.phone if customer else None) or invoice.buyer_phone
    if not phone:
        return None
    tpl = settings_service.get_setting(db, "tpl_paid")
    msg = _render_tpl(
        tpl,
        {
            "company": get_settings().company_name,
            "nama": customer.name if customer else (invoice.buyer_name or "Pelanggan"),
            "invoice": invoice.invoice_number,
            "nominal": rupiah(payment.amount),
            "tanggal": (payment.paid_at or now()).strftime("%d/%m/%Y %H:%M"),
        },
    )
    return enqueue_notification(
        db,
        channel="whatsapp",
        recipient=phone,
        message=msg,
        template_code="paid",
        customer_id=invoice.customer_id,
        invoice_id=invoice.id,
        dedupe_key=f"paid:{payment.id}",
    )


def send_voucher_whatsapp(
    db: Session,
    voucher: HotspotVoucher,
    phone: str,
    *,
    user: User | None = None,
) -> tuple[bool, str]:
    """Send a single Hotspot voucher immediately via WhatsApp Fonnte and log the result."""
    clean_phone = "".join(ch for ch in (phone or "") if ch.isdigit() or ch == "+").strip()
    if len(clean_phone) < 8:
        return False, "Nomor WhatsApp tidak valid (minimal 8 digit)."

    from app.schemas.package import format_minutes, format_quota
    from app.templating import get_brand

    tpl = settings_service.get_setting(db, "tpl_voucher")
    msg = _render_tpl(
        tpl,
        {
            "company": get_brand()["name"],
            "paket": voucher.hotspot_profile,
            "harga": rupiah(voucher.price),
            "durasi": format_minutes(voucher.duration_minutes),
            "kuota": format_quota(voucher.quota_mb) or "Unlimited",
            "username": voucher.username,
            "password": voucher_service.reveal_password(voucher),
            "berlaku": voucher.valid_until.strftime("%d/%m/%Y") if voucher.valid_until else "-",
        },
    )
    ts = now()
    job = NotificationJob(
        channel="whatsapp",
        recipient=clean_phone[:60],
        template_code="voucher_manual",
        message=msg,
        status="pending",
        attempts=1,
        next_run_at=ts,
    )
    db.add(job)
    db.flush()

    fonnte = FonnteClient(db=db)
    res = fonnte.send_message(clean_phone, msg)
    db.add(
        NotificationLog(
            job_id=job.id,
            channel="whatsapp",
            recipient=clean_phone[:60],
            status="sent" if res.ok else "failed",
            response=(res.detail or "")[:500],
            created_at=ts,
        )
    )
    if res.ok:
        job.status = "sent"
        job.sent_at = ts
        job.last_error = None
    else:
        job.status = "failed"
        job.last_error = (res.detail or "")[:500]

    audit(
        db,
        "voucher.whatsapp",
        f"Kirim voucher {voucher.username} ke WA {clean_phone} ({'OK' if res.ok else 'GAGAL'})",
        user=user,
        entity_type="voucher",
        entity_id=voucher.id,
    )
    db.commit()
    if res.ok:
        return True, f"Voucher {voucher.username} berhasil dikirim ke WA {clean_phone}"
    return False, f"Gagal mengirim WA Fonnte: {res.detail}"


def enqueue_voucher_delivery(db: Session, invoice: Invoice, vouchers: list[HotspotVoucher]) -> list[NotificationJob]:
    phone = invoice.buyer_phone
    if not phone or not vouchers:
        return []
    tpl = settings_service.get_setting(db, "tpl_voucher")
    jobs: list[NotificationJob] = []
    for v in vouchers:
        msg = _render_tpl(
            tpl,
            {
                "company": get_settings().company_name,
                "paket": v.hotspot_profile,
                "username": v.username,
                "password": voucher_service.reveal_password(v),
                "berlaku": v.valid_until.strftime("%d/%m/%Y") if v.valid_until else "-",
            },
        )
        j = enqueue_notification(
            db,
            channel="whatsapp",
            recipient=phone,
            message=msg,
            template_code="voucher",
            invoice_id=invoice.id,
            dedupe_key=f"voucher:{v.id}",
        )
        if j:
            jobs.append(j)
    return jobs


def schedule_due_reminders(db: Session) -> dict[str, int]:
    """Queue H-7, H-3, H-1, H+1, H+3 reminders without duplicating per invoice & offset."""
    d = today()
    offsets = settings_service.reminder_offsets(db)
    tpl = settings_service.get_setting(db, "tpl_reminder")
    company = get_settings().company_name

    open_invoices = list(
        db.scalars(
            select(Invoice).where(
                Invoice.customer_id.is_not(None),
                Invoice.status.in_(("unpaid", "partial", "overdue")),
            )
        )
    )
    queued = 0
    for inv in open_invoices:
        delta = (d - inv.due_date).days  # negative = before due, positive = after due
        if delta not in offsets:
            continue
        cust = db.get(Customer, inv.customer_id)
        if not cust or not cust.phone or cust.status == "inactive":
            continue
        label = f"H{delta:+d}" if delta != 0 else "H0"
        dedupe = f"reminder:{label}:{inv.invoice_number}"
        if db.scalar(select(NotificationJob.id).where(NotificationJob.dedupe_key == dedupe)):
            continue
        msg = _render_tpl(
            tpl,
            {
                "company": company,
                "nama": cust.name,
                "invoice": inv.invoice_number,
                "sisa": rupiah(inv.outstanding),
                "jatuh_tempo": inv.due_date.strftime("%d/%m/%Y"),
                "periode": inv.period or "-",
            },
        )
        j = enqueue_notification(
            db,
            channel="whatsapp",
            recipient=cust.phone,
            message=msg,
            template_code=f"reminder_{label}",
            customer_id=cust.id,
            invoice_id=inv.id,
            dedupe_key=dedupe,
            commit=False,
        )
        if j:
            queued += 1
    db.commit()
    return {"checked": len(open_invoices), "queued": queued}


def enqueue_broadcast(
    db: Session,
    *,
    kind: str,
    message_body: str,
    user: User | None = None,
) -> int:
    tpl_key = "tpl_outage" if kind == "outage" else "tpl_maintenance"
    tpl = settings_service.get_setting(db, tpl_key)
    msg = _render_tpl(tpl, {"company": get_settings().company_name, "pesan": message_body.strip()})
    customers = list(
        db.scalars(select(Customer).where(Customer.status != "inactive", Customer.phone.is_not(None)))
    )
    count = 0
    for c in customers:
        if not c.phone:
            continue
        enqueue_notification(
            db,
            channel="whatsapp",
            recipient=c.phone,
            message=msg,
            template_code=kind,
            customer_id=c.id,
            commit=False,
        )
        count += 1
    audit(db, "notification.broadcast", f"Broadcast {kind} ke {count} pelanggan", user=user)
    db.commit()
    return count


def process_notification_queue(db: Session, limit: int = 50) -> dict[str, int]:
    """Send pending notification jobs via Fonnte (WhatsApp) or Telegram Bot."""
    ts = now()
    jobs = list(
        db.scalars(
            select(NotificationJob)
            .where(
                NotificationJob.status == "pending",
                (NotificationJob.next_run_at.is_(None)) | (NotificationJob.next_run_at <= ts),
            )
            .order_by(NotificationJob.id)
            .limit(limit)
        )
    )
    fonnte = FonnteClient()
    sent = failed = 0
    for job in jobs:
        job.attempts += 1
        ok = False
        detail = ""
        if job.channel == "whatsapp":
            res = fonnte.send_message(job.recipient, job.message, attachment_path=job.attachment_path)
            ok, detail = res.ok, res.detail
        elif job.channel == "telegram":
            from app.integrations.telegram.bot import send_telegram_message_sync

            ok, detail = send_telegram_message_sync(job.recipient, job.message)
        else:
            ok, detail = False, f"Channel {job.channel} tidak didukung"

        db.add(
            NotificationLog(
                job_id=job.id,
                channel=job.channel,
                recipient=job.recipient,
                status="sent" if ok else "failed",
                response=detail[:500],
                created_at=now(),
            )
        )
        if ok:
            job.status = "sent"
            job.sent_at = now()
            job.last_error = None
            sent += 1
        else:
            job.last_error = detail[:500]
            if job.attempts >= job.max_attempts:
                job.status = "failed"
            else:
                job.next_run_at = ts + timedelta(minutes=5 * job.attempts)
            failed += 1
    db.commit()
    return {"processed": len(jobs), "sent": sent, "failed": failed}
