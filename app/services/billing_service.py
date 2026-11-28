"""Auto billing, invoice management, manual payment, auto-suspend and auto-reactivate."""
from __future__ import annotations

import calendar
import logging
import secrets
from datetime import date, timedelta
from decimal import Decimal

from fastapi import Request
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Customer, HotspotVoucher, Invoice, InvoiceItem, Package, Payment, Router, User
from app.schemas.billing import InvoiceForm, ManualPaymentForm
from app.schemas.hotspot import VoucherBatchForm
from app.services import customer_service, settings_service, voucher_service
from app.services.audit_service import audit
from app.services.customer_service import ServiceError
from app.utils.pagination import Page, paginate
from app.utils.timeutil import now, today

log = logging.getLogger(__name__)


def next_invoice_number(db: Session, ref_date: date | None = None) -> str:
    d = ref_date or today()
    prefix = f"INV-{d.strftime('%Y%m')}-"
    existing = db.scalars(select(Invoice.invoice_number).where(Invoice.invoice_number.like(f"{prefix}%")))
    max_n = 0
    for code in existing:
        tail = code.removeprefix(prefix)
        if tail.isdigit():
            max_n = max(max_n, int(tail))
    return f"{prefix}{max_n + 1:05d}"


def next_payment_number(db: Session, ref_date: date | None = None) -> str:
    d = ref_date or today()
    prefix = f"PAY-{d.strftime('%Y%m%d')}-"
    existing = db.scalars(select(Payment.payment_number).where(Payment.payment_number.like(f"{prefix}%")))
    max_n = 0
    for code in existing:
        tail = code.removeprefix(prefix)
        if tail.isdigit():
            max_n = max(max_n, int(tail))
    return f"{prefix}{max_n + 1:04d}"


def list_invoices(
    db: Session,
    *,
    q: str = "",
    status: str = "",
    period: str = "",
    invoice_type: str = "",
    page: int = 1,
    per_page: int = 20,
) -> Page[Invoice]:
    stmt = select(Invoice).outerjoin(Customer, Customer.id == Invoice.customer_id)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(
            or_(
                Invoice.invoice_number.ilike(like),
                Invoice.buyer_name.ilike(like),
                Customer.name.ilike(like),
                Customer.customer_code.ilike(like),
            )
        )
    if status:
        stmt = stmt.where(Invoice.status == status)
    if period:
        stmt = stmt.where(Invoice.period == period)
    if invoice_type:
        stmt = stmt.where(Invoice.invoice_type == invoice_type)
    stmt = stmt.order_by(Invoice.id.desc())
    return paginate(db, stmt, page, per_page)


def _due_date_for_period(period: str, due_day: int) -> date:
    y_str, m_str = period.split("-")
    y, m = int(y_str), int(m_str)
    last_day = calendar.monthrange(y, m)[1]
    return date(y, m, min(max(1, due_day), last_day))


def create_invoice(db: Session, form: InvoiceForm, user: User | None = None, request: Request | None = None) -> Invoice:
    customer = db.get(Customer, form.customer_id)
    if customer is None:
        raise ServiceError("Pelanggan tidak ditemukan", "customer_id")

    d = today()
    period = form.period or d.strftime("%Y-%m")
    if form.invoice_type == "monthly":
        dup = db.scalar(
            select(Invoice.id).where(
                Invoice.customer_id == customer.id,
                Invoice.invoice_type == "monthly",
                Invoice.period == period,
            )
        )
        if dup:
            raise ServiceError(f"Invoice bulanan periode {period} untuk pelanggan ini sudah ada", "period")

    pkg_amount = form.package_amount if form.package_amount > 0 else Decimal(customer.monthly_fee or 0)
    due = form.due_date or _due_date_for_period(period, customer.due_day)
    subtotal = pkg_amount + form.addon_amount
    total = max(subtotal - form.discount + form.penalty, Decimal(0))

    inv = Invoice(
        invoice_number=next_invoice_number(db, d),
        customer_id=customer.id,
        invoice_type=form.invoice_type,
        period=period if form.invoice_type == "monthly" else form.period,
        issue_date=d,
        due_date=due,
        subtotal=subtotal,
        discount=form.discount,
        penalty=form.penalty,
        total=total,
        amount_paid=Decimal(0),
        status="unpaid" if total > 0 else "paid",
        paid_at=now() if total == 0 else None,
        package_id=(
            customer.pppoe.package_id
            if customer.pppoe
            else (customer.primary_binding.package_id if customer.primary_binding else None)
        ),
        notes=form.notes,
        created_by=user.id if user else None,
    )
    if customer.pppoe and customer.pppoe.package:
        pkg_name = customer.pppoe.package.name
    elif customer.primary_binding and customer.primary_binding.package_id:
        bpkg = db.get(Package, customer.primary_binding.package_id)
        pkg_name = bpkg.name if bpkg else "Layanan Hotspot Binding"
    elif customer.service_type == "binding":
        pkg_name = "Layanan Hotspot Binding"
    else:
        pkg_name = "Layanan Internet"
    inv.items.append(
        InvoiceItem(item_type="package", description=f"{pkg_name} ({period})", qty=1, unit_price=pkg_amount, amount=pkg_amount)
    )
    if form.addon_amount > 0:
        inv.items.append(
            InvoiceItem(
                item_type="addon",
                description=form.addon_description or "Biaya tambahan",
                qty=1,
                unit_price=form.addon_amount,
                amount=form.addon_amount,
            )
        )
    if form.discount > 0:
        inv.items.append(
            InvoiceItem(item_type="discount", description="Diskon", qty=1, unit_price=-form.discount, amount=-form.discount)
        )
    if form.penalty > 0:
        inv.items.append(
            InvoiceItem(item_type="penalty", description="Denda keterlambatan", qty=1, unit_price=form.penalty, amount=form.penalty)
        )

    db.add(inv)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise ServiceError("Invoice duplikat untuk pelanggan dan periode ini") from exc

    audit(db, "invoice.create", f"Buat invoice {inv.invoice_number} untuk {customer.customer_code} ({inv.total})",
          user=user, request=request, entity_type="invoice", entity_id=inv.id)
    db.commit()
    return inv


def update_invoice(
    db: Session,
    invoice: Invoice,
    form: InvoiceForm,
    user: User | None = None,
    request: Request | None = None,
) -> Invoice:
    if invoice.status in ("paid", "cancelled"):
        raise ServiceError("Invoice yang sudah lunas atau dibatalkan tidak dapat diedit")
    customer = db.get(Customer, form.customer_id)
    if customer is None:
        raise ServiceError("Pelanggan tidak ditemukan", "customer_id")

    period = form.period or invoice.period or today().strftime("%Y-%m")
    if form.invoice_type == "monthly":
        dup = db.scalar(
            select(Invoice.id).where(
                Invoice.customer_id == customer.id,
                Invoice.invoice_type == "monthly",
                Invoice.period == period,
                Invoice.id != invoice.id,
            )
        )
        if dup:
            raise ServiceError(f"Invoice bulanan periode {period} untuk pelanggan ini sudah ada", "period")

    pkg_amount = form.package_amount if form.package_amount > 0 else Decimal(customer.monthly_fee or 0)
    due = form.due_date or invoice.due_date or _due_date_for_period(period, customer.due_day)
    subtotal = pkg_amount + form.addon_amount
    total = max(subtotal - form.discount + form.penalty, Decimal(0))

    invoice.customer_id = customer.id
    invoice.invoice_type = form.invoice_type
    invoice.period = period if form.invoice_type == "monthly" else form.period
    invoice.due_date = due
    invoice.subtotal = subtotal
    invoice.discount = form.discount
    invoice.penalty = form.penalty
    invoice.total = total
    invoice.notes = form.notes

    # Rebuild invoice items cleanly
    invoice.items.clear()
    db.flush()
    if customer.pppoe and customer.pppoe.package:
        pkg_name = customer.pppoe.package.name
    elif customer.primary_binding and customer.primary_binding.package_id:
        bpkg = db.get(Package, customer.primary_binding.package_id)
        pkg_name = bpkg.name if bpkg else "Layanan Hotspot Binding"
    elif customer.service_type == "binding":
        pkg_name = "Layanan Hotspot Binding"
    else:
        pkg_name = "Layanan Internet"

    invoice.items.append(
        InvoiceItem(item_type="package", description=f"{pkg_name} ({period})", qty=1, unit_price=pkg_amount, amount=pkg_amount)
    )
    if form.addon_amount > 0:
        invoice.items.append(
            InvoiceItem(
                item_type="addon",
                description=form.addon_description or "Biaya tambahan",
                qty=1,
                unit_price=form.addon_amount,
                amount=form.addon_amount,
            )
        )
    if form.discount > 0:
        invoice.items.append(
            InvoiceItem(item_type="discount", description="Diskon", qty=1, unit_price=-form.discount, amount=-form.discount)
        )
    if form.penalty > 0:
        invoice.items.append(
            InvoiceItem(item_type="penalty", description="Denda keterlambatan", qty=1, unit_price=form.penalty, amount=form.penalty)
        )

    paid = Decimal(invoice.amount_paid or 0)
    if paid >= total:
        invoice.status = "paid"
        invoice.paid_at = invoice.paid_at or now()
    elif paid > 0:
        invoice.status = "partial"
    elif due < today():
        invoice.status = "overdue"
    else:
        invoice.status = "unpaid"

    audit(db, "invoice.update", f"Ubah invoice {invoice.invoice_number} (total {invoice.total})",
          user=user, request=request, entity_type="invoice", entity_id=invoice.id)
    db.commit()
    return invoice


def generate_monthly_invoices(db: Session, period: str | None = None, user: User | None = None) -> dict[str, int]:
    """Idempotently generate monthly invoices for all active & suspended customers."""
    d = today()
    target_period = period or d.strftime("%Y-%m")
    customers = list(
        db.scalars(select(Customer).where(Customer.status.in_(("active", "suspended"))).order_by(Customer.id))
    )
    created = skipped = 0
    for c in customers:
        if Decimal(c.monthly_fee or 0) <= 0:
            skipped += 1
            continue
        exists = db.scalar(
            select(Invoice.id).where(
                Invoice.customer_id == c.id,
                Invoice.invoice_type == "monthly",
                Invoice.period == target_period,
            )
        )
        if exists:
            skipped += 1
            continue
        form = InvoiceForm(
            customer_id=c.id,
            invoice_type="monthly",
            period=target_period,
            due_date=_due_date_for_period(target_period, c.due_day),
            package_amount=Decimal(c.monthly_fee),
        )
        create_invoice(db, form, user=user)
        created += 1

    audit(db, "billing.auto_generate", f"Auto billing periode {target_period}: {created} dibuat, {skipped} dilewati",
          user=user, commit=True)
    return {"period": target_period, "created": created, "skipped": skipped}


def _fulfill_paid_invoice(db: Session, invoice: Invoice, payment: Payment, user: User | None = None) -> list[HotspotVoucher]:
    """Post-payment hooks: auto-voucher, auto-reactivate, and queued receipt notification."""
    generated_vouchers: list[HotspotVoucher] = []

    # 1. Auto Voucher fulfillment (idempotent: skip if vouchers already exist for this invoice)
    if invoice.invoice_type == "voucher":
        existing_v = list(db.scalars(select(HotspotVoucher).where(HotspotVoucher.invoice_id == invoice.id)))
        if existing_v:
            generated_vouchers = existing_v
        else:
            qty = max(1, int(invoice.voucher_qty or 1))
            pkg = db.get(Package, invoice.package_id) if invoice.package_id else None
            router = db.scalar(select(Router).where(Router.is_active.is_(True)).order_by(Router.id).limit(1))
            vform = VoucherBatchForm(
                router_id=router.id if router else None,
                package_id=pkg.id if pkg else None,
                qty=qty,
                prefix="AUTO",
                code_length=6,
                hotspot_profile=pkg.mikrotik_profile if pkg else "default",
                price=pkg.voucher_price if pkg else invoice.total,
                comment=f"Auto-Voucher {invoice.invoice_number}",
            )
            _, generated_vouchers, _ = voucher_service.generate_batch(
                db,
                vform,
                user=user,
                invoice_id=invoice.id,
                sold_to=invoice.buyer_name or invoice.buyer_phone or "Auto QRIS",
                initial_status="sold",
            )
            # Queue voucher delivery via WhatsApp if buyer_phone exists
            if invoice.buyer_phone:
                from app.services import notification_service

                notification_service.enqueue_voucher_delivery(db, invoice, generated_vouchers)

    # 2. Auto Reactivate PPPoE customer if no other overdue invoices remain
    if invoice.customer_id and settings_service.get_bool_setting(db, "auto_reactivate_enabled", True):
        customer = db.get(Customer, invoice.customer_id)
        if customer and customer.status == "suspended":
            other_overdue = db.scalar(
                select(Invoice.id).where(
                    Invoice.customer_id == customer.id,
                    Invoice.id != invoice.id,
                    Invoice.status.in_(("unpaid", "partial", "overdue")),
                    Invoice.due_date < today(),
                ).limit(1)
            )
            # Only auto-reactivate if suspended for billing/auto reason (respect manual non-billing suspend if flagged)
            is_manual_lock = (customer.suspend_reason or "").lower().startswith("manual-lock")
            if not other_overdue and not is_manual_lock:
                customer_service.reactivate_customer(
                    db, customer, f"Lunas invoice {invoice.invoice_number}", user=user
                )

    # 3. Queue payment receipt notification (non-blocking)
    from app.services import notification_service

    notification_service.enqueue_payment_receipt(db, invoice, payment)
    return generated_vouchers


def record_manual_payment(
    db: Session,
    invoice: Invoice,
    form: ManualPaymentForm,
    user: User,
    request: Request | None = None,
) -> Payment:
    if invoice.status in ("paid", "cancelled"):
        raise ServiceError("Invoice sudah lunas atau dibatalkan")

    ts = now()
    pay = Payment(
        payment_number=next_payment_number(db, ts.date()),
        invoice_id=invoice.id,
        amount=form.amount,
        method=form.method,
        provider=None,
        provider_ref=f"MANUAL-{secrets.token_hex(6).upper()}",
        status="success",
        paid_at=ts,
        received_by=user.id,
        notes=form.notes,
    )
    db.add(pay)
    invoice.amount_paid = Decimal(invoice.amount_paid or 0) + form.amount
    if invoice.amount_paid >= Decimal(invoice.total or 0):
        invoice.status = "paid"
        invoice.paid_at = ts
    else:
        invoice.status = "partial"
    db.flush()

    audit(db, "payment.manual", f"Pembayaran {pay.payment_number} untuk {invoice.invoice_number} ({pay.amount})",
          user=user, request=request, entity_type="payment", entity_id=pay.id)
    db.commit()

    if invoice.status == "paid":
        _fulfill_paid_invoice(db, invoice, pay, user=user)
    return pay


def cancel_invoice(db: Session, invoice: Invoice, user: User, request: Request | None = None) -> Invoice:
    if invoice.status == "paid" or Decimal(invoice.amount_paid or 0) > 0:
        raise ServiceError("Invoice yang sudah memiliki pembayaran tidak dapat dibatalkan")
    invoice.status = "cancelled"
    audit(db, "invoice.cancel", f"Batalkan invoice {invoice.invoice_number}",
          user=user, request=request, entity_type="invoice", entity_id=invoice.id)
    db.commit()
    return invoice


def mark_overdue_invoices(db: Session) -> int:
    d = today()
    rows = list(
        db.scalars(
            select(Invoice).where(
                Invoice.status.in_(("unpaid", "partial")),
                Invoice.due_date < d,
            )
        )
    )
    for inv in rows:
        inv.status = "overdue"
    if rows:
        db.commit()
    return len(rows)


def process_auto_suspend(db: Session) -> dict[str, int]:
    """Suspend active customers whose overdue invoices exceed grace period.

    NEVER suspends based on WhatsApp notification failures; purely invoice due_date + grace_days.
    """
    if not settings_service.get_bool_setting(db, "auto_suspend_enabled", True):
        return {"suspended": 0, "skipped": 0}

    grace_days = settings_service.get_int_setting(db, "billing_grace_days", 3)
    cutoff = today() - timedelta(days=grace_days)

    mark_overdue_invoices(db)

    overdue_customer_ids = list(
        db.scalars(
            select(func.distinct(Invoice.customer_id)).where(
                Invoice.customer_id.is_not(None),
                Invoice.status.in_(("unpaid", "partial", "overdue")),
                Invoice.due_date <= cutoff,
            )
        )
    )
    suspended = 0
    for cid in overdue_customer_ids:
        cust = db.get(Customer, cid)
        if cust and cust.status == "active":
            customer_service.suspend_customer(
                db, cust, f"Auto-suspend: melewati jatuh tempo + {grace_days} hari grace period"
            )
            suspended += 1

    if suspended:
        audit(db, "billing.auto_suspend", f"Auto-suspend memproses {suspended} pelanggan", commit=True)
    return {"suspended": suspended, "checked": len(overdue_customer_ids)}
