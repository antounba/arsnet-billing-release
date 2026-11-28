"""Package business logic."""
from __future__ import annotations

from fastapi import Request
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import HotspotBinding, HotspotVoucher, Invoice, Package, PPPoECustomer, User
from app.schemas.package import PackageForm
from app.services.audit_service import audit, diff
from app.services.customer_service import ServiceError
from app.utils.pagination import Page, paginate


def list_packages(db: Session, *, q: str = "", service_type: str = "", status: str = "",
                  page: int = 1, per_page: int = 15) -> Page[Package]:
    stmt = select(Package)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Package.name.ilike(like), Package.mikrotik_profile.ilike(like)))
    if service_type:
        stmt = stmt.where(Package.service_type == service_type)
    if status:
        stmt = stmt.where(Package.status == status)
    stmt = stmt.order_by(Package.service_type, Package.monthly_price, Package.voucher_price, Package.name)
    return paginate(db, stmt, page, per_page)


def active_packages(db: Session, service_type: str | None = None, include_id: int | None = None) -> list[Package]:
    stmt = select(Package).where(or_(Package.status == "active", Package.id == (include_id or -1)))
    if service_type:
        stmt = stmt.where(Package.service_type == service_type)
    return list(db.scalars(stmt.order_by(Package.name)))


def customer_counts(db: Session) -> dict[int, int]:
    rows = db.execute(select(PPPoECustomer.package_id, func.count()).group_by(PPPoECustomer.package_id))
    return {pid: n for pid, n in rows}


def _apply(pkg: Package, form: PackageForm) -> None:
    pkg.name = form.name
    pkg.service_type = form.service_type
    pkg.download_kbps = form.download_kbps
    pkg.upload_kbps = form.upload_kbps
    pkg.monthly_price = form.monthly_price
    pkg.voucher_price = form.voucher_price
    pkg.mikrotik_profile = form.mikrotik_profile
    pkg.queue_name = form.queue_name
    pkg.duration_minutes = form.duration_minutes if form.service_type == "hotspot" else None
    pkg.validity_minutes = form.validity_minutes if form.service_type == "hotspot" else None
    pkg.quota_mb = form.quota_mb if form.service_type == "hotspot" else None
    pkg.status = form.status
    pkg.description = form.description


def _snapshot(p: Package) -> dict:
    return {
        "name": p.name, "service_type": p.service_type, "download_kbps": p.download_kbps,
        "upload_kbps": p.upload_kbps, "monthly_price": str(p.monthly_price), "voucher_price": str(p.voucher_price),
        "mikrotik_profile": p.mikrotik_profile, "queue_name": p.queue_name, "duration_minutes": p.duration_minutes,
        "validity_minutes": p.validity_minutes, "quota_mb": p.quota_mb, "status": p.status,
    }


def _check_unique(db: Session, form: PackageForm, exclude_id: int | None) -> None:
    q = select(Package.id).where(func.lower(Package.name) == form.name.lower(), Package.service_type == form.service_type)
    if exclude_id:
        q = q.where(Package.id != exclude_id)
    if db.scalar(q):
        raise ServiceError("Nama paket sudah ada untuk jenis layanan ini", "name")


def create_package(db: Session, form: PackageForm, user: User, request: Request | None = None) -> Package:
    _check_unique(db, form, None)
    pkg = Package()
    _apply(pkg, form)
    db.add(pkg)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise ServiceError("Nama paket sudah ada") from exc
    audit(db, "package.create", f"Tambah paket {pkg.name}", user=user, request=request,
          entity_type="package", entity_id=pkg.id, changes=_snapshot(pkg))
    db.commit()
    return pkg


def update_package(db: Session, pkg: Package, form: PackageForm, user: User, request: Request | None = None) -> Package:
    if form.service_type != pkg.service_type and _is_used(db, pkg.id):
        raise ServiceError("Jenis layanan tidak bisa diubah karena paket sudah dipakai", "service_type")
    _check_unique(db, form, pkg.id)
    before = _snapshot(pkg)
    _apply(pkg, form)
    audit(db, "package.update", f"Ubah paket {pkg.name}", user=user, request=request,
          entity_type="package", entity_id=pkg.id, changes=diff(before, _snapshot(pkg)))
    db.commit()
    return pkg


def _is_used(db: Session, package_id: int) -> bool:
    for model, col in (
        (PPPoECustomer, PPPoECustomer.package_id),
        (HotspotVoucher, HotspotVoucher.package_id),
        (HotspotBinding, HotspotBinding.package_id),
        (Invoice, Invoice.package_id),
    ):
        if db.scalar(select(model.id).where(col == package_id).limit(1)):
            return True
    return False


def set_status(db: Session, pkg: Package, status: str, user: User, request: Request | None = None) -> Package:
    if status not in ("active", "inactive"):
        raise ServiceError("Status tidak valid")
    old = pkg.status
    pkg.status = status
    audit(db, "package.status", f"Status paket {pkg.name}: {old} → {status}", user=user, request=request,
          entity_type="package", entity_id=pkg.id)
    db.commit()
    return pkg


def delete_package(db: Session, pkg: Package, user: User, request: Request | None = None) -> None:
    if _is_used(db, pkg.id):
        raise ServiceError("Paket sudah dipakai pelanggan/voucher/invoice. Nonaktifkan paket agar histori tetap aman.")
    name, pid = pkg.name, pkg.id
    db.delete(pkg)
    audit(db, "package.delete", f"Hapus paket {name}", user=user, request=request, entity_type="package", entity_id=pid)
    db.commit()
