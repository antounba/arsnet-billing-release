"""Multi-router MikroTik management & monitoring routes."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import csrf_protect, require_permission
from app.models import Router, RouterJob, RouterLog, User
from app.schemas.router import RouterForm
from app.services import router_service
from app.services.customer_service import ServiceError
from app.templating import is_htmx, render
from app.utils.forms import parse_form
from app.utils.htmx import toast_response

router = APIRouter(prefix="/routers", dependencies=[Depends(csrf_protect)])


def _get(db: Session, router_id: int) -> Router:
    r = db.get(Router, router_id)
    if r is None:
        raise HTTPException(404, "Router tidak ditemukan")
    return r


def _values(r: Router) -> dict:
    return {
        "name": r.name,
        "host": r.host,
        "api_port": r.api_port,
        "username": r.username,
        "password": "",
        "use_ssl": r.use_ssl,
        "location": r.location or "",
        "is_active": r.is_active,
        "is_default": r.is_default,
    }


@router.get("")
def list_page(request: Request, user: User = Depends(require_permission("routers.view")), db: Session = Depends(get_db)):
    routers = router_service.list_routers(db)
    pending_jobs = list(db.scalars(select(RouterJob).where(RouterJob.status == "pending").order_by(RouterJob.id.desc()).limit(20)))
    ctx = {"active_menu": "routers", "routers": routers, "pending_jobs": pending_jobs}
    if is_htmx(request) and request.headers.get("HX-Target") == "router-list":
        return render(request, "routers/_list.html", ctx)
    return render(request, "routers/index.html", ctx)


@router.get("/new")
def new_form(request: Request, user: User = Depends(require_permission("routers.manage"))):
    return render(
        request,
        "routers/_form.html",
        {"router_obj": None, "values": {"api_port": 8728, "is_active": True, "use_ssl": False}, "errors": {}},
    )


@router.post("")
async def create(request: Request, user: User = Depends(require_permission("routers.manage")), db: Session = Depends(get_db)):
    data = dict(await request.form())
    data.pop("csrf_token", None)
    data.setdefault("use_ssl", "false")
    data.setdefault("is_active", "false")
    data.setdefault("is_default", "false")
    form, errors = parse_form(RouterForm, data)
    if form:
        try:
            r = router_service.create_router(db, form, user, request)
            return toast_response(f"Router {r.name} berhasil ditambahkan", events=["routersChanged"])
        except ServiceError as e:
            errors = {e.field: e.message}
    return render(request, "routers/_form.html", {"router_obj": None, "values": data, "errors": errors})


@router.get("/{router_id}")
def detail(request: Request, router_id: int, user: User = Depends(require_permission("routers.view")), db: Session = Depends(get_db)):
    r = _get(db, router_id)
    mon = router_service.monitor_router(db, r)
    logs = list(db.scalars(select(RouterLog).where(RouterLog.router_id == r.id).order_by(RouterLog.id.desc()).limit(30)))
    jobs = list(db.scalars(select(RouterJob).where(RouterJob.router_id == r.id).order_by(RouterJob.id.desc()).limit(20)))
    return render(
        request,
        "routers/detail.html",
        {"active_menu": "routers", "r": r, "mon": mon, "logs": logs, "jobs": jobs},
    )


@router.get("/{router_id}/edit")
def edit_form(request: Request, router_id: int, user: User = Depends(require_permission("routers.manage")), db: Session = Depends(get_db)):
    r = _get(db, router_id)
    return render(request, "routers/_form.html", {"router_obj": r, "values": _values(r), "errors": {}})


@router.post("/{router_id}/edit")
async def update(request: Request, router_id: int, user: User = Depends(require_permission("routers.manage")), db: Session = Depends(get_db)):
    r = _get(db, router_id)
    data = dict(await request.form())
    data.pop("csrf_token", None)
    data.setdefault("use_ssl", "false")
    data.setdefault("is_active", "false")
    data.setdefault("is_default", "false")
    form, errors = parse_form(RouterForm, data)
    if form:
        try:
            router_service.update_router(db, r, form, user, request)
            return toast_response(f"Router {r.name} berhasil diperbarui", events=["routersChanged"])
        except ServiceError as e:
            errors = {e.field: e.message}
    return render(request, "routers/_form.html", {"router_obj": r, "values": data, "errors": errors})


@router.post("/{router_id}/test")
def test_conn(request: Request, router_id: int, user: User = Depends(require_permission("routers.view")), db: Session = Depends(get_db)):
    r = _get(db, router_id)
    ok, info = router_service.test_router_connection(db, r)
    if ok:
        sim = " [SIMULASI]" if info.get("simulation") else ""
        return toast_response(
            f"{r.name} ONLINE{sim} (RouterOS {info.get('routeros_version') or '-'}, CPU {info.get('cpu_load') or 0}%)",
            "success",
            close_modal=False,
            events=["routersChanged"],
        )
    return toast_response(f"{r.name} OFFLINE: {info.get('error', 'Tidak dapat terhubung')}", "error",
                          close_modal=False, events=["routersChanged"])


@router.post("/{router_id}/sync")
def sync_now(request: Request, router_id: int, user: User = Depends(require_permission("routers.manage")), db: Session = Depends(get_db)):
    r = _get(db, router_id)
    res = router_service.sync_all_for_router(db, r)
    lvl = "warning" if res["errors"] else "success"
    return toast_response(
        f"Sinkronisasi {r.name}: {res['pppoe']} PPPoE, {res['vouchers']} voucher, {res['bindings']} binding, {res['jobs_done']} job antrean",
        lvl,
        close_modal=False,
        events=["routersChanged"],
    )


@router.post("/{router_id}/delete")
def delete(request: Request, router_id: int, user: User = Depends(require_permission("routers.manage")), db: Session = Depends(get_db)):
    r = _get(db, router_id)
    name = r.name
    router_service.delete_router(db, r, user, request)
    return toast_response(f"Router {name} dihapus", events=["routersChanged"], close_modal=False)
