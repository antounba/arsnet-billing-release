"""Dashboard statistics - all values computed from the database."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models import (
    AuditLog,
    Customer,
    HotspotBinding,
    HotspotVoucher,
    Invoice,
    Payment,
    PPPoECustomer,
    Router,
)
from app.utils.timeutil import month_starts, start_of_day, start_of_month, today

MONTHS_ID = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]


def _count(db: Session, stmt) -> int:
    return int(db.scalar(stmt) or 0)


def _sum_payments(db: Session, start, end) -> Decimal:
    v = db.scalar(
        select(func.coalesce(func.sum(Payment.amount), 0)).where(
            Payment.status == "success", Payment.paid_at >= start, Payment.paid_at < end
        )
    )
    return Decimal(v or 0)


def get_stats(db: Session) -> dict:
    d = today()
    t0 = start_of_day(d)
    t1 = t0 + timedelta(days=1)
    m0 = start_of_month(d)

    open_status = ("unpaid", "partial", "overdue")
    overdue_customers = _count(
        db,
        select(func.count(func.distinct(Invoice.customer_id))).where(
            Invoice.customer_id.is_not(None),
            or_(Invoice.status == "overdue", (Invoice.status.in_(("unpaid", "partial"))) & (Invoice.due_date < d)),
        ),
    )

    pppoe_by_conn = dict(
        db.execute(
            select(PPPoECustomer.conn_status, func.count())
            .join(Customer, Customer.id == PPPoECustomer.customer_id)
            .where(Customer.status != "inactive")
            .group_by(PPPoECustomer.conn_status)
        ).all()
    )
    voucher_by_status = dict(db.execute(select(HotspotVoucher.status, func.count()).group_by(HotspotVoucher.status)).all())
    router_by_status = dict(
        db.execute(select(Router.status, func.count()).where(Router.is_active.is_(True)).group_by(Router.status)).all()
    )
    customer_by_status = dict(db.execute(select(Customer.status, func.count()).group_by(Customer.status)).all())
    customer_by_type = dict(db.execute(select(Customer.service_type, func.count()).group_by(Customer.service_type)).all())

    from app.utils.timeutil import now as local_now

    online_cutoff = local_now() - timedelta(minutes=15)
    binding_online = _count(
        db,
        select(func.count(func.distinct(Customer.id)))
        .join(HotspotBinding, HotspotBinding.customer_id == Customer.id)
        .where(Customer.service_type == "binding", Customer.status != "inactive", HotspotBinding.last_seen_at >= online_cutoff),
    )
    binding_active_total = _count(
        db,
        select(func.count(Customer.id)).where(Customer.service_type == "binding", Customer.status != "inactive"),
    )
    binding_offline = max(0, binding_active_total - binding_online)

    pppoe_online = pppoe_by_conn.get("online", 0)
    pppoe_offline = pppoe_by_conn.get("offline", 0)

    return {
        "customers_total": sum(customer_by_status.values()),
        "customers_active": customer_by_status.get("active", 0),
        "customers_suspended": customer_by_status.get("suspended", 0),
        "customers_inactive": customer_by_status.get("inactive", 0),
        "customers_pppoe": customer_by_type.get("pppoe", 0),
        "customers_binding": customer_by_type.get("binding", 0),
        "pppoe_online": pppoe_online,
        "pppoe_offline": pppoe_offline,
        "pppoe_unknown": pppoe_by_conn.get("unknown", 0),
        "binding_online": binding_online,
        "binding_offline": binding_offline,
        "customers_online": pppoe_online + binding_online,
        "customers_offline": pppoe_offline + binding_offline,
        "customers_overdue": overdue_customers,
        "vouchers_total": sum(voucher_by_status.values()),
        "vouchers_sold": sum(voucher_by_status.get(s, 0) for s in ("sold", "active", "used")),
        "vouchers_active": voucher_by_status.get("active", 0),
        "vouchers_available": voucher_by_status.get("available", 0),
        "bindings_total": _count(db, select(func.count(HotspotBinding.id))),
        "revenue_today": _sum_payments(db, t0, t1),
        "revenue_month": _sum_payments(db, m0, t1),
        "receivables": Decimal(
            db.scalar(
                select(func.coalesce(func.sum(Invoice.total - Invoice.amount_paid), 0)).where(
                    Invoice.status.in_(open_status)
                )
            )
            or 0
        ),
        "routers_total": sum(router_by_status.values()),
        "routers_online": router_by_status.get("online", 0),
        "routers_offline": router_by_status.get("offline", 0),
        "routers_unknown": router_by_status.get("unknown", 0),
    }


def revenue_chart(db: Session, months: int = 6) -> dict:
    starts = month_starts(months)
    keys = [s.strftime("%Y-%m") for s in starts]
    rows = dict(
        db.execute(
            select(func.strftime("%Y-%m", Payment.paid_at), func.sum(Payment.amount))
            .where(Payment.status == "success", Payment.paid_at >= start_of_day(starts[0]))
            .group_by(func.strftime("%Y-%m", Payment.paid_at))
        ).all()
    )
    return {
        "labels": [f"{MONTHS_ID[s.month - 1]} {s.year % 100:02d}" for s in starts],
        "values": [float(rows.get(k) or 0) for k in keys],
    }


def customer_chart(db: Session, months: int = 6) -> dict:
    starts = month_starts(months)
    keys = [s.strftime("%Y-%m") for s in starts]
    rows = dict(
        db.execute(
            select(func.strftime("%Y-%m", Customer.installation_date), func.count())
            .where(Customer.installation_date >= starts[0])
            .group_by(func.strftime("%Y-%m", Customer.installation_date))
        ).all()
    )
    return {
        "labels": [f"{MONTHS_ID[s.month - 1]} {s.year % 100:02d}" for s in starts],
        "values": [int(rows.get(k) or 0) for k in keys],
    }


def recent_activity(db: Session, limit: int = 8) -> list[AuditLog]:
    return list(db.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(limit)))
