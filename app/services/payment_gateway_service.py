"""QRIS Payment Gateway service: dynamic QRIS creation, idempotent webhooks, auto-voucher."""
from __future__ import annotations

import base64
import io
import json
import secrets
from decimal import Decimal
from typing import Any

import qrcode
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.integrations.payment import PaymentGatewayError, get_payment_adapter
from app.models import Customer, Invoice, InvoiceItem, Package, Payment, PaymentEvent, User
from app.schemas.billing import AutoVoucherOrderForm
from app.services import billing_service
from app.services.audit_service import audit, sanitize
from app.services.customer_service import ServiceError
from app.utils.timeutil import now, today


def qr_data_uri(qr_string: str) -> str:
    """Render QR string as inline PNG data URI."""
    img = qrcode.make(qr_string)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode()
    return f"data:image/png;base64,{b64}"


def create_qris_payment(
    db: Session,
    invoice: Invoice,
    *,
    provider: str | None = None,
    user: User | None = None,
) -> tuple[Payment, bool]:
    """Create a pending QRIS payment for an unpaid/partial invoice."""
    if invoice.status in ("paid", "cancelled"):
        raise ServiceError("Invoice sudah lunas atau dibatalkan")
    amount = invoice.outstanding
    if amount <= 0:
        raise ServiceError("Tidak ada sisa tagihan untuk dibayar")

    prov = (provider or get_settings().payment_provider or "midtrans").lower()
    adapter = get_payment_adapter(prov)
    order_id = f"{invoice.invoice_number}-{secrets.token_hex(3).upper()}"

    cust_name = invoice.buyer_name or ""
    if not cust_name and invoice.customer_id:
        c = db.get(Customer, invoice.customer_id)
        cust_name = c.name if c else ""

    try:
        res = adapter.create_qris_charge(order_id=order_id, amount=amount, customer_name=cust_name)
    except PaymentGatewayError as exc:
        raise ServiceError(str(exc)) from exc

    pay = Payment(
        payment_number=billing_service.next_payment_number(db),
        invoice_id=invoice.id,
        amount=amount,
        method="qris",
        provider=res.provider,
        provider_ref=res.provider_ref,
        status="pending",
        expires_at=res.expires_at,
        qr_string=res.qr_string,
        received_by=user.id if user else None,
        notes="Simulasi QRIS" if res.is_simulation else f"QRIS {res.provider}",
    )
    db.add(pay)
    audit(db, "payment.qris_create", f"Buat QRIS {pay.payment_number} ({res.provider}) untuk {invoice.invoice_number}",
          user=user, entity_type="payment")
    db.commit()
    return pay, res.is_simulation


def create_auto_voucher_order(
    db: Session,
    form: AutoVoucherOrderForm,
    user: User | None = None,
) -> tuple[Invoice, Payment, bool]:
    """Step 1-3 of Auto Voucher: create voucher invoice + dynamic QRIS payment."""
    pkg = db.get(Package, form.package_id)
    if pkg is None or pkg.service_type != "hotspot" or pkg.status != "active":
        raise ServiceError("Paket Hotspot aktif tidak ditemukan", "package_id")
    unit_price = Decimal(pkg.voucher_price or 0)
    if unit_price <= 0:
        raise ServiceError("Harga voucher paket belum diatur", "package_id")

    total = unit_price * form.qty
    d = today()
    inv = Invoice(
        invoice_number=billing_service.next_invoice_number(db, d),
        customer_id=None,
        invoice_type="voucher",
        period=None,
        issue_date=d,
        due_date=d,
        subtotal=total,
        discount=Decimal(0),
        penalty=Decimal(0),
        total=total,
        amount_paid=Decimal(0),
        status="unpaid",
        buyer_name=form.buyer_name,
        buyer_phone=form.buyer_phone,
        package_id=pkg.id,
        voucher_qty=form.qty,
        notes=f"Auto-Voucher {pkg.name} x{form.qty}",
        created_by=user.id if user else None,
    )
    inv.items.append(
        InvoiceItem(
            item_type="package",
            description=f"Voucher {pkg.name}",
            qty=form.qty,
            unit_price=unit_price,
            amount=total,
        )
    )
    db.add(inv)
    db.flush()
    db.commit()

    pay, is_sim = create_qris_payment(db, inv, provider=form.provider, user=user)
    return inv, pay, is_sim


def handle_webhook(
    db: Session,
    provider: str,
    headers: dict[str, str],
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """Idempotent payment webhook processor with mandatory signature & amount verification."""
    prov = (provider or "").lower()
    if prov not in ("midtrans", "xendit"):
        return 400, {"status": "error", "detail": "Provider tidak dikenal"}

    adapter = get_payment_adapter(prov)
    sig_ok = adapter.verify_webhook(headers, payload)
    ev_data = adapter.parse_webhook(payload)
    ts = now()

    # Check idempotency BEFORE mutating anything
    existing_ev = db.scalar(
        select(PaymentEvent).where(PaymentEvent.provider == prov, PaymentEvent.event_key == ev_data.event_key)
    )
    if existing_ev and existing_ev.processed:
        return 200, {"status": "duplicate", "processed": False, "event_key": ev_data.event_key}

    if not sig_ok:
        db.add(
            PaymentEvent(
                provider=prov,
                event_key=f"bad-sig:{ev_data.event_key}:{secrets.token_hex(4)}",
                event_type=ev_data.event_type,
                payload_json=json.dumps(sanitize(payload), default=str),
                signature_valid=False,
                processed=False,
                result="invalid_signature",
                created_at=ts,
            )
        )
        db.commit()
        return 401, {"status": "error", "detail": "Signature webhook tidak valid"}

    payment = db.scalar(
        select(Payment).where(Payment.provider == prov, Payment.provider_ref == ev_data.provider_ref)
    )
    if payment is None:
        return 404, {"status": "error", "detail": "Transaksi tidak ditemukan"}

    ev = existing_ev or PaymentEvent(
        provider=prov,
        event_key=ev_data.event_key,
        payment_id=payment.id,
        event_type=ev_data.event_type,
        payload_json=json.dumps(sanitize(payload), default=str),
        signature_valid=True,
        processed=False,
        created_at=ts,
    )
    if existing_ev is None:
        db.add(ev)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            return 200, {"status": "duplicate", "processed": False}

    # Already paid? Mark event processed without double-crediting
    if payment.status == "success":
        ev.processed = True
        ev.result = "already_paid"
        db.commit()
        return 200, {"status": "already_paid", "processed": False}

    if ev_data.status == "paid":
        expected_amount = Decimal(payment.amount or 0).quantize(Decimal("1"))
        if ev_data.amount != expected_amount:
            ev.processed = False
            ev.result = f"amount_mismatch: expected {expected_amount}, got {ev_data.amount}"
            db.commit()
            return 400, {"status": "error", "detail": "Nominal pembayaran tidak sesuai"}

        payment.status = "success"
        payment.paid_at = ts
        invoice = db.get(Invoice, payment.invoice_id)
        if invoice:
            invoice.amount_paid = Decimal(invoice.amount_paid or 0) + payment.amount
            if invoice.amount_paid >= Decimal(invoice.total or 0):
                invoice.status = "paid"
                invoice.paid_at = ts
            else:
                invoice.status = "partial"
        ev.processed = True
        ev.result = "settled"
        audit(db, "payment.webhook_settled",
              f"Webhook {prov} lunas: {payment.payment_number} ({payment.amount})",
              entity_type="payment", entity_id=payment.id)
        db.commit()

        if invoice and invoice.status == "paid":
            billing_service._fulfill_paid_invoice(db, invoice, payment)
        return 200, {"status": "ok", "processed": True, "payment_number": payment.payment_number}

    if ev_data.status in ("expired", "failed"):
        payment.status = ev_data.status
        ev.processed = True
        ev.result = ev_data.status
        db.commit()
        return 200, {"status": ev_data.status, "processed": True}

    ev.result = "pending"
    db.commit()
    return 200, {"status": "pending", "processed": False}
