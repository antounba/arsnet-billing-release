"""Network Topology Map & Device Monitoring routes (Ruijie-style SVG diagram + offline alerts)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import csrf_protect, require_permission
from app.models import NetworkDevice, Router, User
from app.services import router_service, settings_service, topology_service
from app.services.audit_service import audit
from app.templating import is_htmx, render
from app.utils.forms import normalize_mac
from app.utils.htmx import int_or_none, toast_response
from app.utils.timeutil import now

router = APIRouter(prefix="/topology", dependencies=[Depends(csrf_protect)])


def _get(db: Session, device_id: int) -> NetworkDevice:
    d = db.get(NetworkDevice, device_id)
    if d is None:
        raise HTTPException(404, "Perangkat tidak ditemukan")
    return d


def _ctx(db: Session, router_id: str = "", status: str = "", category: str = "") -> dict:
    rid = int_or_none(router_id)
    routers = list(db.scalars(select(Router).order_by(Router.name)))
    routers_map = {r.id: r for r in routers}
    all_devs = topology_service.list_devices(db, router_id=rid, category=category)
    shown_devs = [d for d in all_devs if (not status or d.status == status)]
    stats = {
        "total": len(all_devs),
        "online": sum(1 for d in all_devs if d.status == "online"),
        "offline": sum(1 for d in all_devs if d.status == "offline"),
        "unknown": sum(1 for d in all_devs if d.status not in ("online", "offline")),
    }
    return {
        "active_menu": "topology",
        "devices": shown_devs,
        "all_devices_map": {d.id: d for d in all_devs},
        "zones": topology_service.build_topology_zones(shown_devs, routers_map),
        "layout": topology_service.build_topology_layout(shown_devs, routers_map),
        "routers": routers,
        "routers_map": routers_map,
        "stats": stats,
        "device_types": topology_service.DEVICE_TYPES,
        "infra_types": topology_service.INFRA_TYPES,
        "filters": {"router_id": router_id, "status": status, "category": category},
        "admin_alert_phone": topology_service.get_admin_alert_phone(db),
        "topology_alert_enabled": settings_service.get_bool_setting(db, "topology_alert_enabled", True),
    }


@router.get("")
def index(
    request: Request,
    router_id: str = "",
    status: str = "",
    category: str = "",
    user: User = Depends(require_permission("routers.view")),
    db: Session = Depends(get_db),
):
    ctx = _ctx(db, router_id=router_id, status=status, category=category)
    if is_htmx(request) and request.headers.get("HX-Target") == "topology-board":
        return render(request, "topology/_map.html", ctx)
    return render(request, "topology/index.html", ctx)


@router.get("/new")
def new_form(request: Request, user: User = Depends(require_permission("routers.manage")), db: Session = Depends(get_db)):
    routers = list(db.scalars(select(Router).order_by(Router.name)))
    parents = topology_service.list_devices(db)
    return render(
        request,
        "topology/_form.html",
        {
            "device": None,
            "routers": routers,
            "parents": parents,
            "device_types": topology_service.DEVICE_TYPES,
            "default_router_id": router_service.get_default_router_id(db) or "",
        },
    )


@router.post("")
async def create_device(request: Request, user: User = Depends(require_permission("routers.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    name = str(form.get("name") or "").strip()[:120]
    ip = str(form.get("ip_address") or "").strip()[:64]
    if len(name) < 2 or len(ip) < 3:
        return toast_response("Nama alat dan IP Address wajib diisi", "error", close_modal=False)

    dtype = str(form.get("device_type") or "ap").strip()
    if dtype not in topology_service.DEVICE_TYPES:
        dtype = "ap"

    d = NetworkDevice(
        router_id=int_or_none(str(form.get("router_id") or "")),
        parent_id=int_or_none(str(form.get("parent_id") or "")),
        name=name,
        device_type=dtype,
        ip_address=ip,
        mac_address=normalize_mac(str(form.get("mac_address") or "")) or None,
        location=str(form.get("location") or "").strip()[:150] or None,
        alert_enabled=str(form.get("alert_enabled") or "").lower() in ("true", "1", "on", "yes"),
        notes=str(form.get("notes") or "").strip()[:500] or None,
        status="unknown",
    )
    db.add(d)
    db.flush()
    audit(db, "topology.create", f"Tambah alat {d.name} ({d.ip_address}) ke Topologi", user=user, request=request, entity_type="network_device", entity_id=d.id)
    db.commit()
    return toast_response(f"Alat {d.name} ditambahkan ke Topologi", events=["topologyChanged"])


@router.get("/{device_id}/edit")
def edit_form(request: Request, device_id: int, user: User = Depends(require_permission("routers.manage")), db: Session = Depends(get_db)):
    d = _get(db, device_id)
    routers = list(db.scalars(select(Router).order_by(Router.name)))
    parents = [p for p in topology_service.list_devices(db) if p.id != d.id]
    return render(
        request,
        "topology/_form.html",
        {
            "device": d,
            "routers": routers,
            "parents": parents,
            "device_types": topology_service.DEVICE_TYPES,
            "default_router_id": d.router_id or "",
        },
    )


@router.post("/{device_id}/edit")
async def update_device(request: Request, device_id: int, user: User = Depends(require_permission("routers.manage")), db: Session = Depends(get_db)):
    d = _get(db, device_id)
    form = await request.form()
    name = str(form.get("name") or "").strip()[:120]
    ip = str(form.get("ip_address") or "").strip()[:64]
    if len(name) < 2 or len(ip) < 3:
        return toast_response("Nama alat dan IP Address wajib diisi", "error", close_modal=False)

    pid = int_or_none(str(form.get("parent_id") or ""))
    if pid == d.id:
        pid = None
    dtype = str(form.get("device_type") or d.device_type).strip()
    d.router_id = int_or_none(str(form.get("router_id") or ""))
    d.parent_id = pid
    d.name = name
    d.device_type = dtype if dtype in topology_service.DEVICE_TYPES else d.device_type
    d.ip_address = ip
    d.mac_address = normalize_mac(str(form.get("mac_address") or "")) or None
    d.location = str(form.get("location") or "").strip()[:150] or None
    d.alert_enabled = str(form.get("alert_enabled") or "").lower() in ("true", "1", "on", "yes")
    d.notes = str(form.get("notes") or "").strip()[:500] or None

    audit(db, "topology.update", f"Update alat {d.name} ({d.ip_address})", user=user, request=request, entity_type="network_device", entity_id=d.id)
    db.commit()
    return toast_response(f"Alat {d.name} berhasil diperbarui", events=["topologyChanged"])


@router.post("/{device_id}/ping")
def ping_single(request: Request, device_id: int, user: User = Depends(require_permission("routers.view")), db: Session = Depends(get_db)):
    d = _get(db, device_id)
    ts = now()
    res = topology_service.probe_device(db, d)
    d.last_checked_at = ts
    if res.get("online"):
        d.status = "online"
        d.latency_ms = res.get("latency_ms")
        d.last_seen_at = ts
        msg = f"{d.name} ({d.ip_address}) ONLINE ({d.latency_ms or 1} ms)"
        level = "success"
    else:
        d.status = "offline"
        d.latency_ms = None
        msg = f"{d.name} ({d.ip_address}) OFFLINE!"
        level = "error"
    db.commit()
    return toast_response(msg, level, events=["topologyChanged"], close_modal=False)


@router.post("/{device_id}/delete")
def delete_device(request: Request, device_id: int, user: User = Depends(require_permission("routers.manage")), db: Session = Depends(get_db)):
    d = _get(db, device_id)
    name = d.name
    db.delete(d)
    audit(db, "topology.delete", f"Hapus alat {name} dari Topologi", user=user, request=request, entity_type="network_device", entity_id=device_id)
    db.commit()
    return toast_response(f"Alat {name} dihapus dari Topologi", events=["topologyChanged"], close_modal=False)


@router.post("/bulk-delete")
async def bulk_delete(request: Request, user: User = Depends(require_permission("routers.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    ids = [int(x) for x in form.getlist("device_ids") if str(x).isdigit()]
    if not ids:
        return toast_response("Pilih minimal satu alat terlebih dahulu", "warning", close_modal=False)
    n = topology_service.delete_devices_bulk(db, ids, user=user)
    return toast_response(f"{n} alat dihapus dari Topologi Map", events=["topologyChanged"], close_modal=False)


@router.post("/clear")
async def clear_all(request: Request, user: User = Depends(require_permission("routers.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    rid = int_or_none(str(form.get("router_id") or ""))
    n = topology_service.clear_devices(db, router_id=rid, user=user)
    return toast_response(f"{n} alat dibersihkan dari Topologi Map", events=["topologyChanged"], close_modal=False)


@router.post("/scan")
async def scan_devices(request: Request, user: User = Depends(require_permission("routers.view")), db: Session = Depends(get_db)):
    form = await request.form()
    rid = int_or_none(str(form.get("router_id") or ""))
    category = str(form.get("category") or "").strip()
    res = topology_service.scan_all_devices(db, router_id=rid, category=category, notify_admin=True, user=user)
    msg = f"Scan selesai: {res['online']} Online, {res['offline']} Offline"
    if res["alert_sent"]:
        msg += " · Alert WA/Telegram terkirim ke Admin"
    return toast_response(msg, "warning" if res["offline"] else "success", events=["topologyChanged"], close_modal=False)


@router.post("/import")
async def import_devices(request: Request, user: User = Depends(require_permission("routers.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    rid = int_or_none(str(form.get("router_id") or ""))
    r = db.get(Router, rid) if rid else None
    if r is None:
        return toast_response("Pilih router MikroTik terlebih dahulu", "warning", close_modal=False)
    res = topology_service.import_from_router(db, r, user=user)
    return toast_response(f"Berhasil menarik {res['created']} alat baru dari {r.name}", events=["topologyChanged"], close_modal=False)


@router.post("/alert-offline")
def alert_offline_now(request: Request, user: User = Depends(require_permission("routers.view")), db: Session = Depends(get_db)):
    ok, msg = topology_service.send_offline_report(db, user=user)
    return toast_response(msg, "success" if ok else "error", close_modal=False)


@router.post("/alert-settings")
async def save_alert_settings(request: Request, user: User = Depends(require_permission("routers.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    phone = "".join(ch for ch in str(form.get("admin_alert_phone") or "") if ch.isdigit() or ch == "+")[:20]
    enabled = "true" if str(form.get("topology_alert_enabled") or "").lower() in ("true", "1", "on", "yes") else "false"
    settings_service.set_setting(db, "admin_alert_phone", phone)
    settings_service.set_setting(db, "topology_alert_enabled", enabled)
    audit(db, "topology.settings", f"Simpan pengaturan alert topologi (WA Admin: {phone or '-'}, auto: {enabled})", user=user, request=request)
    db.commit()
    return toast_response("Pengaturan notifikasi alat offline disimpan", close_modal=False)
