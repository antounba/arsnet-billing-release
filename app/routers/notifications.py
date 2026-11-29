"""WhatsApp Fonnte gateway settings, live device status, test send, custom templates, visual designer & broadcast routes."""
from __future__ import annotations

from html import escape

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import csrf_protect, require_permission
from app.integrations.fonnte import FonnteClient
from app.models import Customer, Invoice, NotificationJob, NotificationLog, User
from app.services import notification_service, settings_service
from app.services.audit_service import audit
from app.templating import get_brand, render
from app.utils.htmx import toast_response
from app.utils.timeutil import now

router = APIRouter(prefix="/notifications", dependencies=[Depends(csrf_protect)])

TEMPLATE_KEYS = (
    "tpl_voucher",
    "tpl_paid",
    "tpl_invoice",
    "tpl_reminder",
    "tpl_suspend",
    "tpl_reactivate",
    "tpl_outage",
    "tpl_maintenance",
)


@router.get("")
def index(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    jobs = list(db.scalars(select(NotificationJob).order_by(NotificationJob.id.desc()).limit(50)))
    logs = list(db.scalars(select(NotificationLog).order_by(NotificationLog.id.desc()).limit(50)))
    cfg = settings_service.all_settings(db)
    client = FonnteClient(db=db)
    has_db_token = bool(settings_service.get_setting(db, "fonnte_token", "").strip())

    stats = {
        "pending": db.scalar(select(func.count(NotificationJob.id)).where(NotificationJob.status == "pending")) or 0,
        "sent": db.scalar(select(func.count(NotificationJob.id)).where(NotificationJob.status == "sent")) or 0,
        "failed": db.scalar(select(func.count(NotificationJob.id)).where(NotificationJob.status == "failed")) or 0,
        "logs": db.scalar(select(func.count(NotificationLog.id))) or 0,
    }
    default_tpls = {k: settings_service.DEFAULT_SETTINGS.get(k, "") for k in TEMPLATE_KEYS}

    return render(
        request,
        "notifications/index.html",
        {
            "active_menu": "notifications",
            "jobs": jobs,
            "logs": logs,
            "cfg": cfg,
            "stats": stats,
            "default_tpls": default_tpls,
            "fonnte_configured": client.is_configured,
            "has_fonnte_token": has_db_token or client.is_configured,
        },
    )


@router.post("/gateway")
async def save_gateway(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    api_url = str(form.get("fonnte_api_url") or "https://api.fonnte.com/send").strip()
    device_url = str(form.get("fonnte_device_url") or "https://api.fonnte.com/device").strip()
    if not api_url.startswith(("http://", "https://")) or not device_url.startswith(("http://", "https://")):
        return toast_response("URL API Gateway harus diawali https:// atau http://", "error", close_modal=False)

    country_code = "".join(ch for ch in str(form.get("fonnte_country_code") or "62") if ch.isdigit())[:4] or "62"
    gateway_phone = "".join(ch for ch in str(form.get("fonnte_gateway_phone") or "") if ch.isdigit() or ch == "+")[:20]
    delay = "".join(ch for ch in str(form.get("fonnte_delay") or "2-5") if ch.isdigit() or ch == "-")[:10] or "2-5"
    new_token = str(form.get("fonnte_token") or "").strip()
    clear_token = str(form.get("clear_token") or "").lower() in ("true", "1", "on", "yes")

    settings_service.set_setting(db, "fonnte_api_url", api_url)
    settings_service.set_setting(db, "fonnte_device_url", device_url)
    settings_service.set_setting(db, "fonnte_country_code", country_code)
    settings_service.set_setting(db, "fonnte_gateway_phone", gateway_phone)
    settings_service.set_setting(db, "fonnte_delay", delay)

    for flag in ("wa_auto_invoice", "wa_auto_paid", "wa_auto_reminder", "wa_auto_suspend", "wa_auto_reactivate"):
        val = "true" if str(form.get(flag) or "").lower() in ("true", "1", "on", "yes") else "false"
        settings_service.set_setting(db, flag, val)

    if clear_token:
        settings_service.set_setting(db, "fonnte_token", "", is_secret=True)
    elif new_token:
        settings_service.set_setting(db, "fonnte_token", new_token, is_secret=True)

    audit(db, "notification.gateway_update", f"Perbarui pengaturan WA Gateway ({api_url})", user=user, request=request)
    db.commit()
    return toast_response("Pengaturan WhatsApp Gateway berhasil disimpan", close_modal=False, redirect="/notifications")


@router.post("/gateway/device-status")
def check_device_status(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    client = FonnteClient(db=db)
    res = client.check_device_status()
    cls = (
        "border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300"
        if res.ok
        else ("border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-300" if res.simulation else "border-rose-500/30 bg-rose-500/10 text-rose-700 dark:text-rose-300")
    )
    badge = "TERHUBUNG" if res.ok else ("SIMULASI" if res.simulation else "GAGAL")
    html = (
        f'<div class="rounded-xl border {cls} p-3 text-xs space-y-1">'
        f'<div class="font-bold">Status Device Fonnte: {badge}</div>'
        f'<div class="break-words">{escape(res.detail)}</div>'
        f'</div>'
    )
    return Response(content=html, media_type="text/html")


@router.post("/gateway/test")
async def test_gateway(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    target = str(form.get("test_phone") or "").strip() or settings_service.get_setting(db, "fonnte_gateway_phone", "").strip()
    clean_target = "".join(ch for ch in target if ch.isdigit() or ch == "+")
    if len(clean_target) < 8:
        return toast_response("Masukkan Nomor WA tujuan (min 8 digit) untuk tes koneksi", "warning", close_modal=False)

    brand = get_brand()
    ts = now()
    custom_msg = str(form.get("test_message") or "").strip()
    msg = custom_msg or (
        f"[TES KONEKSI {brand['name']}]\n"
        f"WhatsApp Gateway Fonnte berhasil terhubung!\n"
        f"Waktu: {ts.strftime('%d/%m/%Y %H:%M:%S')}"
    )
    client = FonnteClient(db=db)
    res = client.send_message(clean_target, msg)

    db.add(
        NotificationLog(
            job_id=None,
            channel="whatsapp",
            recipient=clean_target[:60],
            status="sent" if res.ok else "failed",
            response=(res.detail or "")[:500],
            created_at=ts,
        )
    )
    audit(
        db,
        "notification.gateway_test",
        f"Tes koneksi WA Gateway ke {clean_target}: {'OK' if res.ok else 'GAGAL'} ({res.detail[:100]})",
        user=user,
        request=request,
    )
    db.commit()

    if res.ok and res.simulation:
        return toast_response(f"Mode Simulasi: {res.detail}", "warning", close_modal=False)
    if res.ok:
        return toast_response(f"Tes koneksi BERHASIL! Pesan terkirim ke {clean_target} ({res.detail})", "success", close_modal=False)
    return toast_response(f"Tes koneksi GAGAL: {res.detail}", "error", close_modal=False)


@router.post("/send-manual")
async def send_manual(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    target = "".join(ch for ch in str(form.get("phone") or "") if ch.isdigit() or ch == "+")
    msg = str(form.get("message") or "").strip()
    if len(target) < 8:
        return toast_response("Nomor WA tidak valid (minimal 8 digit)", "error", close_modal=False)
    if len(msg) < 2:
        return toast_response("Isi pesan tidak boleh kosong", "error", close_modal=False)

    ts = now()
    client = FonnteClient(db=db)
    res = client.send_message(target, msg)
    db.add(
        NotificationLog(
            job_id=None,
            channel="whatsapp",
            recipient=target[:60],
            status="sent" if res.ok else "failed",
            response=(res.detail or "")[:500],
            created_at=ts,
        )
    )
    audit(db, "notification.manual", f"Kirim WA manual ke {target} ({'OK' if res.ok else 'GAGAL'})", user=user, request=request)
    db.commit()
    if res.ok:
        return toast_response(f"Pesan WA terkirim ke {target} ({res.detail})", "success", close_modal=False, redirect="/notifications#broadcast")
    return toast_response(f"Gagal mengirim WA: {res.detail}", "error", close_modal=False)


@router.post("/process-queue")
def process_queue(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    res = notification_service.process_notification_queue(db)
    return toast_response(
        f"Antrean diproses: {res['sent']} terkirim, {res['failed']} gagal",
        "warning" if res["failed"] else "success",
        close_modal=False,
        redirect="/notifications#broadcast",
    )


@router.post("/retry-failed")
def retry_failed(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    failed_jobs = list(db.scalars(select(NotificationJob).where(NotificationJob.status == "failed")))
    for j in failed_jobs:
        j.status = "pending"
        j.attempts = 0
        j.next_run_at = now()
        j.last_error = None
    audit(db, "notification.retry", f"Reset {len(failed_jobs)} antrean gagal untuk dikirim ulang", user=user, request=request)
    db.commit()
    return toast_response(f"{len(failed_jobs)} pesan gagal dijadwalkan ulang", close_modal=False, redirect="/notifications#broadcast")


@router.post("/clear-logs")
def clear_logs(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    db.execute(delete(NotificationLog))
    audit(db, "notification.clear_logs", "Bersihkan log pengiriman notifikasi", user=user, request=request)
    db.commit()
    return toast_response("Log pengiriman notifikasi dibersihkan", close_modal=False, redirect="/notifications#broadcast")


@router.post("/run-reminders")
def run_reminders(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    res = notification_service.schedule_due_reminders(db)
    return toast_response(
        f"Reminder dijadwalkan: {res['queued']} pesan baru dari {res['checked']} invoice terbuka",
        close_modal=False,
        redirect="/notifications#broadcast",
    )


@router.post("/broadcast")
async def broadcast(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    kind = str(form.get("kind") or "outage")
    audience = str(form.get("audience") or "all")
    body = str(form.get("message") or "").strip()
    if len(body) < 5:
        return toast_response("Isi pesan minimal 5 karakter", "error", close_modal=False)

    if audience == "unpaid":
        unpaid_cids = set(
            db.scalars(
                select(Invoice.customer_id).where(
                    Invoice.customer_id.is_not(None),
                    Invoice.status.in_(("unpaid", "partial", "overdue")),
                )
            )
        )
        customers = (
            list(db.scalars(select(Customer).where(Customer.id.in_(unpaid_cids), Customer.phone.is_not(None))))
            if unpaid_cids
            else []
        )
        brand = get_brand()["name"]
        count = 0
        for c in customers:
            if not c.phone:
                continue
            notification_service.enqueue_notification(
                db,
                channel="whatsapp",
                recipient=c.phone,
                message=f"[{brand}] Halo {c.name},\n{body}",
                template_code="broadcast_unpaid",
                customer_id=c.id,
                commit=False,
            )
            count += 1
        audit(db, "notification.broadcast", f"Broadcast pelanggan menunggak ke {count} pelanggan", user=user, request=request)
        db.commit()
        return toast_response(f"Broadcast masuk antrean untuk {count} pelanggan menunggak", close_modal=False, redirect="/notifications#broadcast")

    n = notification_service.enqueue_broadcast(db, kind=kind, message_body=body, user=user)
    return toast_response(f"Broadcast masuk antrean untuk {n} pelanggan aktif", close_modal=False, redirect="/notifications#broadcast")


@router.post("/templates")
async def save_templates(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    keys = ("reminder_days", "reminder_hour", *TEMPLATE_KEYS)
    for k in keys:
        if k in form:
            settings_service.set_setting(db, k, str(form.get(k) or "").strip())
    audit(db, "notification.templates_update", "Perbarui template pesan WA & jadwal reminder", user=user, request=request)
    db.commit()
    return toast_response("Semua template pesan WA berhasil disimpan", close_modal=False)


@router.post("/design")
async def save_design(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    from app.routers.design_studio import save_design_form

    form = await request.form()
    save_design_form(db, form, user, request)
    return toast_response("Desain Voucher & Kuitansi berhasil disimpan", close_modal=False)
