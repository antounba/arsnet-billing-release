"""Settings, Users RBAC, SQLite Backup/Restore and Audit Log routes."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import csrf_protect, require_permission
from app.migrations import create_user
from app.models import AuditLog, Role, User
from app.services import backup_service, license_service, settings_service, update_service
from app.services.audit_service import audit
from app.templating import get_brand, invalidate_brand_cache, render
from app.utils.htmx import toast_response
from app.utils.pagination import paginate

router = APIRouter(dependencies=[Depends(csrf_protect)])


@router.get("/settings")
def settings_page(request: Request, user: User = Depends(require_permission("settings.manage")), db: Session = Depends(get_db)):
    cfg = settings_service.all_settings(db)
    if not cfg.get("company_name"):
        cfg["company_name"] = get_brand()["name"]
    users = list(db.scalars(select(User).order_by(User.id))) if user.has_permission("users.manage") else []
    roles = list(db.scalars(select(Role).order_by(Role.id))) if user.has_permission("users.manage") else []
    return render(
        request,
        "system/settings.html",
        {
            "active_menu": "settings",
            "cfg": cfg,
            "users": users,
            "roles": roles,
            "license_info": license_service.get_active_license(db),
            "update_info": update_service.get_update_status_summary(),
        },
    )


@router.post("/settings")
async def save_settings(request: Request, user: User = Depends(require_permission("settings.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    keys = (
        "company_name",
        "company_tagline",
        "billing_grace_days",
        "auto_billing_day",
        "auto_suspend_enabled",
        "auto_reactivate_enabled",
        "company_address",
        "company_phone",
        "receipt_footer",
        "printer_ip",
        "printer_port",
    )
    for k in keys:
        if k in ("auto_suspend_enabled", "auto_reactivate_enabled"):
            val = "true" if str(form.get(k) or "").lower() in ("1", "true", "on", "yes") else "false"
        else:
            val = str(form.get(k) or "").strip()
        settings_service.set_setting(db, k, val)
    audit(db, "settings.update", "Perbarui pengaturan identitas usaha & billing", user=user, request=request)
    db.commit()
    invalidate_brand_cache()
    return toast_response("Pengaturan usaha & billing berhasil disimpan", close_modal=False, redirect="/settings")


@router.post("/settings/license")
async def activate_license(request: Request, user: User = Depends(require_permission("settings.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    key = str(form.get("license_key") or "").strip()
    info = license_service.activate_license(db, key)
    if not info["valid"]:
        return toast_response(info["message"], "error", close_modal=False)
    audit(db, "license.activate", f"Aktivasi lisensi: {info['payload'].get('licensee', '-')}", user=user, request=request, commit=True)
    return toast_response(info["message"], close_modal=False, redirect="/settings")


@router.post("/settings/update/check")
def check_update(request: Request, user: User = Depends(require_permission("settings.manage"))):
    info = update_service.check_for_updates()
    return render(request, "system/_update_status.html", {"u": info})


@router.post("/settings/update/apply")
def apply_update(request: Request, user: User = Depends(require_permission("users.manage")), db: Session = Depends(get_db)):
    ok, msg = update_service.apply_update(db, user=user)
    return toast_response(msg, "success" if ok else "error", close_modal=False)


@router.post("/settings/users")
async def add_user(request: Request, user: User = Depends(require_permission("users.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    uname = str(form.get("username") or "").strip()
    pwd = str(form.get("password") or "")
    role = str(form.get("role") or "kasir")
    full_name = str(form.get("full_name") or "").strip()
    try:
        u = create_user(db, uname, pwd, role, full_name)
        audit(db, "user.create", f"Tambah user {u.username} ({role})", user=user, request=request, commit=True)
        return toast_response(f"User {u.username} berhasil ditambahkan", close_modal=False, redirect="/settings")
    except ValueError as exc:
        return toast_response(str(exc), "error", close_modal=False)


@router.get("/backups")
def backups_page(request: Request, user: User = Depends(require_permission("backups.manage"))):
    return render(
        request,
        "system/backups.html",
        {"active_menu": "backups", "backups": backup_service.list_backups()},
    )


@router.post("/backups/create")
def create_backup(request: Request, user: User = Depends(require_permission("backups.manage")), db: Session = Depends(get_db)):
    info = backup_service.create_backup(db, user=user)
    return toast_response(
        f"Backup {info['filename']} ({info['size_kb']} KB) berhasil & tervalidasi OK",
        close_modal=False,
        redirect="/backups",
    )


@router.get("/backups/download/{filename}")
def download_backup(filename: str, user: User = Depends(require_permission("backups.manage"))):
    path = backup_service.resolve_backup_path(filename)
    if path is None:
        raise HTTPException(404, "File backup tidak ditemukan")
    return FileResponse(path, filename=path.name, media_type="application/octet-stream")


@router.post("/backups/restore/{filename}")
def restore_backup(filename: str, request: Request, user: User = Depends(require_permission("backups.manage")), db: Session = Depends(get_db)):
    ok, msg = backup_service.restore_backup(filename, user=user)
    return toast_response(msg, "success" if ok else "error", close_modal=False, redirect="/backups" if ok else None)


@router.get("/audit")
def audit_page(
    request: Request,
    q: str = "",
    page: int = 1,
    user: User = Depends(require_permission("audit.view")),
    db: Session = Depends(get_db),
):
    stmt = select(AuditLog)
    if q:
        like = f"%{q.strip()[:60]}%"
        stmt = stmt.where((AuditLog.action.ilike(like)) | (AuditLog.description.ilike(like)) | (AuditLog.username.ilike(like)))
    stmt = stmt.order_by(AuditLog.id.desc())
    result = paginate(db, stmt, page, 25)
    return render(
        request,
        "system/audit.html",
        {"active_menu": "audit", "page": result, "filters": {"q": q}},
    )
