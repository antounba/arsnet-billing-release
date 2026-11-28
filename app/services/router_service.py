"""MikroTik multi-router management, monitoring, synchronisation and job queue."""
from __future__ import annotations

import json
import logging
from datetime import timedelta
from typing import Any

from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.integrations.mikrotik import MikroTikError, get_mikrotik_client
from app.integrations.mikrotik.client import format_routeros_uptime
from app.models import (
    Customer,
    HotspotBinding,
    HotspotVoucher,
    PPPoECustomer,
    Router,
    RouterJob,
    RouterLog,
    User,
)
from app.schemas.router import RouterForm
from app.security import decrypt_secret, encrypt_secret
from app.services.audit_service import audit, diff
from app.services.customer_service import ServiceError
from app.utils.timeutil import now

log = logging.getLogger(__name__)


def list_routers(db: Session, active_only: bool = False) -> list[Router]:
    stmt = select(Router)
    if active_only:
        stmt = stmt.where(Router.is_active.is_(True))
    return list(db.scalars(stmt.order_by(Router.is_default.desc(), Router.name)))


def get_default_router_id(db: Session) -> int | None:
    r = db.scalar(select(Router).where(Router.is_active.is_(True), Router.is_default.is_(True)).limit(1))
    if r:
        return r.id
    active = list(db.scalars(select(Router).where(Router.is_active.is_(True)).order_by(Router.id).limit(2)))
    return active[0].id if len(active) == 1 else None


def _snapshot(r: Router) -> dict:
    return {
        "name": r.name,
        "host": r.host,
        "api_port": r.api_port,
        "username": r.username,
        "use_ssl": r.use_ssl,
        "location": r.location,
        "is_active": r.is_active,
    }


def log_router(
    db: Session,
    router_id: int | None,
    action: str,
    status: str,
    message: str,
    *,
    job_id: int | None = None,
) -> RouterLog:
    entry = RouterLog(
        router_id=router_id,
        job_id=job_id,
        action=action[:60],
        status=status[:12],
        message=(message or "")[:1000],
        created_at=now(),
    )
    db.add(entry)
    return entry


def create_router(db: Session, form: RouterForm, user: User, request: Request | None = None) -> Router:
    if not form.password:
        raise ServiceError("Password API router wajib diisi", "password")
    if db.scalar(select(Router.id).where(func.lower(Router.name) == form.name.lower())):
        raise ServiceError("Nama router sudah digunakan", "name")
    r = Router(
        name=form.name,
        host=form.host,
        api_port=form.api_port,
        username=form.username,
        password_encrypted=encrypt_secret(form.password),
        use_ssl=form.use_ssl,
        location=form.location,
        is_active=form.is_active,
        is_default=form.is_default,
        status="unknown",
    )
    if form.is_default:
        db.query(Router).update({"is_default": False})
    db.add(r)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise ServiceError("Nama router sudah digunakan", "name") from exc
    audit(db, "router.create", f"Tambah router {r.name} ({r.host})", user=user, request=request,
          entity_type="router", entity_id=r.id, changes=_snapshot(r))
    db.commit()
    return r


def update_router(db: Session, router: Router, form: RouterForm, user: User, request: Request | None = None) -> Router:
    if db.scalar(select(Router.id).where(func.lower(Router.name) == form.name.lower(), Router.id != router.id)):
        raise ServiceError("Nama router sudah digunakan", "name")
    before = _snapshot(router)
    router.name = form.name
    router.host = form.host
    router.api_port = form.api_port
    router.username = form.username
    if form.password:
        router.password_encrypted = encrypt_secret(form.password)
    router.use_ssl = form.use_ssl
    router.location = form.location
    router.is_active = form.is_active
    if form.is_default:
        db.query(Router).filter(Router.id != router.id).update({"is_default": False})
    router.is_default = form.is_default
    changes = diff(before, _snapshot(router))
    if form.password:
        changes["password"] = "changed"
    audit(db, "router.update", f"Ubah router {router.name}", user=user, request=request,
          entity_type="router", entity_id=router.id, changes=changes)
    db.commit()
    return router


def delete_router(db: Session, router: Router, user: User, request: Request | None = None) -> None:
    name, rid = router.name, router.id
    db.delete(router)
    audit(db, "router.delete", f"Hapus router {name}", user=user, request=request,
          entity_type="router", entity_id=rid)
    db.commit()


def test_router_connection(db: Session, router: Router) -> tuple[bool, dict[str, Any]]:
    client = get_mikrotik_client(router)
    ts = now()
    try:
        info = client.test_connection()
        router.status = "online"
        router.routeros_version = info.get("routeros_version")
        router.board_name = info.get("board_name")
        router.uptime = info.get("uptime")
        router.cpu_load = info.get("cpu_load")
        router.memory_free = info.get("memory_free")
        router.memory_total = info.get("memory_total")
        router.last_checked_at = ts
        router.last_error = None
        log_router(db, router.id, "test_connection", "success",
                   f"Online: {router.board_name or ''} RouterOS {router.routeros_version or ''}")
        db.commit()
        return True, info
    except MikroTikError as exc:
        router.status = "offline"
        router.last_checked_at = ts
        router.last_error = str(exc)[:500]
        log_router(db, router.id, "test_connection", "failed", str(exc))
        db.commit()
        return False, {"error": str(exc)}


def monitor_router(db: Session, router: Router) -> dict[str, Any]:
    """Poll router resources, interfaces, PPP active & Hotspot active, and update DB snapshots."""
    ok, info = test_router_connection(db, router)
    if not ok:
        return {"online": False, "error": info.get("error", "Offline"), "interfaces": [], "ppp_active": [], "hotspot_active": []}

    client = get_mikrotik_client(router)
    interfaces = client.get_interfaces()
    ppp_active = client.get_ppp_active()
    hotspot_active = client.get_hotspot_active()
    ts = now()

    # Update PPPoE customer live status for this router
    active_by_user = {row.get("name", "").lower(): row for row in ppp_active if row.get("name")}
    pppoes = list(db.scalars(select(PPPoECustomer).where(PPPoECustomer.router_id == router.id)))
    for p in pppoes:
        row = active_by_user.get(p.username.lower())
        if row:
            p.conn_status = "online"
            p.active_ip = row.get("address") or p.active_ip
            p.uptime = row.get("uptime") or p.uptime
            p.caller_id = row.get("caller_id") or p.caller_id
            p.last_seen_at = ts
        else:
            p.conn_status = "offline"
            p.uptime = None

    # Update Hotspot active vouchers & bindings
    hs_users = {row.get("user", "").lower(): row for row in hotspot_active if row.get("user")}
    hs_macs = {(row.get("mac_address") or "").upper() for row in hotspot_active if row.get("mac_address")}
    if hs_users:
        vouchers = list(
            db.scalars(
                select(HotspotVoucher).where(
                    HotspotVoucher.router_id == router.id,
                    func.lower(HotspotVoucher.username).in_(list(hs_users.keys())),
                )
            )
        )
        for v in vouchers:
            if v.status in ("available", "sold"):
                v.status = "active"
                v.activated_at = v.activated_at or ts

    if hs_macs:
        bindings = list(
            db.scalars(
                select(HotspotBinding).where(
                    HotspotBinding.router_id == router.id,
                    HotspotBinding.mac_address.in_(list(hs_macs)),
                )
            )
        )
        for b in bindings:
            b.last_seen_at = ts

    db.commit()
    return {
        "online": True,
        "simulation": client.is_simulation,
        "resources": info,
        "interfaces": interfaces,
        "ppp_active": ppp_active,
        "hotspot_active": hotspot_active,
    }


def enqueue_router_job(
    db: Session,
    router_id: int,
    action: str,
    entity_type: str,
    entity_id: int,
    payload: dict | None = None,
    idempotency_key: str | None = None,
) -> RouterJob:
    if idempotency_key:
        existing = db.scalar(select(RouterJob).where(RouterJob.idempotency_key == idempotency_key))
        if existing:
            if existing.status in ("failed", "done"):
                existing.status = "pending"
                existing.attempts = 0
                existing.next_run_at = now()
                existing.payload_json = json.dumps(payload or {}, default=str)
            return existing
    job = RouterJob(
        router_id=router_id,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        payload_json=json.dumps(payload or {}, default=str),
        idempotency_key=idempotency_key,
        status="pending",
        next_run_at=now(),
    )
    db.add(job)
    return job


def sync_pppoe_customer(db: Session, customer: Customer, *, disconnect_if_suspended: bool = True) -> tuple[bool, str]:
    """Push PPPoE secret state (create/update/disable/enable) to assigned MikroTik router."""
    p = customer.pppoe
    if not p or not p.router_id:
        return False, "Router belum dipilih"
    router = db.get(Router, p.router_id)
    if not router or not router.is_active:
        return False, "Router tidak aktif"
    password = decrypt_secret(p.password_encrypted) or ""
    profile = p.package.mikrotik_profile if p.package and p.package.mikrotik_profile else "default"
    disabled = customer.status != "active"
    client = get_mikrotik_client(router)
    try:
        rid = client.upsert_ppp_secret(
            username=p.username,
            password=password,
            profile=profile,
            remote_address=p.ip_address,
            caller_id=p.mac_address,
            disabled=disabled,
            comment=f"{customer.customer_code} - {customer.name}",
        )
        if disabled and disconnect_if_suspended:
            client.disconnect_ppp_active(p.username)
        p.remote_id = rid
        p.sync_status = "synced"
        p.last_synced_at = now()
        p.sync_error = None
        router.status = "online"
        log_router(db, router.id, "pppoe.sync", "success", f"PPP secret {p.username} disinkronkan (disabled={disabled})")
        return True, "Sinkronisasi PPPoE berhasil"
    except MikroTikError as exc:
        p.sync_status = "pending"
        p.sync_error = str(exc)[:500]
        router.status = "offline"
        router.last_error = str(exc)[:500]
        enqueue_router_job(
            db,
            router.id,
            "sync_pppoe",
            "customer",
            customer.id,
            {"disconnect_if_suspended": disconnect_if_suspended},
            idempotency_key=f"sync_pppoe:{router.id}:{customer.id}",
        )
        log_router(db, router.id, "pppoe.sync", "queued", f"Router offline, masuk antrean: {exc}")
        return False, f"Masuk antrean (router offline): {exc}"


def sync_voucher(db: Session, voucher: HotspotVoucher) -> tuple[bool, str]:
    """Push Hotspot voucher user to MikroTik router, or queue RouterJob if offline."""
    if not voucher.router_id:
        return False, "Router belum dipilih"
    router = db.get(Router, voucher.router_id)
    if not router or not router.is_active:
        return False, "Router tidak aktif"
    pwd = decrypt_secret(voucher.password_encrypted) or voucher.username
    limit_uptime = format_routeros_uptime(voucher.duration_minutes)
    limit_bytes = int(voucher.quota_mb) * 1024 * 1024 if voucher.quota_mb else None
    disabled = voucher.status in ("disabled", "expired")
    client = get_mikrotik_client(router)
    try:
        rid = client.upsert_hotspot_user(
            username=voucher.username,
            password=pwd,
            profile=voucher.hotspot_profile or "default",
            limit_uptime=limit_uptime,
            limit_bytes_total=limit_bytes,
            rate_limit=voucher.rate_limit,
            disabled=disabled,
            comment=f"batch:{voucher.batch_code}" + (f" {voucher.comment}" if voucher.comment else ""),
        )
        voucher.remote_id = rid
        voucher.sync_status = "synced"
        router.status = "online"
        router.last_error = None
        log_router(db, router.id, "voucher.sync", "success", f"Voucher {voucher.username} disinkronkan")
        return True, "Sinkronisasi voucher berhasil"
    except MikroTikError as exc:
        voucher.sync_status = "pending"
        err_msg = str(exc)
        if "Gagal terhubung" in err_msg or "offline" in err_msg.lower():
            router.status = "offline"
        router.last_error = err_msg[:500]
        enqueue_router_job(
            db,
            router.id,
            "sync_voucher",
            "voucher",
            voucher.id,
            {},
            idempotency_key=f"sync_voucher:{router.id}:{voucher.id}",
        )
        log_router(db, router.id, "voucher.sync", "queued", f"Voucher {voucher.username} masuk antrean: {exc}")
        return False, f"Masuk antrean: {exc}"


def sync_binding(db: Session, binding: HotspotBinding, *, old_mac: str | None = None) -> tuple[bool, str]:
    """Push Hotspot IP Binding + optional Static DHCP Lease, Static ARP & Simple Queue to MikroTik router."""
    if not binding.router_id:
        return False, "Router belum dipilih"
    router = db.get(Router, binding.router_id)
    if not router or not router.is_active:
        return False, "Router tidak aktif"
    client = get_mikrotik_client(router)
    comment = binding.name
    try:
        rid = client.upsert_ip_binding(
            mac_address=binding.mac_address,
            address=binding.ip_address,
            to_address=binding.ip_address,
            server=binding.hotspot_profile or None,
            binding_type=binding.binding_type,
            disabled=not binding.is_enabled,
            comment=comment,
            old_mac=old_mac,
        )
        binding.remote_id = rid
        synced_parts = ["IP Binding"]

        if binding.ip_address:
            if binding.sync_dhcp_lease:
                dhcp_id = client.upsert_dhcp_static_lease(
                    mac_address=binding.mac_address,
                    address=binding.ip_address,
                    server=binding.dhcp_server,
                    disabled=not binding.is_enabled,
                    comment=comment,
                    old_mac=old_mac,
                )
                binding.dhcp_remote_id = dhcp_id
                synced_parts.append("DHCP Static")
            if binding.sync_arp_static:
                arp_id = client.upsert_static_arp(
                    mac_address=binding.mac_address,
                    address=binding.ip_address,
                    interface=binding.arp_interface,
                    disabled=not binding.is_enabled,
                    comment=comment,
                    old_mac=old_mac,
                )
                binding.arp_remote_id = arp_id
                synced_parts.append("ARP Static")
            if binding.sync_simple_queue and binding.rate_limit:
                q_id = client.upsert_simple_queue(
                    name=binding.name,
                    target=f"{binding.ip_address}/32",
                    max_limit=binding.rate_limit,
                    parent=binding.queue_parent,
                    disabled=not binding.is_enabled,
                    comment=comment,
                )
                binding.queue_remote_id = q_id
                synced_parts.append(f"Queue {binding.rate_limit}")

        binding.sync_status = "synced"
        router.status = "online"
        parts_str = " + ".join(synced_parts)
        log_router(
            db,
            router.id,
            "binding.sync",
            "success",
            f"{parts_str} {binding.mac_address} ({binding.ip_address or 'auto'}, {binding.binding_type}, enabled={binding.is_enabled})",
        )
        return True, f"Sinkronisasi berhasil ({parts_str})"
    except MikroTikError as exc:
        binding.sync_status = "pending"
        router.status = "offline"
        router.last_error = str(exc)[:500]
        enqueue_router_job(
            db,
            router.id,
            "sync_binding",
            "binding",
            binding.id,
            {},
            idempotency_key=f"sync_binding:{router.id}:{binding.id}",
        )
        log_router(db, router.id, "binding.sync", "queued", f"Binding {binding.mac_address} masuk antrean: {exc}")
        return False, f"Masuk antrean: {exc}"


def pull_ip_bindings(db: Session, router: Router, user: User | None = None, request: Request | None = None) -> dict[str, int]:
    """Pull /ip/hotspot/ip-binding (enriched with DHCP leases & ARP) from MikroTik into hotspot_bindings."""
    client = get_mikrotik_client(router)
    remote_bindings = client.get_ip_bindings()
    dhcp_by_mac = {r["mac_address"]: r for r in client.get_dhcp_leases() if r.get("mac_address")}
    arp_by_mac = {r["mac_address"]: r for r in client.get_arp_entries() if r.get("mac_address")}

    imported = updated = skipped = 0
    ts = now()
    for row in remote_bindings:
        mac = (row.get("mac_address") or "").upper().strip()
        if not mac:
            skipped += 1
            continue
        dhcp = dhcp_by_mac.get(mac) or {}
        arp = arp_by_mac.get(mac) or {}
        ip_addr = row.get("address") or row.get("to_address") or dhcp.get("address") or arp.get("address") or None
        hs_server = row.get("server") or None
        btype = row.get("type") if row.get("type") in ("regular", "blocked", "bypassed") else "regular"
        is_enabled = not bool(row.get("disabled", False))
        name = (row.get("comment") or dhcp.get("comment") or arp.get("comment") or f"Device {mac[-8:]}")[:120]

        existing = db.scalar(
            select(HotspotBinding).where(HotspotBinding.router_id == router.id, HotspotBinding.mac_address == mac)
        )
        if existing:
            existing.ip_address = ip_addr or existing.ip_address
            existing.hotspot_profile = hs_server or existing.hotspot_profile
            existing.binding_type = btype
            existing.is_enabled = is_enabled
            existing.remote_id = row.get("id") or existing.remote_id
            if dhcp:
                existing.dhcp_server = dhcp.get("server") or existing.dhcp_server
                existing.dhcp_remote_id = dhcp.get("id") or existing.dhcp_remote_id
            if arp:
                existing.arp_interface = arp.get("interface") or existing.arp_interface
                existing.arp_remote_id = arp.get("id") or existing.arp_remote_id
            existing.sync_status = "synced"
            updated += 1
        else:
            b = HotspotBinding(
                name=name,
                mac_address=mac,
                ip_address=ip_addr,
                router_id=router.id,
                hotspot_profile=hs_server,
                installation_date=ts.date(),
                binding_type=btype,
                bypass_confirmed_by=user.id if (btype == "bypassed" and user) else None,
                bypass_confirmed_at=ts if btype == "bypassed" else None,
                arp_interface=arp.get("interface") or None,
                dhcp_server=dhcp.get("server") or None,
                sync_dhcp_lease=True,
                sync_arp_static=True,
                dhcp_remote_id=dhcp.get("id") or None,
                arp_remote_id=arp.get("id") or None,
                is_enabled=is_enabled,
                remote_id=row.get("id") or None,
                sync_status="synced",
                notes="Ditarik dari MikroTik IP Binding",
            )
            db.add(b)
            imported += 1

    router.status = "online"
    router.last_checked_at = ts
    router.last_error = None
    log_router(db, router.id, "binding.pull", "success",
               f"Tarik IP Binding: {imported} baru, {updated} diperbarui, {skipped} dilewati")
    audit(db, "binding.pull", f"Tarik IP Binding dari {router.name}: {imported} baru, {updated} diperbarui",
          user=user, request=request, entity_type="router", entity_id=router.id)
    db.commit()
    return {"total": len(remote_bindings), "imported": imported, "updated": updated, "skipped": skipped}


def process_router_jobs(db: Session, router_id: int | None = None, limit: int = 50) -> dict[str, int]:
    """Execute pending RouterJobs (e.g. when a previously offline router comes back online)."""
    ts = now()
    stmt = select(RouterJob).where(
        RouterJob.status == "pending",
        (RouterJob.next_run_at.is_(None)) | (RouterJob.next_run_at <= ts),
    )
    if router_id:
        stmt = stmt.where(RouterJob.router_id == router_id)
    jobs = list(db.scalars(stmt.order_by(RouterJob.id).limit(limit)))
    done_n = failed_n = 0
    for job in jobs:
        job.attempts += 1
        ok = False
        msg = ""
        if job.action == "sync_pppoe" and job.entity_id:
            cust = db.get(Customer, job.entity_id)
            if cust:
                ok, msg = sync_pppoe_customer(db, cust)
            else:
                ok, msg = True, "Pelanggan sudah dihapus"
        elif job.action == "sync_voucher" and job.entity_id:
            v = db.get(HotspotVoucher, job.entity_id)
            if v:
                ok, msg = sync_voucher(db, v)
            else:
                ok, msg = True, "Voucher sudah dihapus"
        elif job.action == "sync_binding" and job.entity_id:
            b = db.get(HotspotBinding, job.entity_id)
            if b:
                ok, msg = sync_binding(db, b)
            else:
                ok, msg = True, "Binding sudah dihapus"
        else:
            job.status = "cancelled"
            continue

        if ok:
            job.status = "done"
            job.last_error = None
            done_n += 1
        else:
            job.last_error = msg[:500]
            if job.attempts >= job.max_attempts:
                job.status = "failed"
            else:
                job.next_run_at = ts + timedelta(minutes=min(30, 2 ** job.attempts))
            failed_n += 1
    db.commit()
    return {"processed": len(jobs), "done": done_n, "failed": failed_n}


def sync_all_for_router(db: Session, router: Router) -> dict[str, int]:
    """Full sync of PPPoE customers, unsynced vouchers, bindings, and queued jobs for one router."""
    pppoe_ok = voucher_ok = binding_ok = errors = 0
    for p in db.scalars(select(PPPoECustomer).where(PPPoECustomer.router_id == router.id)):
        ok, _ = sync_pppoe_customer(db, p.customer, disconnect_if_suspended=False)
        if ok:
            pppoe_ok += 1
        else:
            errors += 1
    for v in db.scalars(
        select(HotspotVoucher).where(
            HotspotVoucher.router_id == router.id,
            HotspotVoucher.status.in_(("available", "sold", "active")),
            HotspotVoucher.sync_status != "synced",
        )
    ):
        ok, _ = sync_voucher(db, v)
        if ok:
            voucher_ok += 1
        else:
            errors += 1
    for b in db.scalars(select(HotspotBinding).where(HotspotBinding.router_id == router.id)):
        ok, _ = sync_binding(db, b)
        if ok:
            binding_ok += 1
        else:
            errors += 1
    db.commit()
    jobs_res = process_router_jobs(db, router_id=router.id)
    return {
        "pppoe": pppoe_ok,
        "vouchers": voucher_ok,
        "bindings": binding_ok,
        "jobs_done": jobs_res["done"],
        "errors": errors,
    }
