"""Network Topology Map, device ping monitoring, Ruijie-style tree layout & offline alerting."""
from __future__ import annotations

import logging
import socket
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.integrations.fonnte import FonnteClient
from app.integrations.mikrotik import MikroTikError, get_mikrotik_client
from app.models import HotspotBinding, NetworkDevice, NotificationLog, Router, TelegramUser, User
from app.services import settings_service
from app.services.audit_service import audit
from app.templating import get_brand
from app.utils.timeutil import now

log = logging.getLogger(__name__)

DEVICE_TYPES = {
    "router": "Router Core (MikroTik)",
    "radio": "Radio Pemancar (PTP/PTMP)",
    "ap": "Access Point (AP)",
    "switch": "Switch / Hub",
    "olt": "OLT / Fiber",
    "router_rumah": "Router Rumah (Pelanggan)",
    "onu": "ONU / Modem Rumah",
    "server": "Server / Billing",
}

INFRA_TYPES = {"router", "radio", "ap", "switch", "olt", "server"}
CLIENT_TYPES = {"router_rumah", "onu", "cpe"}


def list_devices(
    db: Session,
    *,
    router_id: int | None = None,
    status: str = "",
    category: str = "",
) -> list[NetworkDevice]:
    stmt = select(NetworkDevice)
    if router_id:
        stmt = stmt.where(NetworkDevice.router_id == router_id)
    if status:
        stmt = stmt.where(NetworkDevice.status == status)
    if category == "infra":
        stmt = stmt.where(NetworkDevice.device_type.in_(INFRA_TYPES))
    elif category == "client":
        stmt = stmt.where(NetworkDevice.device_type.in_(CLIENT_TYPES))
    stmt = stmt.order_by(NetworkDevice.parent_id.asc().nullsfirst(), NetworkDevice.id.asc())
    return list(db.scalars(stmt))


def delete_devices_bulk(db: Session, device_ids: list[int], user: User | None = None) -> int:
    if not device_ids:
        return 0
    rows = list(db.scalars(select(NetworkDevice).where(NetworkDevice.id.in_(device_ids))))
    for d in rows:
        db.delete(d)
    audit(db, "topology.bulk_delete", f"Hapus massal {len(rows)} alat dari Topologi Map", user=user)
    db.commit()
    return len(rows)


def clear_devices(db: Session, *, router_id: int | None = None, user: User | None = None) -> int:
    stmt = select(NetworkDevice)
    if router_id:
        stmt = stmt.where(NetworkDevice.router_id == router_id)
    rows = list(db.scalars(stmt))
    for d in rows:
        db.delete(d)
    audit(
        db,
        "topology.clear",
        f"Bersihkan {len(rows)} alat dari Topologi Map" + (f" (router #{router_id})" if router_id else ""),
        user=user,
    )
    db.commit()
    return len(rows)


def get_admin_alert_phone(db: Session) -> str:
    return (
        settings_service.get_setting(db, "admin_alert_phone", "").strip()
        or settings_service.get_setting(db, "fonnte_gateway_phone", "").strip()
        or settings_service.get_setting(db, "company_phone", "").strip()
    )


def _fallback_tcp_probe(ip: str, timeout: float = 1.5) -> dict[str, Any]:
    """Quick fallback TCP probe on common management ports if no MikroTik router is linked."""
    for port in (80, 443, 8291, 8728, 22):
        try:
            with socket.create_connection((ip, port), timeout=timeout):
                return {"online": True, "latency_ms": 1}
        except OSError:
            continue
    return {"online": False, "latency_ms": None}


def probe_device(db: Session, device: NetworkDevice) -> dict[str, Any]:
    """Check whether a NetworkDevice is online via its MikroTik router (ICMP + ARP ping + live tables) or fallback probe."""
    router = db.get(Router, device.router_id) if device.router_id else None
    if router and router.is_active:
        try:
            client = get_mikrotik_client(router)
            # If this node IS the MikroTik Core router itself, test API connection directly
            if device.device_type == "router" and (
                device.parent_id is None or device.ip_address.strip() == (router.host or "").strip()
            ):
                client.test_connection()
                return {"online": True, "latency_ms": 1, "method": "router-api"}
            return client.ping_host(device.ip_address, count=2, mac_address=device.mac_address)
        except MikroTikError as exc:
            log.debug("MikroTik probe failed for %s (%s): %s", device.name, device.ip_address, exc)
            return {"online": False, "latency_ms": None}
    return _fallback_tcp_probe(device.ip_address)


def scan_all_devices(
    db: Session,
    *,
    router_id: int | None = None,
    category: str = "",
    notify_admin: bool = True,
    force_alert: bool = False,
    user: User | None = None,
) -> dict[str, Any]:
    """Ping all monitored devices (optionally filtered by router or category), update status & alert Admin."""
    devices = list_devices(db, router_id=router_id, category=category)
    ts = now()
    online_n = offline_n = 0
    newly_offline: list[NetworkDevice] = []
    all_offline: list[NetworkDevice] = []

    for d in devices:
        prev_status = d.status
        res = probe_device(db, d)
        d.last_checked_at = ts
        if res.get("online"):
            d.status = "online"
            d.latency_ms = res.get("latency_ms")
            d.last_seen_at = ts
            online_n += 1
        else:
            d.status = "offline"
            d.latency_ms = None
            offline_n += 1
            all_offline.append(d)
            if d.alert_enabled:
                cooldown_ok = (d.last_alerted_at is None) or (ts - d.last_alerted_at >= timedelta(minutes=30))
                if force_alert or prev_status != "offline" or cooldown_ok:
                    newly_offline.append(d)

    db.commit()

    alert_sent = False
    alert_detail = ""
    if notify_admin and newly_offline and (force_alert or settings_service.get_bool_setting(db, "topology_alert_enabled", True)):
        ok, detail = send_offline_report(db, newly_offline, user=user)
        alert_sent = ok
        alert_detail = detail

    return {
        "total": len(devices),
        "online": online_n,
        "offline": offline_n,
        "newly_offline": len(newly_offline),
        "alert_sent": alert_sent,
        "alert_detail": alert_detail,
    }


def format_offline_report(db: Session, devices: list[NetworkDevice]) -> str:
    brand = get_brand()["name"]
    routers_map = {r.id: r.name for r in db.scalars(select(Router))}
    if not devices:
        return f"[{brand} TOPOLOGI]\nSemua alat jaringan saat ini ONLINE (0 offline)."
    lines = [f"[PERINGATAN ALAT OFFLINE - {brand}]", f"Total offline: {len(devices)} alat", ""]
    for idx, d in enumerate(devices, 1):
        rname = routers_map.get(d.router_id, "-") if d.router_id else "-"
        loc = f" · {d.location}" if d.location else ""
        seen = d.last_seen_at.strftime("%d/%m %H:%M") if d.last_seen_at else "belum pernah"
        lines.append(f"{idx}. {d.name} ({d.ip_address})\n   Router: {rname}{loc}\n   Terakhir online: {seen}")
    lines.append("\nCek detail di menu Topologi & Map atau ketik /offline di Telegram.")
    return "\n".join(lines)


def send_offline_report(
    db: Session,
    devices: list[NetworkDevice] | None = None,
    *,
    target_phone: str | None = None,
    user: User | None = None,
) -> tuple[bool, str]:
    """Send offline device alert to Admin via WhatsApp Fonnte (and whitelisted Admin Telegrams)."""
    if devices is None:
        devices = list_devices(db, status="offline")
    if not devices:
        return True, "Semua alat sedang ONLINE (tidak ada alat offline untuk dilaporkan)."

    msg = format_offline_report(db, devices)
    ts = now()
    phone = (target_phone or get_admin_alert_phone(db)).strip()
    wa_ok = False
    wa_detail = "Nomor WA Admin belum diatur"

    if phone and len("".join(ch for ch in phone if ch.isdigit())) >= 8:
        res = FonnteClient(db=db).send_message(phone, msg)
        wa_ok, wa_detail = res.ok, res.detail
        db.add(
            NotificationLog(
                job_id=None,
                channel="whatsapp",
                recipient=phone[:60],
                status="sent" if res.ok else "failed",
                response=(res.detail or "")[:500],
                created_at=ts,
            )
        )

    # Also notify whitelisted Telegram admins
    tg_sent = 0
    from app.integrations.telegram.bot import send_telegram_message_sync

    for tg in db.scalars(select(TelegramUser).where(TelegramUser.role == "admin", TelegramUser.is_active.is_(True))):
        ok_tg, _ = send_telegram_message_sync(tg.telegram_user_id, msg)
        if ok_tg:
            tg_sent += 1

    if wa_ok or tg_sent > 0:
        for d in devices:
            d.last_alerted_at = ts

    audit(
        db,
        "topology.alert",
        f"Kirim alert {len(devices)} alat offline ke WA Admin ({phone or '-'}): {'OK' if wa_ok else 'GAGAL'}, Telegram: {tg_sent}",
        user=user,
    )
    db.commit()
    if wa_ok:
        return True, f"Laporan {len(devices)} alat offline terkirim ke WA Admin {phone} ({wa_detail})"
    if tg_sent > 0:
        return True, f"Laporan {len(devices)} alat offline terkirim ke {tg_sent} Telegram Admin (WA: {wa_detail})"
    return False, f"Gagal mengirim alert: {wa_detail}"


def import_from_router(db: Session, router: Router, user: User | None = None) -> dict[str, int]:
    """Import devices into Network Topology from MikroTik Neighbors & existing Hotspot Bindings."""
    existing_ips = {d.ip_address for d in db.scalars(select(NetworkDevice).where(NetworkDevice.router_id == router.id))}
    created = 0

    # Ensure the Router itself exists as a root node in the map
    root = db.scalar(
        select(NetworkDevice).where(
            NetworkDevice.router_id == router.id,
            NetworkDevice.device_type == "router",
            NetworkDevice.parent_id.is_(None),
        )
    )
    if root is None:
        root = NetworkDevice(
            router_id=router.id,
            parent_id=None,
            name=router.name,
            device_type="router",
            ip_address=router.host,
            location=router.location,
            status="online" if getattr(router, "status", "") == "online" else "unknown",
            alert_enabled=True,
        )
        db.add(root)
        db.flush()
        existing_ips.add(router.host)
        created += 1

    # 1. Try pulling MikroTik /ip/neighbor
    try:
        neighbors = get_mikrotik_client(router).get_neighbors()
    except MikroTikError:
        neighbors = []

    for n in neighbors:
        ip = n["address"]
        if not ip or ip in existing_ips:
            continue
        plat = (n.get("platform") or "").lower()
        dtype = "ap" if any(k in plat for k in ("ubnt", "ruijie", "tp-link", "tenda", "totolink")) else "switch"
        db.add(
            NetworkDevice(
                router_id=router.id,
                parent_id=root.id,
                name=n["identity"][:120],
                device_type=dtype,
                ip_address=ip,
                mac_address=n.get("mac_address"),
                location=n.get("interface") or router.location,
                status="online",
                last_seen_at=now(),
                alert_enabled=True,
            )
        )
        existing_ips.add(ip)
        created += 1

    # 2. Also import Hotspot Bindings with IP addresses on this router
    bindings = list(
        db.scalars(
            select(HotspotBinding).where(
                HotspotBinding.router_id == router.id,
                HotspotBinding.ip_address.is_not(None),
            )
        )
    )
    for b in bindings:
        ip = (b.ip_address or "").strip()
        if not ip or ip in existing_ips:
            continue
        db.add(
            NetworkDevice(
                router_id=router.id,
                parent_id=root.id,
                name=b.name[:120],
                device_type="router_rumah",
                ip_address=ip,
                mac_address=b.mac_address,
                location=router.location,
                status="unknown",
                alert_enabled=True,
            )
        )
        existing_ips.add(ip)
        created += 1

    audit(db, "topology.import", f"Import {created} alat ke Topologi dari router {router.name}", user=user)
    db.commit()
    return {"created": created}


def add_from_binding(db: Session, binding: HotspotBinding, user: User | None = None) -> tuple[NetworkDevice, bool]:
    """Send a single HotspotBinding directly into the Topology Map, auto-linking under its Router root."""
    from app.services.customer_service import ServiceError

    ip = (binding.ip_address or "").strip()
    if not ip:
        raise ServiceError("Perangkat binding ini belum memiliki IP Address untuk dipantau di Map")

    router = db.get(Router, binding.router_id) if binding.router_id else None
    parent_id: int | None = None
    if router:
        root = db.scalar(
            select(NetworkDevice).where(
                NetworkDevice.router_id == router.id,
                NetworkDevice.device_type == "router",
                NetworkDevice.parent_id.is_(None),
            )
        )
        if root is None:
            root = NetworkDevice(
                router_id=router.id,
                parent_id=None,
                name=router.name,
                device_type="router",
                ip_address=router.host,
                location=router.location,
                status="online" if getattr(router, "status", "") == "online" else "unknown",
                alert_enabled=True,
            )
            db.add(root)
            db.flush()
        parent_id = root.id

    existing = db.scalar(
        select(NetworkDevice).where(
            NetworkDevice.ip_address == ip,
            NetworkDevice.router_id == binding.router_id,
        )
    )
    created = existing is None
    if existing is not None:
        dev = existing
        dev.name = binding.name[:120]
        dev.mac_address = binding.mac_address
        if dev.parent_id is None and parent_id is not None:
            dev.parent_id = parent_id
    else:
        dev = NetworkDevice(
            router_id=binding.router_id,
            parent_id=parent_id,
            name=binding.name[:120],
            device_type="router_rumah",
            ip_address=ip,
            mac_address=binding.mac_address,
            location=router.location if router else None,
            status="unknown",
            alert_enabled=True,
        )
        db.add(dev)
        db.flush()

    # Probe immediately so the node shows live Online/Offline status on the map
    ts = now()
    res = probe_device(db, dev)
    dev.last_checked_at = ts
    if res.get("online"):
        dev.status = "online"
        dev.latency_ms = res.get("latency_ms")
        dev.last_seen_at = ts
    else:
        dev.status = "offline"
        dev.latency_ms = None

    audit(
        db,
        "topology.from_binding",
        f"Kirim binding {dev.name} ({dev.ip_address}) ke Topologi Map (status: {dev.status})",
        user=user,
        entity_type="network_device",
        entity_id=dev.id,
    )
    db.commit()
    return dev, created


def build_topology_layout(devices: list[NetworkDevice], routers_map: dict[int, Router]) -> dict[str, Any]:
    """Compute clean hierarchical Ruijie-style SVG node coordinates & edges (solid green online, dashed red offline)."""
    if not devices:
        return {"width": 720, "height": 260, "nodes": [], "edges": []}

    by_id = {d.id: d for d in devices}
    children: dict[int | None, list[NetworkDevice]] = {}
    for d in devices:
        pid = d.parent_id if (d.parent_id in by_id and d.parent_id != d.id) else None
        children.setdefault(pid, []).append(d)

    # Calculate subtree leaf widths for balanced tree layout
    node_w, node_h = 188, 76
    gap_x, gap_y = 26, 68
    subtree_units: dict[int, int] = {}

    def _measure(did: int, seen: set[int]) -> int:
        if did in seen:
            return 1
        seen.add(did)
        kids = children.get(did, [])
        if not kids:
            subtree_units[did] = 1
            return 1
        total = sum(_measure(k.id, seen) for k in kids)
        subtree_units[did] = max(1, total)
        return subtree_units[did]

    roots = children.get(None, [])
    if not roots:
        roots = devices[:1]
    seen_all: set[int] = set()
    for r in roots:
        _measure(r.id, seen_all)

    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    pos_map: dict[int, tuple[int, int]] = {}
    max_x = 0
    max_y = 0

    def _place(dev: NetworkDevice, depth: int, x_start_unit: float, placed: set[int]) -> None:
        nonlocal max_x, max_y
        if dev.id in placed:
            return
        placed.add(dev.id)
        units = subtree_units.get(dev.id, 1)
        center_unit = x_start_unit + units / 2.0
        x = int(center_unit * (node_w + gap_x) - node_w / 2.0) + 24
        y = depth * (node_h + gap_y) + 24
        pos_map[dev.id] = (x, y)
        max_x = max(max_x, x + node_w + 24)
        max_y = max(max_y, y + node_h + 24)

        r_obj = routers_map.get(dev.router_id) if dev.router_id else None
        nodes.append(
            {
                "id": dev.id,
                "name": dev.name,
                "device_type": dev.device_type,
                "type_label": DEVICE_TYPES.get(dev.device_type, dev.device_type.upper()),
                "ip_address": dev.ip_address,
                "mac_address": dev.mac_address or "",
                "location": dev.location or (r_obj.location if r_obj and r_obj.location else ""),
                "router_name": r_obj.name if r_obj else "-",
                "status": dev.status,
                "latency_ms": dev.latency_ms,
                "x": x,
                "y": y,
                "w": node_w,
                "h": node_h,
            }
        )

        cursor = x_start_unit
        for kid in children.get(dev.id, []):
            _place(kid, depth + 1, cursor, placed)
            cursor += subtree_units.get(kid.id, 1)

    placed_set: set[int] = set()
    root_cursor = 0.0
    for r in roots:
        _place(r, 0, root_cursor, placed_set)
        root_cursor += subtree_units.get(r.id, 1)

    # Build smooth cubic bezier edges from parent bottom-center to child top-center
    for d in devices:
        if d.parent_id and d.parent_id in pos_map and d.id in pos_map:
            px, py = pos_map[d.parent_id]
            cx, cy = pos_map[d.id]
            x1, y1 = px + node_w // 2, py + node_h
            x2, y2 = cx + node_w // 2, cy
            mid_y = (y1 + y2) // 2
            path_d = f"M {x1} {y1} C {x1} {mid_y}, {x2} {mid_y}, {x2} {y2}"
            # Online = solid green, Offline = red dashed, Unknown = gray
            parent_dev = by_id[d.parent_id]
            if d.status == "offline" or parent_dev.status == "offline":
                edge_status = "offline"
            elif d.status == "online" and parent_dev.status == "online":
                edge_status = "online"
            else:
                edge_status = "unknown"
            edges.append({"path": path_d, "status": edge_status})

    return {
        "width": max(720, max_x),
        "height": max(260, max_y),
        "nodes": nodes,
        "edges": edges,
    }


def build_topology_zones(devices: list[NetworkDevice], routers_map: dict[int, Router]) -> list[dict[str, Any]]:
    """Group devices into clean per-petak (per-parent/router) responsive zones so diagrams never get crowded."""
    if not devices:
        return []
    by_id = {d.id: d for d in devices}
    children_map: dict[int, list[NetworkDevice]] = {}
    orphans: list[NetworkDevice] = []

    for d in devices:
        if d.parent_id and d.parent_id in by_id and d.parent_id != d.id:
            children_map.setdefault(d.parent_id, []).append(d)
        elif d.device_type in ("router", "radio", "olt", "switch", "ap"):
            children_map.setdefault(d.id, [])
        else:
            orphans.append(d)

    zones: list[dict[str, Any]] = []
    # Every device that has children OR is a root infrastructure node becomes a Petak (Zone)
    for d in devices:
        kids = children_map.get(d.id)
        is_root_infra = (d.parent_id is None or d.parent_id not in by_id) and d.device_type in INFRA_TYPES
        if kids is not None and (len(kids) > 0 or is_root_infra):
            r_obj = routers_map.get(d.router_id) if d.router_id else None
            zones.append(
                {
                    "parent": d,
                    "parent_type_label": DEVICE_TYPES.get(d.device_type, d.device_type.upper()),
                    "router_name": r_obj.name if r_obj else "-",
                    "children": kids,
                    "online_count": sum(1 for c in kids if c.status == "online"),
                    "offline_count": sum(1 for c in kids if c.status == "offline"),
                }
            )

    if orphans:
        zones.append(
            {
                "parent": None,
                "parent_type_label": "Tanpa Uplink / Mandiri",
                "router_name": "-",
                "children": orphans,
                "online_count": sum(1 for c in orphans if c.status == "online"),
                "offline_count": sum(1 for c in orphans if c.status == "offline"),
            }
        )
    return zones
