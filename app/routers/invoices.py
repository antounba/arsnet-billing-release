"""Invoices, manual payments, QRIS payment & webhook, auto billing and auto voucher routes."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import csrf_protect, require_permission
from app.models import Customer, HotspotVoucher, Invoice, Package, Payment, Router, User
from app.schemas.billing import AutoVoucherOrderForm, InvoiceForm, ManualPaymentForm
from app.services import billing_service, package_service, payment_gateway_service, voucher_service
from app.services.customer_service import ServiceError
from app.templating import is_htmx, render
from app.utils.forms import parse_form
from app.utils.htmx import toast_response
from app.utils.timeutil import today

router = APIRouter(prefix="/invoices", dependencies=[Depends(csrf_protect)])
webhook_router = APIRouter(tags=["webhooks"])


def _get(db: Session, invoice_id: int) -> Invoice:
    inv = db.get(Invoice, invoice_id)
    if inv is None:
        raise HTTPException(404, "Invoice tidak ditemukan")
    return inv


@router.get("")
def list_page(
    request: Request,
    q: str = "",
    status: str = "",
    period: str = "",
    invoice_type: str = "",
    page: int = 1,
    user: User = Depends(require_permission("invoices.view")),
    db: Session = Depends(get_db),
):
    result = billing_service.list_invoices(
        db, q=q.strip()[:60], status=status, period=period, invoice_type=invoice_type, page=page
    )
    cust_ids = {i.customer_id for i in result.items if i.customer_id}
    customers_map = {c.id: c for c in db.scalars(select(Customer).where(Customer.id.in_(cust_ids)))} if cust_ids else {}
    ctx = {
        "active_menu": "invoices",
        "page": result,
        "filters": {"q": q, "status": status, "period": period, "invoice_type": invoice_type},
        "customers_map": customers_map,
        "current_period": today().strftime("%Y-%m"),
    }
    if is_htmx(request) and request.headers.get("HX-Target") == "invoice-table":
        return render(request, "invoices/_table.html", ctx)
    return render(request, "invoices/index.html", ctx)


def _values_from_invoice(inv: Invoice) -> dict:
    pkg_amt = sum((int(it.amount or 0) for it in inv.items if it.item_type == "package"), 0)
    addon_items = [it for it in inv.items if it.item_type == "addon"]
    addon_amt = sum((int(it.amount or 0) for it in addon_items), 0)
    addon_desc = addon_items[0].description if addon_items else ""
    return {
        "customer_id": inv.customer_id or "",
        "invoice_type": inv.invoice_type,
        "period": inv.period or "",
        "due_date": inv.due_date.isoformat() if inv.due_date else "",
        "package_amount": pkg_amt or int(inv.subtotal or 0),
        "addon_amount": addon_amt,
        "addon_description": addon_desc,
        "discount": int(inv.discount or 0),
        "penalty": int(inv.penalty or 0),
        "notes": inv.notes or "",
    }


@router.get("/new")
def new_form(request: Request, user: User = Depends(require_permission("invoices.manage")), db: Session = Depends(get_db)):
    customers = list(db.scalars(select(Customer).where(Customer.status != "inactive").order_by(Customer.name)))
    return render(
        request,
        "invoices/_form.html",
        {"invoice": None, "values": {"invoice_type": "monthly", "period": today().strftime("%Y-%m")}, "errors": {}, "customers": customers},
    )


@router.post("")
async def create(request: Request, user: User = Depends(require_permission("invoices.manage")), db: Session = Depends(get_db)):
    data = dict(await request.form())
    data.pop("csrf_token", None)
    form, errors = parse_form(InvoiceForm, data)
    if form:
        try:
            inv = billing_service.create_invoice(db, form, user, request)
            return toast_response(f"Invoice {inv.invoice_number} dibuat", events=["invoicesChanged"])
        except ServiceError as e:
            errors = {e.field: e.message}
    customers = list(db.scalars(select(Customer).where(Customer.status != "inactive").order_by(Customer.name)))
    return render(request, "invoices/_form.html", {"invoice": None, "values": data, "errors": errors, "customers": customers})


@router.get("/{invoice_id}/edit")
def edit_form(request: Request, invoice_id: int, user: User = Depends(require_permission("invoices.manage")), db: Session = Depends(get_db)):
    inv = _get(db, invoice_id)
    customers = list(db.scalars(select(Customer).order_by(Customer.name)))
    return render(
        request,
        "invoices/_form.html",
        {"invoice": inv, "values": _values_from_invoice(inv), "errors": {}, "customers": customers},
    )


@router.post("/{invoice_id}/edit")
async def update(request: Request, invoice_id: int, user: User = Depends(require_permission("invoices.manage")), db: Session = Depends(get_db)):
    inv = _get(db, invoice_id)
    data = dict(await request.form())
    data.pop("csrf_token", None)
    form, errors = parse_form(InvoiceForm, data)
    if form:
        try:
            billing_service.update_invoice(db, inv, form, user, request)
            return toast_response(f"Invoice {inv.invoice_number} diperbarui", events=["invoicesChanged"], redirect=f"/invoices/{inv.id}" if request.headers.get("HX-Current-URL", "").rstrip("/").endswith(f"/invoices/{inv.id}") else None)
        except ServiceError as e:
            errors = {e.field: e.message}
    customers = list(db.scalars(select(Customer).order_by(Customer.name)))
    return render(request, "invoices/_form.html", {"invoice": inv, "values": data, "errors": errors, "customers": customers})


@router.post("/generate-monthly")
async def generate_monthly(request: Request, user: User = Depends(require_permission("invoices.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    period = str(form.get("period") or today().strftime("%Y-%m")).strip()
    res = billing_service.generate_monthly_invoices(db, period=period, user=user)
    return toast_response(
        f"Auto Billing {res['period']}: {res['created']} invoice dibuat, {res['skipped']} dilewati",
        events=["invoicesChanged"],
        close_modal=False,
    )


@router.post("/run-auto-suspend")
def run_auto_suspend(request: Request, user: User = Depends(require_permission("invoices.manage")), db: Session = Depends(get_db)):
    res = billing_service.process_auto_suspend(db)
    return toast_response(
        f"Auto Suspend selesai: {res['suspended']} pelanggan disuspend",
        "warning" if res["suspended"] else "info",
        events=["invoicesChanged"],
        close_modal=False,
    )


@router.get("/auto-voucher")
def auto_voucher_form(request: Request, user: User = Depends(require_permission("vouchers.manage")), db: Session = Depends(get_db)):
    return render(
        request,
        "invoices/_auto_voucher_form.html",
        {
            "values": {"qty": 1, "provider": "midtrans"},
            "errors": {},
            "packages": package_service.active_packages(db, "hotspot"),
            "routers": list(db.scalars(select(Router).where(Router.is_active.is_(True)).order_by(Router.name))),
        },
    )


@router.post("/auto-voucher")
async def auto_voucher_submit(request: Request, user: User = Depends(require_permission("vouchers.manage")), db: Session = Depends(get_db)):
    data = dict(await request.form())
    data.pop("csrf_token", None)
    form, errors = parse_form(AutoVoucherOrderForm, data)
    if form:
        try:
            inv, pay, is_sim = payment_gateway_service.create_auto_voucher_order(db, form, user=user)
            return toast_response(
                f"Order QRIS {inv.invoice_number} dibuat" + (" (Mode Simulasi)" if is_sim else ""),
                events=["invoicesChanged"],
                redirect=f"/invoices/{inv.id}",
            )
        except ServiceError as e:
            errors = {e.field: e.message}
    return render(
        request,
        "invoices/_auto_voucher_form.html",
        {
            "values": data,
            "errors": errors,
            "packages": package_service.active_packages(db, "hotspot"),
            "routers": list(db.scalars(select(Router).where(Router.is_active.is_(True)).order_by(Router.name))),
        },
    )


@router.get("/{invoice_id}")
def detail(request: Request, invoice_id: int, user: User = Depends(require_permission("invoices.view")), db: Session = Depends(get_db)):
    inv = _get(db, invoice_id)
    customer = db.get(Customer, inv.customer_id) if inv.customer_id else None
    payments = list(db.scalars(select(Payment).where(Payment.invoice_id == inv.id).order_by(Payment.id.desc())))
    pending_qris = next((p for p in payments if p.method == "qris" and p.status == "pending" and p.qr_string), None)
    qr_uri = payment_gateway_service.qr_data_uri(pending_qris.qr_string) if pending_qris and pending_qris.qr_string else None
    vouchers = list(db.scalars(select(HotspotVoucher).where(HotspotVoucher.invoice_id == inv.id)))
    return render(
        request,
        "invoices/detail.html",
        {
            "active_menu": "invoices",
            "inv": inv,
            "customer": customer,
            "payments": payments,
            "pending_qris": pending_qris,
            "qr_uri": qr_uri,
            "vouchers": vouchers,
            "reveal_password": voucher_service.reveal_password,
        },
    )


@router.post("/{invoice_id}/pay")
async def manual_pay(request: Request, invoice_id: int, user: User = Depends(require_permission("payments.manage")), db: Session = Depends(get_db)):
    inv = _get(db, invoice_id)
    data = dict(await request.form())
    data.pop("csrf_token", None)
    form, errors = parse_form(ManualPaymentForm, data)
    if not form:
        msg = next(iter(errors.values()), "Data pembayaran tidak valid")
        return toast_response(msg, "error", close_modal=False)
    try:
        pay = billing_service.record_manual_payment(db, inv, form, user, request)
        return toast_response(
            f"Pembayaran {pay.payment_number} berhasil dicatat",
            events=["invoicesChanged"],
            close_modal=False,
            redirect=f"/invoices/{inv.id}",
        )
    except ServiceError as e:
        return toast_response(e.message, "error", close_modal=False)


@router.post("/{invoice_id}/qris")
async def create_qris(request: Request, invoice_id: int, user: User = Depends(require_permission("payments.manage")), db: Session = Depends(get_db)):
    inv = _get(db, invoice_id)
    form = await request.form()
    provider = str(form.get("provider") or "midtrans")
    try:
        pay, is_sim = payment_gateway_service.create_qris_payment(db, inv, provider=provider, user=user)
        return toast_response(
            f"QRIS {pay.provider_ref} dibuat" + (" (Simulasi)" if is_sim else ""),
            close_modal=False,
            redirect=f"/invoices/{inv.id}",
        )
    except ServiceError as e:
        return toast_response(e.message, "error", close_modal=False)


@router.post("/{invoice_id}/cancel")
def cancel(request: Request, invoice_id: int, user: User = Depends(require_permission("invoices.manage")), db: Session = Depends(get_db)):
    inv = _get(db, invoice_id)
    try:
        billing_service.cancel_invoice(db, inv, user, request)
    except ServiceError as e:
        return toast_response(e.message, "error", close_modal=False)
    return toast_response(f"Invoice {inv.invoice_number} dibatalkan", "warning", events=["invoicesChanged"], close_modal=False)


# --------------------------------------------------------------------------- Payment Webhooks (NO CSRF - verified by signature)
@webhook_router.post("/api/webhooks/payment/{provider}")
async def payment_webhook(provider: str, request: Request, db: Session = Depends(get_db)):
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"detail": "JSON tidak valid"}, status_code=400)
    code, body = payment_gateway_service.handle_webhook(db, provider, dict(request.headers), payload)
    return JSONResponse(body, status_code=code)
