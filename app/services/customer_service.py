"""Customer business logic (create/update/delete/suspend/reactivate for PPPoE & Hotspot Binding)."""
from __future__ import annotations

import re
from decimal import Decimal

from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Customer, HotspotBinding, Invoice, Package, PPPoECustomer, Router, User
from app.schemas.customer import CustomerForm
from app.security import decrypt_secret, encrypt_secret
from app.services.audit_service import audit, diff
from app.utils.timeutil import now


class ServiceError(Exception):
    def __init__(self, message: str, field: str = "__all__") -> None:
        super().__init__(message)
        self.message = message
        self.field = field


def next_customer_code(db: Session) -> str:
    prefix = get_settings().customer_code_prefix
    codes = db.scalars(select(Customer.customer_code).where(Customer.customer_code.like(f"{prefix}-%")))
    max_n = 0
    for code in codes:
        m = re.match(rf"^{re.escape(prefix)}-(\d+)$", code)
        if m:
            max_n = max(max_n, int(m.group(1)))
    return f"{prefix}-{max_n + 1:05d}"


def _validate_pppoe_refs(db: Session, form: CustomerForm, pppoe_id: int | None) -> Package:
    pkg = db.get(Package, form.package_id) if form.package_id else None
    if pkg is None or pkg.service_type != "pppoe":
        raise ServiceError("Paket PPPoE tidak ditemukan", "package_id")
    if form.router_id is not None and db.get(Router, form.router_id) is None:
        raise ServiceError("Router tidak ditemukan", "router_id")
    q = select(PPPoECustomer.id).where(func.lower(PPPoECustomer.username) == (form.pppoe_username or "").lower())
    if pppoe_id:
        q = q.where(PPPoECustomer.id != pppoe_id)
    if db.scalar(q):
        raise ServiceError("Username PPPoE sudah digunakan", "pppoe_username")
    if form.mac_address:
        q = select(PPPoECustomer.id).where(PPPoECustomer.mac_address == form.mac_address)
        if pppoe_id:
            q = q.where(PPPoECustomer.id != pppoe_id)
        if db.scalar(q):
            raise ServiceError("MAC address sudah dipakai pelanggan lain", "mac_address")
    return pkg


def _validate_binding_refs(
    db: Session,
    form: CustomerForm,
    binding_id: int | None,
    *,
    old_mac: str | None = None,
) -> Package | None:
    from app.services import binding_service

    pkg = db.get(Package, form.package_id) if form.package_id else None
    if form.package_id and pkg is None:
        raise ServiceError("Paket tidak ditemukan", "package_id")
    if form.router_id is not None and db.get(Router, form.router_id) is None:
        raise ServiceError("Router tidak ditemukan", "router_id")
    if not form.mac_address:
        raise ServiceError("MAC address wajib diisi", "mac_address")
    binding_service._check_mac_unique(db, form.router_id, form.mac_address, exclude_id=binding_id)
    binding_service._check_ip_unique(
        db, form.router_id, form.ip_address, exclude_id=binding_id, exclude_mac=old_mac or form.mac_address
    )
    return pkg


def _snapshot(c: Customer) -> dict:
    p = c.pppoe
    b = c.primary_binding
    return {
        "service_type": c.service_type,
        "name": c.name,
        "phone": c.phone,
        "address": c.address,
        "installation_date": str(c.installation_date) if c.installation_date else None,
        "due_day": c.due_day,
        "installation_fee": str(c.installation_fee),
        "monthly_fee": str(c.monthly_fee),
        "status": c.status,
        "pppoe_username": p.username if p else None,
        "package_id": p.package_id if p else (b.package_id if b else None),
        "router_id": p.router_id if p else (b.router_id if b else None),
        "ip_address": p.ip_address if p else (b.ip_address if b else None),
        "mac_address": p.mac_address if p else (b.mac_address if b else None),
    }


def create_customer(db: Session, form: CustomerForm, user: User, request: Request | None = None) -> Customer:
    ts = now()
    existing_binding: HotspotBinding | None = None
    if form.service_type == "pppoe":
        if not form.pppoe_password:
            raise ServiceError("Password PPPoE wajib diisi", "pppoe_password")
        pkg = _validate_pppoe_refs(db, form, None)
        default_fee = pkg.monthly_price
    else:
        if form.existing_binding_id:
            existing_binding = db.get(HotspotBinding, form.existing_binding_id)
            if existing_binding is None:
                raise ServiceError("Data Hotspot Binding yang dipilih tidak ditemukan", "existing_binding_id")
            if existing_binding.customer_id is not None:
                raise ServiceError("Hotspot Binding tersebut sudah tertaut ke pelanggan lain", "existing_binding_id")
        pkg = _validate_binding_refs(db, form, existing_binding.id if existing_binding else None)
        default_fee = (pkg.monthly_price if pkg and Decimal(pkg.monthly_price or 0) > 0 else (pkg.voucher_price if pkg else Decimal(0)))

    customer = Customer(
        customer_code=next_customer_code(db),
        service_type=form.service_type,
        name=form.name,
        phone=form.phone,
        address=form.address,
        installation_date=form.installation_date or ts.date(),
        due_day=form.due_day,
        installation_fee=form.installation_fee,
        monthly_fee=form.monthly_fee if form.monthly_fee > 0 else default_fee,
        status=form.status,
        notes=form.notes,
    )
    if form.status == "suspended":
        customer.suspend_reason = "Manual (admin)"
        customer.suspended_at = ts

    if form.service_type == "pppoe":
        customer.pppoe = PPPoECustomer(
            username=form.pppoe_username or "",
            password_encrypted=encrypt_secret(form.pppoe_password),
            package_id=pkg.id,  # type: ignore[union-attr]
            router_id=form.router_id,
            ip_address=form.ip_address,
            mac_address=form.mac_address,
        )

    db.add(customer)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise ServiceError("Data bentrok dengan pelanggan lain (kode/username/MAC).") from exc

    target_binding: HotspotBinding | None = None
    if form.service_type == "binding":
        if existing_binding is not None:
            existing_binding.customer_id = customer.id
            existing_binding.name = customer.name
            existing_binding.mac_address = form.mac_address or existing_binding.mac_address
            existing_binding.ip_address = form.ip_address
            existing_binding.router_id = form.router_id
            existing_binding.package_id = pkg.id if pkg else existing_binding.package_id
            existing_binding.hotspot_profile = form.hotspot_server or existing_binding.hotspot_profile
            existing_binding.binding_type = form.binding_type
            if form.binding_type == "bypassed":
                existing_binding.bypass_confirmed_by = user.id
                existing_binding.bypass_confirmed_at = ts
            existing_binding.arp_interface = form.arp_interface or existing_binding.arp_interface
            existing_binding.dhcp_server = form.dhcp_server or existing_binding.dhcp_server
            existing_binding.sync_dhcp_lease = form.sync_dhcp_lease
            existing_binding.sync_arp_static = form.sync_arp_static
            existing_binding.download_kbps = form.download_kbps or (pkg.download_kbps if pkg else existing_binding.download_kbps)
            existing_binding.upload_kbps = form.upload_kbps or (pkg.upload_kbps if pkg else existing_binding.upload_kbps)
            existing_binding.sync_simple_queue = form.sync_simple_queue
            existing_binding.queue_parent = form.queue_parent or (pkg.queue_name if pkg else existing_binding.queue_parent)
            existing_binding.is_enabled = (customer.status != "inactive")
            if customer.status == "suspended":
                existing_binding.binding_type = "blocked"
            existing_binding.notes = customer.notes or existing_binding.notes
            target_binding = existing_binding
        else:
            target_binding = HotspotBinding(
                customer_id=customer.id,
                name=customer.name,
                mac_address=form.mac_address or "",
                ip_address=form.ip_address,
                router_id=form.router_id,
                package_id=pkg.id if pkg else None,
                hotspot_profile=form.hotspot_server,
                installation_date=customer.installation_date,
                binding_type="blocked" if customer.status == "suspended" else form.binding_type,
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
                is_enabled=(customer.status != "inactive"),
                notes=customer.notes,
            )
            db.add(target_binding)
        db.flush()

    audit(
        db,
        "customer.create",
        f"Tambah pelanggan {customer.service_type.upper()} {customer.customer_code} - {customer.name}",
        user=user,
        request=request,
        entity_type="customer",
        entity_id=customer.id,
        changes=_snapshot(customer),
    )

    from app.services import router_service

    if customer.service_type == "pppoe" and customer.pppoe and customer.pppoe.router_id:
        router_service.sync_pppoe_customer(db, customer)
    elif target_binding and target_binding.router_id:
        router_service.sync_binding(db, target_binding)

    db.commit()
    return customer


def update_customer(db: Session, customer: Customer, form: CustomerForm, user: User, request: Request | None = None) -> Customer:
    before = _snapshot(customer)
    old_status = customer.status
    ts = now()

    old_mac: str | None = None
    if form.service_type == "pppoe":
        pppoe = customer.pppoe
        pkg = _validate_pppoe_refs(db, form, pppoe.id if pppoe else None)
        default_fee = pkg.monthly_price
    else:
        binding = customer.primary_binding
        old_mac = binding.mac_address if binding else None
        pkg = _validate_binding_refs(db, form, binding.id if binding else None, old_mac=old_mac)
        default_fee = (pkg.monthly_price if pkg and Decimal(pkg.monthly_price or 0) > 0 else (pkg.voucher_price if pkg else Decimal(0)))

    customer.service_type = form.service_type
    customer.name = form.name
    customer.phone = form.phone
    customer.address = form.address
    customer.installation_date = form.installation_date or customer.installation_date
    customer.due_day = form.due_day
    customer.installation_fee = form.installation_fee
    customer.monthly_fee = form.monthly_fee if form.monthly_fee > 0 else default_fee
    customer.status = form.status
    customer.notes = form.notes
    if form.status == "suspended" and old_status != "suspended":
        customer.suspend_reason = "Manual (admin)"
        customer.suspended_at = ts
    elif form.status != "suspended":
        customer.suspend_reason = None
        customer.suspended_at = None

    synced_binding: HotspotBinding | None = None
    if form.service_type == "pppoe":
        pppoe = customer.pppoe
        if pppoe is None:
            if not form.pppoe_password:
                raise ServiceError("Password PPPoE wajib diisi", "pppoe_password")
            pppoe = PPPoECustomer(password_encrypted=encrypt_secret(form.pppoe_password))
            customer.pppoe = pppoe
        elif form.pppoe_password:
            pppoe.password_encrypted = encrypt_secret(form.pppoe_password)
        pppoe.username = form.pppoe_username or ""
        pppoe.package_id = pkg.id  # type: ignore[union-attr]
        pppoe.router_id = form.router_id
        pppoe.ip_address = form.ip_address
        pppoe.mac_address = form.mac_address
    else:
        b = customer.primary_binding
        if b is None:
            b = HotspotBinding(customer_id=customer.id, installation_date=customer.installation_date)
            db.add(b)
        b.name = customer.name
        b.mac_address = form.mac_address or ""
        b.ip_address = form.ip_address
        b.router_id = form.router_id
        b.package_id = pkg.id if pkg else None
        b.hotspot_profile = form.hotspot_server
        if form.binding_type == "bypassed":
            b.bypass_confirmed_by = user.id
            b.bypass_confirmed_at = ts
        if customer.status == "suspended":
            b.binding_type = "blocked"
            b.is_enabled = True
        elif customer.status == "active":
            b.binding_type = form.binding_type
            b.is_enabled = True
        else:
            b.binding_type = form.binding_type
            b.is_enabled = False
        b.arp_interface = form.arp_interface
        b.dhcp_server = form.dhcp_server
        b.sync_dhcp_lease = form.sync_dhcp_lease
        b.sync_arp_static = form.sync_arp_static
        b.download_kbps = form.download_kbps if form.download_kbps is not None else (pkg.download_kbps if pkg else b.download_kbps)
        b.upload_kbps = form.upload_kbps if form.upload_kbps is not None else (pkg.upload_kbps if pkg else b.upload_kbps)
        b.sync_simple_queue = form.sync_simple_queue
        b.queue_parent = form.queue_parent or (pkg.queue_name if pkg else b.queue_parent)
        b.notes = customer.notes
        synced_binding = b

    changes = diff(before, _snapshot(customer))
    if form.pppoe_password:
        changes["pppoe_password"] = "changed"
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise ServiceError("Data bentrok dengan pelanggan lain.") from exc
    audit(db, "customer.update", f"Ubah pelanggan {customer.customer_code} - {customer.name}",
          user=user, request=request, entity_type="customer", entity_id=customer.id, changes=changes)

    from app.services import router_service

    if customer.service_type == "pppoe" and customer.pppoe and customer.pppoe.router_id:
        router_service.sync_pppoe_customer(db, customer, disconnect_if_suspended=(customer.status == "suspended"))
    elif synced_binding and synced_binding.router_id:
        router_service.sync_binding(db, synced_binding, old_mac=old_mac)

    db.commit()
    return customer


def convert_binding_to_customer(
    db: Session,
    binding: HotspotBinding,
    user: User,
    request: Request | None = None,
    *,
    monthly_fee: Decimal = Decimal(0),
    due_day: int = 10,
) -> Customer:
    """Create a monthly billing Customer linked to an existing HotspotBinding (e.g. pulled from MikroTik)."""
    if binding.customer_id:
        existing = db.get(Customer, binding.customer_id)
        if existing:
            return existing
    pkg = db.get(Package, binding.package_id) if binding.package_id else None
    fee = monthly_fee if monthly_fee > 0 else (pkg.monthly_price if pkg else Decimal(0))
    customer = Customer(
        customer_code=next_customer_code(db),
        service_type="binding",
        name=binding.name,
        installation_date=binding.installation_date or now().date(),
        due_day=due_day,
        monthly_fee=fee,
        status="active" if binding.is_enabled else "suspended",
        notes=binding.notes or f"Dikonversi dari Hotspot Binding {binding.mac_address}",
    )
    db.add(customer)
    db.flush()
    binding.customer_id = customer.id
    audit(
        db,
        "customer.from_binding",
        f"Jadikan binding {binding.mac_address} sebagai pelanggan {customer.customer_code} - {customer.name}",
        user=user,
        request=request,
        entity_type="customer",
        entity_id=customer.id,
    )
    db.commit()
    return customer


def sync_customer_service(db: Session, customer: Customer) -> tuple[bool, str]:
    from app.services import router_service

    if customer.service_type == "binding":
        bindings = list(db.scalars(select(HotspotBinding).where(HotspotBinding.customer_id == customer.id)))
        if not bindings:
            return False, "Pelanggan belum memiliki perangkat Hotspot Binding"
        ok_n = 0
        last_msg = ""
        for b in bindings:
            if customer.status == "suspended":
                b.binding_type = "blocked"
                b.is_enabled = True
            elif customer.status == "active":
                if b.binding_type == "blocked":
                    b.binding_type = "bypassed" if b.bypass_confirmed_at else "regular"
                b.is_enabled = True
            else:
                b.is_enabled = False
            ok, msg = router_service.sync_binding(db, b)
            last_msg = msg
            if ok:
                ok_n += 1
        return ok_n == len(bindings), last_msg
    return router_service.sync_pppoe_customer(db, customer, disconnect_if_suspended=(customer.status == "suspended"))


def suspend_customer(
    db: Session,
    customer: Customer,
    reason: str = "Tunggakan tagihan",
    *,
    user: User | None = None,
    request: Request | None = None,
) -> Customer:
    """Suspend customer: PPPoE disables secret; Hotspot Binding sets type='blocked' (active rule)."""
    customer.status = "suspended"
    customer.suspend_reason = reason[:200]
    customer.suspended_at = now()
    from app.services import router_service

    if customer.service_type == "binding":
        for b in db.scalars(select(HotspotBinding).where(HotspotBinding.customer_id == customer.id)):
            b.binding_type = "blocked"
            b.is_enabled = True
            if b.router_id:
                router_service.sync_binding(db, b)
    elif customer.pppoe and customer.pppoe.router_id:
        router_service.sync_pppoe_customer(db, customer, disconnect_if_suspended=True)

    audit(db, "customer.suspend", f"Suspend pelanggan {customer.customer_code}: {reason}",
          user=user, request=request, entity_type="customer", entity_id=customer.id,
          changes={"status": "suspended", "reason": reason})
    db.commit()
    return customer


def reactivate_customer(
    db: Session,
    customer: Customer,
    reason: str = "Pembayaran diterima",
    *,
    user: User | None = None,
    request: Request | None = None,
) -> Customer:
    """Reactivate suspended customer: PPPoE enables secret; Hotspot Binding restores bypassed/regular."""
    customer.status = "active"
    customer.suspend_reason = None
    customer.suspended_at = None
    from app.services import router_service

    if customer.service_type == "binding":
        for b in db.scalars(select(HotspotBinding).where(HotspotBinding.customer_id == customer.id)):
            if b.binding_type == "blocked":
                b.binding_type = "bypassed" if b.bypass_confirmed_at else "regular"
            b.is_enabled = True
            if b.router_id:
                router_service.sync_binding(db, b)
    elif customer.pppoe and customer.pppoe.router_id:
        router_service.sync_pppoe_customer(db, customer, disconnect_if_suspended=False)

    audit(db, "customer.reactivate", f"Aktifkan kembali pelanggan {customer.customer_code}: {reason}",
          user=user, request=request, entity_type="customer", entity_id=customer.id,
          changes={"status": "active", "reason": reason})
    db.commit()
    return customer


def delete_customer(db: Session, customer: Customer, user: User, request: Request | None = None) -> None:
    has_invoice = db.scalar(select(Invoice.id).where(Invoice.customer_id == customer.id).limit(1))
    if has_invoice:
        raise ServiceError(
            "Pelanggan memiliki histori invoice dan tidak dapat dihapus. Ubah status menjadi 'Berhenti'."
        )
    # Remove linked Hotspot Bindings from MikroTik (IP Binding + DHCP Static + ARP Static) and DB
    from app.integrations.mikrotik import MikroTikError, get_mikrotik_client

    linked_bindings = list(db.scalars(select(HotspotBinding).where(HotspotBinding.customer_id == customer.id)))
    for b in linked_bindings:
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
        db.delete(b)

    code, name, cid = customer.customer_code, customer.name, customer.id
    db.delete(customer)
    audit(db, "customer.delete", f"Hapus pelanggan {code} - {name} (beserta {len(linked_bindings)} binding)",
          user=user, request=request, entity_type="customer", entity_id=cid)
    db.commit()


def reveal_pppoe_password(customer: Customer) -> str | None:
    return decrypt_secret(customer.pppoe.password_encrypted) if customer.pppoe else None
