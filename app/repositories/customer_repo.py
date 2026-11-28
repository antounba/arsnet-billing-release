"""Customer queries."""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models import Customer, HotspotBinding, Invoice, Payment, PPPoECustomer
from app.utils.pagination import Page, paginate


def list_customers(
    db: Session,
    *,
    q: str = "",
    status: str = "",
    service_type: str = "",
    package_id: int | None = None,
    router_id: int | None = None,
    conn: str = "",
    page: int = 1,
    per_page: int = 15,
) -> Page[Customer]:
    stmt = (
        select(Customer)
        .outerjoin(PPPoECustomer, PPPoECustomer.customer_id == Customer.id)
        .outerjoin(HotspotBinding, HotspotBinding.customer_id == Customer.id)
    )
    if q:
        like = f"%{q}%"
        stmt = stmt.where(
            or_(
                Customer.name.ilike(like),
                Customer.customer_code.ilike(like),
                Customer.phone.ilike(like),
                Customer.address.ilike(like),
                PPPoECustomer.username.ilike(like),
                HotspotBinding.mac_address.ilike(like),
                HotspotBinding.ip_address.ilike(like),
            )
        )
    if status:
        stmt = stmt.where(Customer.status == status)
    if service_type:
        stmt = stmt.where(Customer.service_type == service_type)
    if package_id:
        stmt = stmt.where(or_(PPPoECustomer.package_id == package_id, HotspotBinding.package_id == package_id))
    if router_id:
        stmt = stmt.where(or_(PPPoECustomer.router_id == router_id, HotspotBinding.router_id == router_id))
    if conn:
        from app.utils.timeutil import now as local_now, timedelta

        online_cutoff = local_now() - timedelta(minutes=15)
        if conn == "online":
            stmt = stmt.where(
                or_(
                    PPPoECustomer.conn_status == "online",
                    (Customer.service_type == "binding") & (HotspotBinding.last_seen_at >= online_cutoff),
                )
            )
        elif conn == "offline":
            stmt = stmt.where(
                or_(
                    PPPoECustomer.conn_status == "offline",
                    (Customer.service_type == "binding")
                    & (Customer.status != "inactive")
                    & ((HotspotBinding.last_seen_at.is_(None)) | (HotspotBinding.last_seen_at < online_cutoff)),
                )
            )
        else:
            stmt = stmt.where(PPPoECustomer.conn_status == conn)
    stmt = stmt.distinct().order_by(Customer.id.desc())
    return paginate(db, stmt, page, per_page)


def search_quick(db: Session, q: str, limit: int = 8) -> list[Customer]:
    if not q or len(q) < 2:
        return []
    like = f"%{q}%"
    stmt = (
        select(Customer)
        .outerjoin(PPPoECustomer, PPPoECustomer.customer_id == Customer.id)
        .outerjoin(HotspotBinding, HotspotBinding.customer_id == Customer.id)
        .where(
            or_(
                Customer.name.ilike(like),
                Customer.customer_code.ilike(like),
                Customer.phone.ilike(like),
                PPPoECustomer.username.ilike(like),
                HotspotBinding.mac_address.ilike(like),
                HotspotBinding.ip_address.ilike(like),
            )
        )
        .order_by(Customer.name)
        .limit(limit)
    )
    return list(db.scalars(stmt).unique())


def outstanding_for_customer(db: Session, customer_id: int) -> Decimal:
    total = db.scalar(
        select(func.coalesce(func.sum(Invoice.total - Invoice.amount_paid), 0)).where(
            Invoice.customer_id == customer_id, Invoice.status.in_(("unpaid", "partial", "overdue"))
        )
    )
    return Decimal(total or 0)


def invoices_for_customer(db: Session, customer_id: int, limit: int = 24) -> list[Invoice]:
    return list(
        db.scalars(
            select(Invoice).where(Invoice.customer_id == customer_id).order_by(Invoice.issue_date.desc()).limit(limit)
        )
    )


def payments_for_customer(db: Session, customer_id: int, limit: int = 24) -> list[tuple[Payment, Invoice]]:
    rows = db.execute(
        select(Payment, Invoice)
        .join(Invoice, Invoice.id == Payment.invoice_id)
        .where(Invoice.customer_id == customer_id)
        .order_by(Payment.created_at.desc())
        .limit(limit)
    )
    return [(p, i) for p, i in rows]
