"""Hotspot voucher generation, management and CSV export."""
from __future__ import annotations

import csv
import io
import secrets
import string
from datetime import timedelta
from decimal import Decimal

from fastapi import Request
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.integrations.mikrotik import MikroTikError, get_mikrotik_client
from app.models import HotspotVoucher, Package, Router, User
from app.schemas.hotspot import VoucherBatchForm
from app.security import decrypt_secret, encrypt_secret
from app.services import router_service
from app.services.audit_service import audit
from app.services.customer_service import ServiceError
from app.utils.pagination import Page, paginate
from app.utils.timeutil import now

ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"


def _rand_code(length: int) -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def list_vouchers(
    db: Session,
    *,
    q: str = "",
    status: str = "",
    batch_code: str = "",
    router_id: int | None = None,
    package_id: int | None = None,
    page: int = 1,
    per_page: int = 20,
) -> Page[HotspotVoucher]:
    stmt = select(HotspotVoucher)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(
            or_(
                HotspotVoucher.username.ilike(like),
                HotspotVoucher.batch_code.ilike(like),
                HotspotVoucher.sold_to.ilike(like),
                HotspotVoucher.comment.ilike(like),
            )
        )
    if status:
        stmt = stmt.where(HotspotVoucher.status == status)
    if batch_code:
        stmt = stmt.where(HotspotVoucher.batch_code == batch_code)
    if router_id:
        stmt = stmt.where(HotspotVoucher.router_id == router_id)
    if package_id:
        stmt = stmt.where(HotspotVoucher.package_id == package_id)
    stmt = stmt.order_by(HotspotVoucher.id.desc())
    return paginate(db, stmt, page, per_page)


def distinct_batches(db: Session, limit: int = 30) -> list[str]:
    rows = db.scalars(
        select(HotspotVoucher.batch_code).distinct().order_by(HotspotVoucher.batch_code.desc()).limit(limit)
    )
    return list(rows)


def generate_batch(
    db: Session,
    form: VoucherBatchForm,
    user: User | None = None,
    request: Request | None = None,
    *,
    invoice_id: int | None = None,
    sold_to: str | None = None,
    initial_status: str = "available",
) -> tuple[str, list[HotspotVoucher], int]:
    """Generate a batch of unique Hotspot vouchers and push to MikroTik (or queue if offline)."""
    pkg = db.get(Package, form.package_id) if form.package_id else None
    if form.package_id and (pkg is None or pkg.service_type != "hotspot"):
        raise ServiceError("Paket Hotspot tidak ditemukan", "package_id")

    router = db.get(Router, form.router_id) if form.router_id else None
    if form.router_id and router is None:
        raise ServiceError("Router tidak ditemukan", "router_id")

    profile = form.hotspot_profile or (pkg.mikrotik_profile if pkg else "default") or "default"
    price = form.price if form.price > 0 else (pkg.voucher_price if pkg else Decimal(0))
    duration_min = form.duration_minutes or (pkg.duration_minutes if pkg else None)
    quota_mb = form.quota_mb or (pkg.quota_mb if pkg else None)
    rate_limit = form.rate_limit or (pkg.rate_limit if pkg else None)

    ts = now()
    batch_code = f"VCH-{ts.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2).upper()}"
    valid_until = ts + timedelta(days=form.valid_days) if form.valid_days else None

    existing_usernames = set(
        db.scalars(select(HotspotVoucher.username).where(HotspotVoucher.router_id == form.router_id))
    )

    created: list[HotspotVoucher] = []
    synced_count = 0
    for _ in range(form.qty):
        for _attempt in range(30):
            uname = f"{form.prefix}{_rand_code(form.code_length)}"
            if uname not in existing_usernames:
                existing_usernames.add(uname)
                break
        else:
            raise ServiceError("Gagal menghasilkan kode voucher unik. Perpanjang panjang kode.")

        pwd = uname if form.same_user_pass else _rand_code(form.code_length)
        v = HotspotVoucher(
            batch_code=batch_code,
            router_id=form.router_id,
            package_id=pkg.id if pkg else None,
            invoice_id=invoice_id,
            username=uname,
            password_encrypted=encrypt_secret(pwd),
            hotspot_profile=profile,
            price=price,
            duration_minutes=duration_min,
            quota_mb=quota_mb,
            rate_limit=rate_limit,
            valid_until=valid_until,
            status=initial_status,
            sold_to=sold_to,
            sold_at=ts if initial_status == "sold" else None,
            comment=form.comment,
        )
        db.add(v)
        created.append(v)

    db.flush()

    if router:
        for v in created:
            ok, _ = router_service.sync_voucher(db, v)
            if ok:
                synced_count += 1

    audit(
        db,
        "voucher.generate",
        f"Generate {len(created)} voucher batch {batch_code} (profil {profile})",
        user=user,
        request=request,
        entity_type="voucher_batch",
        changes={"batch_code": batch_code, "qty": len(created), "router_id": form.router_id, "synced": synced_count},
    )
    db.commit()
    return batch_code, created, synced_count


def reveal_password(voucher: HotspotVoucher) -> str:
    return decrypt_secret(voucher.password_encrypted) or voucher.username


def mark_sold(db: Session, voucher: HotspotVoucher, sold_to: str, user: User | None = None, request: Request | None = None) -> HotspotVoucher:
    voucher.status = "sold"
    voucher.sold_to = sold_to.strip()[:120] if sold_to else "Loket"
    voucher.sold_at = now()
    audit(db, "voucher.sold", f"Voucher {voucher.username} terjual ke {voucher.sold_to}",
          user=user, request=request, entity_type="voucher", entity_id=voucher.id)
    db.commit()
    return voucher


def cancel_sold(db: Session, voucher: HotspotVoucher, user: User | None = None, request: Request | None = None) -> HotspotVoucher:
    if voucher.status != "sold":
        raise ServiceError("Voucher ini tidak berstatus SOLD")
    prev_buyer = voucher.sold_to or "-"
    voucher.status = "available"
    voucher.sold_to = None
    voucher.sold_at = None
    audit(
        db,
        "voucher.cancel_sold",
        f"Batalkan status SOLD voucher {voucher.username} (pembeli sebelumnya: {prev_buyer})",
        user=user,
        request=request,
        entity_type="voucher",
        entity_id=voucher.id,
    )
    db.commit()
    return voucher


def toggle_disable(db: Session, voucher: HotspotVoucher, user: User | None = None, request: Request | None = None) -> HotspotVoucher:
    voucher.status = "available" if voucher.status == "disabled" else "disabled"
    if voucher.router_id:
        router_service.sync_voucher(db, voucher)
    audit(db, "voucher.status", f"Voucher {voucher.username} -> {voucher.status}",
          user=user, request=request, entity_type="voucher", entity_id=voucher.id)
    db.commit()
    return voucher


def delete_voucher(db: Session, voucher: HotspotVoucher, user: User | None = None, request: Request | None = None) -> None:
    if voucher.router_id:
        router = db.get(Router, voucher.router_id)
        if router and router.is_active:
            try:
                get_mikrotik_client(router).remove_hotspot_user(voucher.username)
            except MikroTikError:
                pass
    uname, vid = voucher.username, voucher.id
    db.delete(voucher)
    audit(db, "voucher.delete", f"Hapus voucher {uname}", user=user, request=request,
          entity_type="voucher", entity_id=vid)
    db.commit()


def delete_vouchers_bulk(
    db: Session,
    voucher_ids: list[int],
    user: User | None = None,
    request: Request | None = None,
) -> int:
    if not voucher_ids:
        return 0
    vouchers = list(db.scalars(select(HotspotVoucher).where(HotspotVoucher.id.in_(voucher_ids))))
    if not vouchers:
        return 0
    routers_cache: dict[int, Router | None] = {}
    deleted_names: list[str] = []
    for v in vouchers:
        if v.router_id:
            if v.router_id not in routers_cache:
                routers_cache[v.router_id] = db.get(Router, v.router_id)
            router = routers_cache[v.router_id]
            if router and router.is_active:
                try:
                    get_mikrotik_client(router).remove_hotspot_user(v.username)
                except MikroTikError:
                    pass
        deleted_names.append(v.username)
        db.delete(v)
    audit(
        db,
        "voucher.bulk_delete",
        f"Hapus massal {len(deleted_names)} voucher",
        user=user,
        request=request,
        entity_type="voucher",
        changes={"count": len(deleted_names), "sample": deleted_names[:10]},
    )
    db.commit()
    return len(deleted_names)


def export_csv(vouchers: list[HotspotVoucher]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Batch", "Username", "Password", "Profil", "Harga", "Durasi(Menit)", "Kuota(MB)", "Status", "Berlaku Sampai"])
    for v in vouchers:
        w.writerow([
            v.batch_code,
            v.username,
            reveal_password(v),
            v.hotspot_profile,
            int(v.price or 0),
            v.duration_minutes or "",
            v.quota_mb or "",
            v.status,
            v.valid_until.strftime("%Y-%m-%d %H:%M") if v.valid_until else "",
        ])
    return buf.getvalue()
