"""WhatsApp Fonnte gateway, notification queue, templates and broadcast routes."""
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
from app.templating import render
from app.utils.htmx import toast_response

router = APIRouter(prefix="/notifications", dependencies=[Depends(csrf_protect)])


@router.get("")
def index(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    jobs = list(db.scalars(select(NotificationJob).order_by(NotificationJob.id.desc()).limit(40)))
    logs = list(db.scalars(select(NotificationLog).order_by(NotificationLog.id.desc()).limit(40)))
    cfg = settings_service.all_settings(db)
    fonnte_configured = FonnteClient().is_configured
    return render(
        request,
        "notifications/index.html",
        {
            "active_menu": "notifications",
            "jobs": jobs,
            "logs": logs,
            "cfg": cfg,
            "fonnte_configured": fonnte_configured,
        },
    )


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
    keys = ("reminder_days", "reminder_hour", "tpl_invoice", "tpl_reminder", "tpl_paid", "tpl_voucher", "tpl_outage", "tpl_maintenance")
    for k in keys:
        if k in form:
            settings_service.set_setting(db, k, str(form.get(k) or "").strip())
    audit(db, "notification.templates_update", "Perbarui template pesan & jadwal reminder", user=user, request=request)
    db.commit()
    return toast_response("Template pesan & pengaturan reminder disimpan", close_modal=False)
