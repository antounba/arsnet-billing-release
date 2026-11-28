"""PPPoE customer management (CRUD)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import csrf_protect, require_permission
from app.models import Customer, HotspotBinding, Router, User
from app.models.customer import CUSTOMER_STATUS_LABELS
from app.repositories import customer_repo
from app.schemas.customer import CustomerForm
from app.services import customer_service, package_service
from app.services.audit_service import audit
from app.services.customer_service import ServiceError
from app.templating import is_htmx, render
from app.utils.forms import parse_form
from app.utils.htmx import int_or_none, toast_response
from app.utils.timeutil import today

router = APIRouter(prefix="/customers", dependencies=[Depends(csrf_protect)])


def _get_customer(db: Session, customer_id: int) -> Customer:
    c = db.get(Customer, customer_id)
    if c is None:
        raise HTTPException(404, "Pelanggan tidak ditemukan")
    return c


def _form_ctx(db: Session, customer: Customer | None, values: dict, errors: dict) -> dict:
    current_pkg = (
        customer.pppoe.package_id
        if customer and customer.pppoe
        else (customer.primary_binding.package_id if customer and customer.primary_binding else None)
    )
    unlinked_bindings = (
        list(
            db.scalars(
                select(HotspotBinding)
                .where(HotspotBinding.customer_id.is_(None))
                .order_by(HotspotBinding.name)
            )
        )
        if customer is None
        else []
    )
    return {
        "customer": customer,
        "values": values,
        "errors": errors,
        "packages": package_service.active_packages(db, None, include_id=current_pkg),
        "pppoe_packages": package_service.active_packages(db, "pppoe", include_id=current_pkg),
        "routers": list(db.scalars(select(Router).order_by(Router.is_default.desc(), Router.name))),
        "unlinked_bindings": unlinked_bindings,
        "statuses": CUSTOMER_STATUS_LABELS,
    }


def _values_from_customer(c: Customer) -> dict:
    p = c.pppoe
    b = c.primary_binding
    return {
        "service_type": c.service_type or "pppoe",
        "name": c.name,
        "phone": c.phone or "",
        "address": c.address or "",
        "installation_date": c.installation_date.isoformat() if c.installation_date else "",
        "due_day": c.due_day,
        "installation_fee": int(c.installation_fee or 0),
        "monthly_fee": int(c.monthly_fee or 0),
        "status": c.status,
        "notes": c.notes or "",
        "pppoe_username": p.username if p else "",
        "package_id": p.package_id if p else (b.package_id if b and b.package_id else ""),
        "router_id": p.router_id if p and p.router_id else (b.router_id if b and b.router_id else ""),
        "ip_address": (p.ip_address or "") if p else ((b.ip_address or "") if b else ""),
        "mac_address": (p.mac_address or "") if p else ((b.mac_address or "") if b else ""),
        "binding_type": b.binding_type if b else "bypassed",
        "confirm_bypass": (b.binding_type == "bypassed") if b else False,
        "hotspot_server": (b.hotspot_profile or "") if b else "",
        "arp_interface": (b.arp_interface or "") if b else "",
        "dhcp_server": (b.dhcp_server or "") if b else "",
        "sync_dhcp_lease": b.sync_dhcp_lease if b else True,
        "sync_arp_static": b.sync_arp_static if b else True,
        "download_mbps": f"{b.download_kbps / 1000:g}" if (b and b.download_kbps) else "",
        "upload_mbps": f"{b.upload_kbps / 1000:g}" if (b and b.upload_kbps) else "",
        "sync_simple_queue": b.sync_simple_queue if b else True,
        "queue_parent": (b.queue_parent or "") if b else "",
    }


@router.get("")
def list_page(
    request: Request,
    q: str = "",
    status: str = "",
    service_type: str = "",
    package_id: str = "",
    router_id: str = "",
    conn: str = "",
    page: int = 1,
    user: User = Depends(require_permission("customers.view")),
    db: Session = Depends(get_db),
):
    result = customer_repo.list_customers(
        db, q=q.strip()[:60], status=status, service_type=service_type, package_id=int_or_none(package_id),
        router_id=int_or_none(router_id), conn=conn, page=page,
    )
    ctx = {
        "active_menu": "customers",
        "page": result,
        "filters": {"q": q, "status": status, "service_type": service_type, "package_id": package_id, "router_id": router_id, "conn": conn},
        "packages": package_service.active_packages(db),
        "routers": list(db.scalars(select(Router).order_by(Router.name))),
        "statuses": CUSTOMER_STATUS_LABELS,
    }
    if is_htmx(request) and request.headers.get("HX-Target") == "customer-table":
        return render(request, "customers/_table.html", ctx)
    return render(request, "customers/index.html", ctx)


@router.get("/new")
def new_form(
    request: Request,
    service_type: str = "binding",
    user: User = Depends(require_permission("customers.manage")),
    db: Session = Depends(get_db),
):
    from app.services import router_service

    stype = service_type if service_type in ("pppoe", "binding") else "binding"
    values = {
        "service_type": stype,
        "router_id": router_service.get_default_router_id(db) or "",
        "due_day": 10,
        "status": "active",
        "binding_type": "bypassed",
        "sync_dhcp_lease": True,
        "sync_arp_static": True,
        "sync_simple_queue": True,
        "installation_date": today().isoformat(),
    }
    return render(request, "customers/_form.html", _form_ctx(db, None, values, {}))


@router.post("")
async def create(request: Request, user: User = Depends(require_permission("customers.manage")), db: Session = Depends(get_db)):
    data = dict(await request.form())
    data.pop("csrf_token", None)
    data.setdefault("service_type", "pppoe")
    data.setdefault("confirm_bypass", "false")
    data.setdefault("sync_dhcp_lease", "true")
    data.setdefault("sync_arp_static", "true")
    data.setdefault("sync_simple_queue", "true")
    form, errors = parse_form(CustomerForm, data)
    if form:
        try:
            c = customer_service.create_customer(db, form, user, request)
            return toast_response(f"Pelanggan {c.customer_code} berhasil ditambahkan", events=["customersChanged"])
        except ServiceError as e:
            errors = {e.field: e.message}
    return render(request, "customers/_form.html", _form_ctx(db, None, data, errors))


@router.get("/{customer_id}")
def detail(request: Request, customer_id: int, user: User = Depends(require_permission("customers.view")),
           db: Session = Depends(get_db)):
    c = _get_customer(db, customer_id)
    return render(
        request,
        "customers/detail.html",
        {
            "active_menu": "customers",
            "c": c,
            "outstanding": customer_repo.outstanding_for_customer(db, c.id),
            "invoices": customer_repo.invoices_for_customer(db, c.id),
            "payments": customer_repo.payments_for_customer(db, c.id),
            "statuses": CUSTOMER_STATUS_LABELS,
        },
    )


@router.get("/{customer_id}/edit")
def edit_form(request: Request, customer_id: int, user: User = Depends(require_permission("customers.manage")),
              db: Session = Depends(get_db)):
    c = _get_customer(db, customer_id)
    return render(request, "customers/_form.html", _form_ctx(db, c, _values_from_customer(c), {}))


@router.post("/{customer_id}/edit")
async def update(request: Request, customer_id: int, user: User = Depends(require_permission("customers.manage")),
                 db: Session = Depends(get_db)):
    c = _get_customer(db, customer_id)
    data = dict(await request.form())
    data.pop("csrf_token", None)
    data.setdefault("service_type", c.service_type or "pppoe")
    data.setdefault("confirm_bypass", "false")
    data.setdefault("sync_dhcp_lease", "true")
    data.setdefault("sync_arp_static", "true")
    data.setdefault("sync_simple_queue", "true")
    form, errors = parse_form(CustomerForm, data)
    if form:
        try:
            customer_service.update_customer(db, c, form, user, request)
            return toast_response(f"Pelanggan {c.customer_code} berhasil diperbarui", events=["customersChanged"])
        except ServiceError as e:
            db.rollback()
            c = _get_customer(db, customer_id)
            errors = {e.field: e.message}
    return render(request, "customers/_form.html", _form_ctx(db, c, data, errors))


@router.post("/{customer_id}/delete")
def delete(request: Request, customer_id: int, user: User = Depends(require_permission("customers.delete")),
           db: Session = Depends(get_db)):
    c = _get_customer(db, customer_id)
    code = c.customer_code
    try:
        customer_service.delete_customer(db, c, user, request)
    except ServiceError as e:
        return toast_response(e.message, "error", close_modal=False)
    redirect = "/customers" if request.headers.get("HX-Current-URL", "").rstrip("/").endswith(f"/customers/{customer_id}") else None
    return toast_response(f"Pelanggan {code} dihapus", events=["customersChanged"], redirect=redirect)


@router.get("/{customer_id}/secret")
def reveal_secret(request: Request, customer_id: int, user: User = Depends(require_permission("customers.manage")),
                  db: Session = Depends(get_db)):
    c = _get_customer(db, customer_id)
    pwd = customer_service.reveal_pppoe_password(c)
    audit(db, "customer.reveal_secret", f"Lihat password PPPoE {c.customer_code}", user=user, request=request,
          entity_type="customer", entity_id=c.id, commit=True)
    return render(request, "customers/_secret.html", {"password": pwd})


@router.post("/{customer_id}/suspend")
def suspend(request: Request, customer_id: int, user: User = Depends(require_permission("customers.manage")),
            db: Session = Depends(get_db)):
    c = _get_customer(db, customer_id)
    customer_service.suspend_customer(db, c, "Suspend manual oleh admin", user=user, request=request)
    return toast_response(f"Pelanggan {c.customer_code} disuspend", "warning", events=["customersChanged"], close_modal=False)


@router.post("/{customer_id}/reactivate")
def reactivate(request: Request, customer_id: int, user: User = Depends(require_permission("customers.manage")),
               db: Session = Depends(get_db)):
    c = _get_customer(db, customer_id)
    customer_service.reactivate_customer(db, c, "Aktivasi manual oleh admin", user=user, request=request)
    return toast_response(f"Pelanggan {c.customer_code} diaktifkan kembali", events=["customersChanged"], close_modal=False)


@router.post("/{customer_id}/sync")
def sync_router(request: Request, customer_id: int, user: User = Depends(require_permission("customers.manage")),
                db: Session = Depends(get_db)):
    c = _get_customer(db, customer_id)
    ok, msg = customer_service.sync_customer_service(db, c)
    db.commit()
    return toast_response(msg, "success" if ok else "warning", events=["customersChanged"], close_modal=False)
