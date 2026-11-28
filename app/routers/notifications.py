"""WhatsApp Fonnte gateway settings, test connection, custom templates, visual designer & broadcast routes."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import csrf_protect, require_permission
from app.integrations.fonnte import FonnteClient
from app.models import NotificationJob, NotificationLog, User
from app.services import notification_service, settings_service
from app.services.audit_service import audit
from app.templating import get_brand, render
from app.utils.htmx import toast_response
from app.utils.timeutil import now

router = APIRouter(prefix="/notifications", dependencies=[Depends(csrf_protect)])


@router.get("")
def index(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    jobs = list(db.scalars(select(NotificationJob).order_by(NotificationJob.id.desc()).limit(40)))
    logs = list(db.scalars(select(NotificationLog).order_by(NotificationLog.id.desc()).limit(40)))
    cfg = settings_service.all_settings(db)
    client = FonnteClient(db=db)
    has_db_token = bool(settings_service.get_setting(db, "fonnte_token", "").strip())
    return render(
        request,
        "notifications/index.html",
        {
            "active_menu": "notifications",
            "jobs": jobs,
            "logs": logs,
            "cfg": cfg,
            "fonnte_configured": client.is_configured,
            "has_fonnte_token": has_db_token or client.is_configured,
        },
    )


@router.post("/gateway")
async def save_gateway(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    api_url = str(form.get("fonnte_api_url") or "https://api.fonnte.com/send").strip()
    if not api_url.startswith(("http://", "https://")):
        return toast_response("URL API Gateway harus diawali https:// atau http://", "error", close_modal=False)
    country_code = "".join(ch for ch in str(form.get("fonnte_country_code") or "62") if ch.isdigit())[:4] or "62"
    gateway_phone = "".join(ch for ch in str(form.get("fonnte_gateway_phone") or "") if ch.isdigit() or ch == "+")[:20]
    new_token = str(form.get("fonnte_token") or "").strip()
    clear_token = str(form.get("clear_token") or "").lower() in ("true", "1", "on", "yes")

    settings_service.set_setting(db, "fonnte_api_url", api_url)
    settings_service.set_setting(db, "fonnte_country_code", country_code)
    settings_service.set_setting(db, "fonnte_gateway_phone", gateway_phone)
    if clear_token:
        settings_service.set_setting(db, "fonnte_token", "", is_secret=True)
    elif new_token:
        settings_service.set_setting(db, "fonnte_token", new_token, is_secret=True)

    audit(db, "notification.gateway_update", f"Perbarui pengaturan WA Gateway ({api_url})", user=user, request=request)
    db.commit()
    return toast_response("Pengaturan WhatsApp Gateway berhasil disimpan", close_modal=False, redirect="/notifications")


@router.post("/gateway/test")
async def test_gateway(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    target = str(form.get("test_phone") or "").strip() or settings_service.get_setting(db, "fonnte_gateway_phone", "").strip()
    clean_target = "".join(ch for ch in target if ch.isdigit() or ch == "+")
    if len(clean_target) < 8:
        return toast_response("Masukkan Nomor WA Gateway terlebih dahulu untuk tes koneksi", "warning", close_modal=False)

    brand = get_brand()
    ts = now()
    msg = (
        f"[TES KONEKSI {brand['name']}]\n"
        f"WhatsApp Gateway berhasil terhubung!\n"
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


@router.post("/process-queue")
def process_queue(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    res = notification_service.process_notification_queue(db)
    return toast_response(
        f"Antrean diproses: {res['sent']} terkirim, {res['failed']} gagal",
        "warning" if res["failed"] else "success",
        close_modal=False,
        redirect="/notifications",
    )


@router.post("/run-reminders")
def run_reminders(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    res = notification_service.schedule_due_reminders(db)
    return toast_response(
        f"Reminder dijadwalkan: {res['queued']} pesan baru dari {res['checked']} invoice terbuka",
        close_modal=False,
        redirect="/notifications",
    )


@router.post("/broadcast")
async def broadcast(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    kind = str(form.get("kind") or "outage")
    body = str(form.get("message") or "").strip()
    if len(body) < 5:
        return toast_response("Isi pesan minimal 5 karakter", "error", close_modal=False)
    n = notification_service.enqueue_broadcast(db, kind=kind, message_body=body, user=user)
    return toast_response(f"Broadcast masuk antrean untuk {n} pelanggan", close_modal=False, redirect="/notifications")


@router.post("/templates")
async def save_templates(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    keys = (
        "reminder_days",
        "reminder_hour",
        "tpl_invoice",
        "tpl_reminder",
        "tpl_paid",
        "tpl_voucher",
        "tpl_suspend",
        "tpl_reactivate",
        "tpl_outage",
        "tpl_maintenance",
    )
    for k in keys:
        if k in form:
            settings_service.set_setting(db, k, str(form.get(k) or "").strip())
    audit(db, "notification.templates_update", "Perbarui template pesan WA & jadwal reminder", user=user, request=request)
    db.commit()
    return toast_response("Semua template pesan WA berhasil disimpan", close_modal=False)


@router.post("/design")
async def save_design(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    str_keys = (
        "voucher_theme",
        "voucher_accent_color",
        "voucher_header_text",
        "voucher_footer_text",
        "voucher_width_mm",
        "receipt_theme",
        "receipt_accent_color",
        "receipt_title",
        "receipt_footer",
        "receipt_width_mm",
    )
    bool_keys = (
        "voucher_show_qr",
        "voucher_show_price",
        "voucher_show_duration",
        "voucher_show_quota",
        "receipt_show_qr",
        "receipt_show_address",
        "receipt_show_phone",
    )
    for k in str_keys:
        if k in form:
            settings_service.set_setting(db, k, str(form.get(k) or "").strip())
    for k in bool_keys:
        settings_service.set_setting(db, k, "true" if str(form.get(k) or "").lower() in ("true", "1", "on", "yes") else "false")
    audit(db, "design.update", "Perbarui desain visual Voucher & Kuitansi", user=user, request=request)
    db.commit()
    return toast_response("Desain Voucher & Kuitansi berhasil disimpan", close_modal=False)
