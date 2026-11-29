"""Hotspot IP Binding management (MAC-based) with duplicate detection and bypass safety."""
from __future__ import annotations

from fastapi import Request
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.integrations.mikrotik import MikroTikError, get_mikrotik_client
from app.models import HotspotBinding, Package, Router, User
from app.schemas.hotspot import BindingForm
from app.services import router_service
from app.services.audit_service import audit, diff
from app.services.customer_service import ServiceError
from app.utils.pagination import Page, paginate
from app.utils.timeutil import now


def list_bindings(
    db: Session,
    *,
    q: str = "",
    router_id: int | None = None,
    binding_type: str = "",
    page: int = 1,
    per_page: int = 20,
) -> Page[HotspotBinding]:
    stmt = select(HotspotBinding)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(
            or_(
                HotspotBinding.name.ilike(like),
                HotspotBinding.mac_address.ilike(like),
                HotspotBinding.ip_address.ilike(like),
            )
        )
    if router_id:
        stmt = stmt.where(HotspotBinding.router_id == router_id)
    if binding_type:
        stmt = stmt.where(HotspotBinding.binding_type == binding_type)
    stmt = stmt.order_by(HotspotBinding.id.desc())
    return paginate(db, stmt, page, per_page)


def detect_duplicate_macs(db: Session) -> list[str]:
    rows = db.execute(
        select(HotspotBinding.mac_address)
        .group_by(HotspotBinding.mac_address)
        .having(func.count(HotspotBinding.id) > 1)
    )
    return [r[0] for r in rows]


def duplicate_mac_details(db: Session, routers_map: dict[int, Router] | None = None) -> list[dict]:
    """Return detailed locations (router, location, device name, IP, type) for MACs present on >1 router."""
    macs = detect_duplicate_macs(db)
    if not macs:
        return []
    if routers_map is None:
        routers_map = {r.id: r for r in db.scalars(select(Router))}
    bindings = list(
        db.scalars(
            select(HotspotBinding)
            .where(HotspotBinding.mac_address.in_(macs))
            .order_by(HotspotBinding.mac_address, HotspotBinding.router_id)
        )
    )
    grouped: dict[str, list[dict]] = {m: [] for m in macs}
    for b in bindings:
        r = routers_map.get(b.router_id) if b.router_id else None
        grouped[b.mac_address].append(
            {
                "id": b.id,
                "name": b.name,
                "router_name": r.name if r else "Tanpa Router",
                "router_location": (r.location or "") if r else "",
                "ip_address": b.ip_address or "-",
                "binding_type": b.binding_type,
            }
        )
    return [{"mac": m, "entries": grouped[m]} for m in macs if len(grouped[m]) > 1]


def _snapshot(b: HotspotBinding) -> dict:
    return {
        "name": b.name,
        "mac_address": b.mac_address,
        "ip_address": b.ip_address,
        "router_id": b.router_id,
        "package_id": b.package_id,
        "hotspot_profile": b.hotspot_profile,
        "binding_type": b.binding_type,
        "arp_interface": b.arp_interface,
        "dhcp_server": b.dhcp_server,
        "sync_dhcp_lease": b.sync_dhcp_lease,
        "sync_arp_static": b.sync_arp_static,
        "is_enabled": b.is_enabled,
    }


def _check_mac_unique(db: Session, router_id: int | None, mac: str, exclude_id: int | None = None) -> None:
    q = select(HotspotBinding.id).where(HotspotBinding.mac_address == mac)
    if router_id is not None:
        q = q.where(HotspotBinding.router_id == router_id)
    if exclude_id:
        q = q.where(HotspotBinding.id != exclude_id)
    if db.scalar(q):
        raise ServiceError("MAC address sudah terdaftar pada router ini", "mac_address")


def check_ip_usage(
    db: Session,
    ip_address: str,
    *,
    router_id: int | None = None,
    exclude_id: int | None = None,
    exclude_mac: str | None = None,
) -> dict:
    """Check whether an IP address is already used in local DB or live on MikroTik (IP Binding, DHCP Lease, ARP)."""
    conflicts: list[str] = []
    router_checked = False
    router_error: str | None = None
    norm_exclude_mac = (exclude_mac or "").replace("-", ":").upper().strip()

    # 1. Check local DB
    q = select(HotspotBinding).where(HotspotBinding.ip_address == ip_address)
    if router_id is not None:
        q = q.where(HotspotBinding.router_id == router_id)
    if exclude_id:
        q = q.where(HotspotBinding.id != exclude_id)
    for row in db.scalars(q):
        if norm_exclude_mac and row.mac_address == norm_exclude_mac:
            continue
        conflicts.append(f"Database Binding: {row.name} ({row.mac_address})")

    # 2. Check live on MikroTik router if selected
    if router_id is not None:
        router = db.get(Router, router_id)
        if router and router.is_active:
            try:
                client = get_mikrotik_client(router)
                router_checked = True

                for b in client.get_ip_bindings():
                    if ip_address in (b.get("address"), b.get("to_address")):
                        mac = (b.get("mac_address") or "").upper()
                        if norm_exclude_mac and mac == norm_exclude_mac:
                            continue
                        label = b.get("comment") or mac or "tanpa nama"
                        conflicts.append(f"MikroTik IP Binding: {label} ({mac})")

                for d in client.get_dhcp_leases():
                    if d.get("address") == ip_address:
                        mac = (d.get("mac_address") or "").upper()
                        if norm_exclude_mac and mac == norm_exclude_mac:
                            continue
                        label = d.get("comment") or mac or "DHCP"
                        conflicts.append(f"MikroTik DHCP Lease: {label} ({mac})")

                for a in client.get_arp_entries():
                    if a.get("address") == ip_address:
                        mac = (a.get("mac_address") or "").upper()
                        if norm_exclude_mac and mac == norm_exclude_mac:
                            continue
                        label = a.get("comment") or a.get("interface") or "ARP"
                        conflicts.append(f"MikroTik ARP: {label} ({mac})")
            except MikroTikError as exc:
                router_error = str(exc)

    # Deduplicate while preserving order
    unique_conflicts = list(dict.fromkeys(conflicts))
    return {
        "in_use": bool(unique_conflicts),
        "conflicts": unique_conflicts,
        "router_checked": router_checked,
        "router_error": router_error,
    }


def _check_ip_unique(
    db: Session,
    router_id: int | None,
    ip_address: str | None,
    *,
    exclude_id: int | None = None,
    exclude_mac: str | None = None,
) -> None:
    if not ip_address:
        return
    res = check_ip_usage(db, ip_address, router_id=router_id, exclude_id=exclude_id, exclude_mac=exclude_mac)
    if res["in_use"]:
        raise ServiceError(f"IP {ip_address} sudah dipakai ({'; '.join(res['conflicts'][:2])})", "ip_address")


def create_binding(db: Session, form: BindingForm, user: User, request: Request | None = None) -> HotspotBinding:
    _check_mac_unique(db, form.router_id, form.mac_address)
    _check_ip_unique(db, form.router_id, form.ip_address, exclude_mac=form.mac_address)
    pkg = db.get(Package, form.package_id) if form.package_id else None
    profile = form.hotspot_profile or (pkg.mikrotik_profile if pkg else None)
    ts = now()
    b = HotspotBinding(
        customer_id=form.customer_id,
        name=form.name,
        mac_address=form.mac_address,
        ip_address=form.ip_address,
        router_id=form.router_id,
        package_id=form.package_id,
        hotspot_profile=profile,
        installation_date=form.installation_date or ts.date(),
        binding_type=form.binding_type,
        bypass_confirmed_by=user.id if form.binding_type == "bypassed" else None,
        bypass_confirmed_at=ts if form.binding_type == "bypassed" else None,
        arp_interface=form.arp_interface,
        dhcp_server=form.dhcp_server,
        sync_dhcp_lease=form.sync_dhcp_lease,
        sync_arp_static=form.sync_arp_static,
        download_kbps=form.download_kbps or (pkg.download_kbps if pkg else None),
        upload_kbps=form.upload_kbps or (pkg.upload_kbps if pkg else None),
        sync_simple_queue=form.sync_simple_queue,
        queue_parent=form.queue_parent or (pkg.queue_name if pkg else None),
        is_enabled=form.is_enabled,
        notes=form.notes,
    )
    db.add(b)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise ServiceError("MAC address duplikat pada router yang sama", "mac_address") from exc

    if b.router_id:
        router_service.sync_binding(db, b)

    audit(db, "binding.create", f"Tambah Hotspot Binding {b.name} ({b.mac_address}, {b.binding_type})",
          user=user, request=request, entity_type="binding", entity_id=b.id, changes=_snapshot(b))
    db.commit()
    return b


def update_binding(db: Session, b: HotspotBinding, form: BindingForm, user: User, request: Request | None = None) -> HotspotBinding:
    old_mac = b.mac_address
    _check_mac_unique(db, form.router_id, form.mac_address, exclude_id=b.id)
    _check_ip_unique(db, form.router_id, form.ip_address, exclude_id=b.id, exclude_mac=old_mac or form.mac_address)
    before = _snapshot(b)
    pkg = db.get(Package, form.package_id) if form.package_id else None
    b.customer_id = form.customer_id
    b.name = form.name
    b.mac_address = form.mac_address
    b.ip_address = form.ip_address
    b.router_id = form.router_id
    b.package_id = form.package_id
    b.hotspot_profile = form.hotspot_profile or (pkg.mikrotik_profile if pkg else b.hotspot_profile)
    b.installation_date = form.installation_date or b.installation_date
    b.binding_type = form.binding_type
    if form.binding_type == "bypassed":
        b.bypass_confirmed_by = user.id
        b.bypass_confirmed_at = now()
    b.arp_interface = form.arp_interface
    b.dhcp_server = form.dhcp_server
    b.sync_dhcp_lease = form.sync_dhcp_lease
    b.sync_arp_static = form.sync_arp_static
    b.download_kbps = form.download_kbps if form.download_kbps is not None else (pkg.download_kbps if pkg else b.download_kbps)
    b.upload_kbps = form.upload_kbps if form.upload_kbps is not None else (pkg.upload_kbps if pkg else b.upload_kbps)
    b.sync_simple_queue = form.sync_simple_queue
    b.queue_parent = form.queue_parent or (pkg.queue_name if pkg else b.queue_parent)
    b.is_enabled = form.is_enabled
    b.notes = form.notes
    db.flush()

    if b.router_id:
        router_service.sync_binding(db, b, old_mac=old_mac)

    audit(db, "binding.update", f"Ubah Hotspot Binding {b.name} ({b.mac_address})",
          user=user, request=request, entity_type="binding", entity_id=b.id, changes=diff(before, _snapshot(b)))
    db.commit()
    return b


def toggle_binding(db: Session, b: HotspotBinding, user: User, request: Request | None = None) -> HotspotBinding:
    b.is_enabled = not b.is_enabled
    if b.router_id:
        router_service.sync_binding(db, b)
    audit(db, "binding.toggle", f"Binding {b.mac_address} -> {'aktif' if b.is_enabled else 'nonaktif'}",
          user=user, request=request, entity_type="binding", entity_id=b.id)
    db.commit()
    return b


def delete_binding(db: Session, b: HotspotBinding, user: User, request: Request | None = None) -> None:
    if b.router_id:
        router = db.get(Router, b.router_id)
        if router and router.is_active:
            try:
                client = get_mikrotik_client(router)
                client.remove_ip_binding(b.mac_address)
                if b.sync_dhcp_lease:
                    client.remove_dhcp_lease(b.mac_address)
                if b.sync_arp_static:
                    client.remove_arp_entry(b.mac_address)
                if b.sync_simple_queue:
                    client.remove_simple_queue(b.ip_address, name=b.name)
            except MikroTikError:
                pass
    mac, name, bid = b.mac_address, b.name, b.id
    db.delete(b)
    audit(db, "binding.delete", f"Hapus binding {name} ({mac})", user=user, request=request,
          entity_type="binding", entity_id=bid)
    db.commit()
