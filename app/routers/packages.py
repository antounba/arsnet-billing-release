"""Internet package management (CRUD)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import csrf_protect, require_permission
from app.models import Package, User
from app.schemas.package import PackageForm, format_minutes, split_minutes
from app.services import package_service
from app.services.customer_service import ServiceError
from app.templating import is_htmx, render
from app.utils.forms import parse_form
from app.utils.htmx import toast_response

router = APIRouter(prefix="/packages", dependencies=[Depends(csrf_protect)])

DURATION_PRESETS = [
    ("1 jam", 1, "hours"), ("3 jam", 3, "hours"), ("6 jam", 6, "hours"), ("12 jam", 12, "hours"),
    ("1 hari", 1, "days"), ("1 minggu", 1, "weeks"), ("1 bulan", 1, "months"),
]


def _get(db: Session, package_id: int) -> Package:
    p = db.get(Package, package_id)
    if p is None:
        raise HTTPException(404, "Paket tidak ditemukan")
    return p


def _values(p: Package) -> dict:
    dv, du = split_minutes(p.duration_minutes)
    vv, vu = split_minutes(p.validity_minutes)
    return {
        "name": p.name, "service_type": p.service_type,
        "download_mbps": f"{p.download_kbps / 1000:g}" if p.download_kbps else "",
        "upload_mbps": f"{p.upload_kbps / 1000:g}" if p.upload_kbps else "",
        "monthly_price": int(p.monthly_price or 0), "voucher_price": int(p.voucher_price or 0),
        "mikrotik_profile": p.mikrotik_profile, "queue_name": p.queue_name or "",
        "duration_value": dv or "", "duration_unit": du, "validity_value": vv or "", "validity_unit": vu if vv else "days",
        "quota_gb": f"{p.quota_mb / 1024:g}" if p.quota_mb else "",
        "quota_mb": p.quota_mb or "", "status": p.status, "description": p.description or "",
    }


def _ctx(package: Package | None, values: dict, errors: dict) -> dict:
    return {"package": package, "values": values, "errors": errors, "presets": DURATION_PRESETS}


@router.get("")
def list_page(request: Request, q: str = "", service_type: str = "", status: str = "", page: int = 1,
              user: User = Depends(require_permission("packages.view")), db: Session = Depends(get_db)):
    result = package_service.list_packages(db, q=q.strip()[:60], service_type=service_type, status=status, page=page)
    ctx = {
        "active_menu": "packages",
        "page": result,
        "filters": {"q": q, "service_type": service_type, "status": status},
        "usage": package_service.customer_counts(db),
        "format_minutes": format_minutes,
    }
    if is_htmx(request) and request.headers.get("HX-Target") == "package-table":
        return render(request, "packages/_table.html", ctx)
    return render(request, "packages/index.html", ctx)


@router.get("/new")
def new_form(request: Request, user: User = Depends(require_permission("packages.manage"))):
    return render(request, "packages/_form.html", _ctx(None, {"service_type": "pppoe", "status": "active",
                                                             "duration_unit": "hours", "validity_unit": "days"}, {}))


@router.post("")
async def create(request: Request, user: User = Depends(require_permission("packages.manage")), db: Session = Depends(get_db)):
    data = dict(await request.form())
    data.pop("csrf_token", None)
    form, errors = parse_form(PackageForm, data)
    if form:
        try:
            p = package_service.create_package(db, form, user, request)
            return toast_response(f"Paket {p.name} berhasil ditambahkan", events=["packagesChanged"])
        except ServiceError as e:
            errors = {e.field: e.message}
    return render(request, "packages/_form.html", _ctx(None, data, errors))


@router.get("/{package_id}/edit")
def edit_form(request: Request, package_id: int, user: User = Depends(require_permission("packages.manage")),
              db: Session = Depends(get_db)):
    p = _get(db, package_id)
    return render(request, "packages/_form.html", _ctx(p, _values(p), {}))


@router.post("/{package_id}/edit")
async def update(request: Request, package_id: int, user: User = Depends(require_permission("packages.manage")),
                 db: Session = Depends(get_db)):
    p = _get(db, package_id)
    data = dict(await request.form())
    data.pop("csrf_token", None)
    form, errors = parse_form(PackageForm, data)
    if form:
        try:
            package_service.update_package(db, p, form, user, request)
            return toast_response(f"Paket {p.name} berhasil diperbarui", events=["packagesChanged"])
        except ServiceError as e:
            db.rollback()
            p = _get(db, package_id)
            errors = {e.field: e.message}
    return render(request, "packages/_form.html", _ctx(p, data, errors))


@router.post("/{package_id}/status")
async def toggle_status(request: Request, package_id: int, user: User = Depends(require_permission("packages.manage")),
                        db: Session = Depends(get_db)):
    p = _get(db, package_id)
    new_status = "inactive" if p.status == "active" else "active"
    package_service.set_status(db, p, new_status, user, request)
    label = "diaktifkan" if new_status == "active" else "dinonaktifkan"
    return toast_response(f"Paket {p.name} {label}", events=["packagesChanged"], close_modal=False)


@router.post("/{package_id}/delete")
def delete(request: Request, package_id: int, user: User = Depends(require_permission("packages.manage")),
           db: Session = Depends(get_db)):
    p = _get(db, package_id)
    name = p.name
    try:
        package_service.delete_package(db, p, user, request)
    except ServiceError as e:
        return toast_response(e.message, "error", close_modal=False)
    return toast_response(f"Paket {name} dihapus", events=["packagesChanged"], close_modal=False)
