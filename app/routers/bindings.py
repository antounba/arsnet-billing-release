"""Hotspot MAC IP Binding routes."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import csrf_protect, require_permission
from app.integrations.mikrotik import MikroTikError
from app.models import Customer, HotspotBinding, Package, Router, User
from app.schemas.hotspot import BindingForm
from app.services import binding_service, package_service, router_service
from app.services.customer_service import ServiceError
from app.templating import is_htmx, render
from app.utils.forms import parse_form, validate_ip
from app.utils.htmx import int_or_none, toast_response
from app.utils.timeutil import today

router = APIRouter(prefix="/bindings", dependencies=[Depends(csrf_protect)])


def _get(db: Session, binding_id: int) -> HotspotBinding:
    b = db.get(HotspotBinding, binding_id)
    if b is None:
        raise HTTPException(404, "Binding tidak ditemukan")
    return b


def _form_ctx(db: Session, binding: HotspotBinding | None, values: dict, errors: dict) -> dict:
    return {
        "binding": binding,
        "values": values,
        "errors": errors,
        "routers": list(db.scalars(select(Router).order_by(Router.name))),
        "packages": package_service.active_packages(db, "hotspot"),
        "customers": list(db.scalars(select(Customer).order_by(Customer.name).limit(200))),
    }


def _values(b: HotspotBinding) -> dict:
    return {
        "name": b.name,
        "customer_id": b.customer_id or "",
        "mac_address": b.mac_address,
        "ip_address": b.ip_address or "",
        "router_id": b.router_id or "",
        "package_id": b.package_id or "",
        "hotspot_profile": b.hotspot_profile or "",
        "installation_date": b.installation_date.isoformat() if b.installation_date else "",
        "binding_type": b.binding_type,
        "confirm_bypass": b.binding_type == "bypassed",
        "arp_interface": b.arp_interface or "",
        "dhcp_server": b.dhcp_server or "",
        "sync_dhcp_lease": b.sync_dhcp_lease,
        "sync_arp_static": b.sync_arp_static,
        "download_mbps": f"{b.download_kbps / 1000:g}" if b.download_kbps else "",
        "upload_mbps": f"{b.upload_kbps / 1000:g}" if b.upload_kbps else "",
        "sync_simple_queue": b.sync_simple_queue,
        "queue_parent": b.queue_parent or "",
        "is_enabled": b.is_enabled,
        "notes": b.notes or "",
    }


@router.get("")
def list_page(
    request: Request,
    q: str = "",
    router_id: str = "",
    binding_type: str = "",
    page: int = 1,
    user: User = Depends(require_permission("bindings.view")),
    db: Session = Depends(get_db),
):
    result = binding_service.list_bindings(
        db, q=q.strip()[:60], router_id=int_or_none(router_id), binding_type=binding_type, page=page
    )
    routers_map = {r.id: r for r in db.scalars(select(Router))}
    packages_map = {p.id: p for p in db.scalars(select(Package))}
    ctx = {
        "active_menu": "bindings",
        "page": result,
        "filters": {"q": q, "router_id": router_id, "binding_type": binding_type},
        "routers": list(routers_map.values()),
        "routers_map": routers_map,
        "packages_map": packages_map,
        "duplicate_macs": binding_service.detect_duplicate_macs(db),
        "duplicate_mac_details": binding_service.duplicate_mac_details(db, routers_map),
    }
    if is_htmx(request) and request.headers.get("HX-Target") == "binding-table":
        return render(request, "bindings/_table.html", ctx)
    return render(request, "bindings/index.html", ctx)


@router.get("/check-ip")
def check_ip(
    request: Request,
    ip_address: str = "",
    router_id: str = "",
    mac_address: str = "",
    exclude_id: str = "",
    user: User = Depends(require_permission("bindings.manage")),
    db: Session = Depends(get_db),
):
    ip_raw = ip_address.strip()
    if not ip_raw:
        return render(request, "bindings/_ip_check.html", {"state": "empty"})
    try:
        ip_clean = validate_ip(ip_raw)
    except ValueError:
        return render(request, "bindings/_ip_check.html", {"state": "invalid", "ip": ip_raw})

    res = binding_service.check_ip_usage(
        db,
        ip_clean or ip_raw,
        router_id=int_or_none(router_id),
        exclude_id=int_or_none(exclude_id),
        exclude_mac=mac_address,
    )
    return render(
        request,
        "bindings/_ip_check.html",
        {
            "state": "used" if res["in_use"] else "available",
            "ip": ip_clean,
            "conflicts": res["conflicts"],
            "router_checked": res["router_checked"],
            "router_error": res["router_error"],
        },
    )


@router.get("/new")
def new_form(request: Request, user: User = Depends(require_permission("bindings.manage")), db: Session = Depends(get_db)):
    values = {
        "router_id": router_service.get_default_router_id(db) or "",
        "binding_type": "regular",
        "sync_dhcp_lease": True,
        "sync_arp_static": True,
        "sync_simple_queue": True,
        "is_enabled": True,
        "installation_date": today().isoformat(),
    }
    return render(request, "bindings/_form.html", _form_ctx(db, None, values, {}))


@router.post("/pull")
async def pull_from_router(request: Request, user: User = Depends(require_permission("bindings.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    rid = int_or_none(str(form.get("router_id") or ""))
    if not rid:
        return toast_response("Pilih router MikroTik terlebih dahulu", "error", close_modal=False)
    r = db.get(Router, rid)
    if r is None:
        return toast_response("Router tidak ditemukan", "error", close_modal=False)
    try:
        res = router_service.pull_ip_bindings(db, r, user=user, request=request)
        return toast_response(
            f"Tarik IP Binding {r.name}: {res['imported']} baru, {res['updated']} diperbarui (total {res['total']})",
            events=["bindingsChanged"],
            close_modal=False,
        )
    except MikroTikError as exc:
        return toast_response(f"Gagal menarik dari {r.name}: {exc}", "error", close_modal=False)


@router.post("")
async def create(request: Request, user: User = Depends(require_permission("bindings.manage")), db: Session = Depends(get_db)):
    data = dict(await request.form())
    data.pop("csrf_token", None)
    data.setdefault("confirm_bypass", "false")
    data.setdefault("sync_dhcp_lease", "false")
    data.setdefault("sync_arp_static", "false")
    data.setdefault("sync_simple_queue", "false")
    data.setdefault("is_enabled", "false")
    form, errors = parse_form(BindingForm, data)
    if form:
        try:
            b = binding_service.create_binding(db, form, user, request)
            return toast_response(f"Binding {b.mac_address} ditambahkan & disinkronkan", events=["bindingsChanged"])
        except ServiceError as e:
            errors = {e.field: e.message}
    return render(request, "bindings/_form.html", _form_ctx(db, None, data, errors))


@router.get("/{binding_id}/edit")
def edit_form(request: Request, binding_id: int, user: User = Depends(require_permission("bindings.manage")), db: Session = Depends(get_db)):
    b = _get(db, binding_id)
    return render(request, "bindings/_form.html", _form_ctx(db, b, _values(b), {}))


@router.post("/{binding_id}/edit")
async def update(request: Request, binding_id: int, user: User = Depends(require_permission("bindings.manage")), db: Session = Depends(get_db)):
    b = _get(db, binding_id)
    data = dict(await request.form())
    data.pop("csrf_token", None)
    data.setdefault("confirm_bypass", "false")
    data.setdefault("sync_dhcp_lease", "false")
    data.setdefault("sync_arp_static", "false")
    data.setdefault("sync_simple_queue", "false")
    data.setdefault("is_enabled", "false")
    form, errors = parse_form(BindingForm, data)
    if form:
        try:
            binding_service.update_binding(db, b, form, user, request)
            return toast_response(f"Binding {b.mac_address} diperbarui", events=["bindingsChanged"])
        except ServiceError as e:
            errors = {e.field: e.message}
    return render(request, "bindings/_form.html", _form_ctx(db, b, data, errors))


@router.post("/{binding_id}/toggle")
def toggle(request: Request, binding_id: int, user: User = Depends(require_permission("bindings.manage")), db: Session = Depends(get_db)):
    b = _get(db, binding_id)
    binding_service.toggle_binding(db, b, user, request)
    return toast_response(f"Binding {b.mac_address} {'diaktifkan' if b.is_enabled else 'dinonaktifkan'}",
                          events=["bindingsChanged"], close_modal=False)


@router.post("/{binding_id}/sync")
def sync_one(request: Request, binding_id: int, user: User = Depends(require_permission("bindings.manage")), db: Session = Depends(get_db)):
    b = _get(db, binding_id)
    ok, msg = router_service.sync_binding(db, b)
    db.commit()
    return toast_response(msg, "success" if ok else "warning", events=["bindingsChanged"], close_modal=False)


@router.post("/{binding_id}/convert-customer")
def convert_to_customer(
    request: Request,
    binding_id: int,
    user: User = Depends(require_permission("customers.manage")),
    db: Session = Depends(get_db),
):
    from app.services import customer_service

    b = _get(db, binding_id)
    c = customer_service.convert_binding_to_customer(db, b, user, request)
    return toast_response(
        f"Binding {b.name} terdaftar sebagai pelanggan {c.customer_code}",
        events=["bindingsChanged"],
        close_modal=False,
        redirect=f"/customers/{c.id}",
    )


@router.post("/{binding_id}/to-map")
def send_to_map(
    request: Request,
    binding_id: int,
    user: User = Depends(require_permission("bindings.manage")),
    db: Session = Depends(get_db),
):
    from app.services import topology_service

    b = _get(db, binding_id)
    try:
        dev, created = topology_service.add_from_binding(db, b, user=user)
    except ServiceError as exc:
        return toast_response(exc.message, "warning", close_modal=False)
    verb = "ditambahkan ke" if created else "diperbarui di"
    return toast_response(
        f"{dev.name} ({dev.ip_address}) {verb} Topologi Map · Status: {dev.status.upper()}",
        "success" if dev.status == "online" else "warning",
        close_modal=False,
    )


@router.post("/{binding_id}/delete")
def delete(request: Request, binding_id: int, user: User = Depends(require_permission("bindings.manage")), db: Session = Depends(get_db)):
    b = _get(db, binding_id)
    mac = b.mac_address
    binding_service.delete_binding(db, b, user, request)
    return toast_response(f"Binding {mac} dihapus", events=["bindingsChanged"], close_modal=False)
