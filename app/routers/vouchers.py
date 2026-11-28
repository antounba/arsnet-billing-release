"""Hotspot Voucher management routes (batch generation, sync, CSV export, print)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import csrf_protect, require_permission
from app.integrations.mikrotik import MikroTikError, get_mikrotik_client
from app.models import HotspotVoucher, Package, Router, User
from app.schemas.hotspot import VoucherBatchForm
from app.services import notification_service, package_service, router_service, voucher_service
from app.services.customer_service import ServiceError
from app.templating import is_htmx, render
from app.utils.forms import parse_form
from app.utils.htmx import int_or_none, toast_response

router = APIRouter(prefix="/vouchers", dependencies=[Depends(csrf_protect)])


def _get(db: Session, voucher_id: int) -> HotspotVoucher:
    v = db.get(HotspotVoucher, voucher_id)
    if v is None:
        raise HTTPException(404, "Voucher tidak ditemukan")
    return v


@router.get("")
def list_page(
    request: Request,
    q: str = "",
    status: str = "",
    batch_code: str = "",
    router_id: str = "",
    package_id: str = "",
    page: int = 1,
    user: User = Depends(require_permission("vouchers.view")),
    db: Session = Depends(get_db),
):
    result = voucher_service.list_vouchers(
        db,
        q=q.strip()[:60],
        status=status,
        batch_code=batch_code,
        router_id=int_or_none(router_id),
        package_id=int_or_none(package_id),
        page=page,
    )
    routers_map = {r.id: r for r in db.scalars(select(Router))}
    packages_map = {p.id: p for p in db.scalars(select(Package))}
    ctx = {
        "active_menu": "vouchers",
        "page": result,
        "filters": {"q": q, "status": status, "batch_code": batch_code, "router_id": router_id, "package_id": package_id},
        "batches": voucher_service.distinct_batches(db),
        "routers": list(routers_map.values()),
        "packages": package_service.active_packages(db, "hotspot"),
        "routers_map": routers_map,
        "packages_map": packages_map,
        "reveal_password": voucher_service.reveal_password,
    }
    if is_htmx(request) and request.headers.get("HX-Target") == "voucher-table":
        return render(request, "vouchers/_table.html", ctx)
    return render(request, "vouchers/index.html", ctx)


@router.get("/router-profiles")
def router_profiles(
    router_id: str = "",
    user: User = Depends(require_permission("vouchers.manage")),
    db: Session = Depends(get_db),
):
    rid = int_or_none(router_id)
    profiles: list[str] = []
    if rid:
        r = db.get(Router, rid)
        if r and r.is_active:
            try:
                profiles = get_mikrotik_client(r).get_hotspot_profiles()
            except MikroTikError:
                profiles = []
    opts = "".join(f'<option value="{p}">' for p in profiles)
    return Response(content=opts, media_type="text/html")


@router.post("/sync-pending")
def sync_pending(request: Request, user: User = Depends(require_permission("vouchers.manage")), db: Session = Depends(get_db)):
    pending = list(
        db.scalars(
            select(HotspotVoucher).where(
                HotspotVoucher.router_id.is_not(None),
                HotspotVoucher.sync_status != "synced",
            ).limit(200)
        )
    )
    ok_n = err_n = 0
    last_err = ""
    for v in pending:
        ok, msg = router_service.sync_voucher(db, v)
        if ok:
            ok_n += 1
        else:
            err_n += 1
            last_err = msg
    db.commit()
    if err_n:
        return toast_response(
            f"Sync voucher: {ok_n} berhasil, {err_n} gagal ({last_err})",
            "warning",
            events=["vouchersChanged"],
            close_modal=False,
        )
    return toast_response(f"{ok_n} voucher berhasil disinkronkan ke MikroTik", events=["vouchersChanged"], close_modal=False)


@router.get("/generate")
def generate_form(request: Request, user: User = Depends(require_permission("vouchers.manage")), db: Session = Depends(get_db)):
    return render(
        request,
        "vouchers/_generate_form.html",
        {
            "values": {
                "router_id": router_service.get_default_router_id(db) or "",
                "qty": 10,
                "prefix": "ARS",
                "code_length": 6,
                "valid_days": 30,
            },
            "errors": {},
            "packages": package_service.active_packages(db, "hotspot"),
            "routers": router_service.list_routers(db, active_only=True),
        },
    )


@router.post("/generate")
async def generate_submit(request: Request, user: User = Depends(require_permission("vouchers.manage")), db: Session = Depends(get_db)):
    data = dict(await request.form())
    data.pop("csrf_token", None)
    data.setdefault("same_user_pass", "false")
    form, errors = parse_form(VoucherBatchForm, data)
    if form:
        try:
            batch_code, created, synced = voucher_service.generate_batch(db, form, user, request)
            return toast_response(
                f"Batch {batch_code}: {len(created)} voucher dibuat ({synced} tersinkron ke router)",
                events=["vouchersChanged"],
            )
        except ServiceError as e:
            errors = {e.field: e.message}
    return render(
        request,
        "vouchers/_generate_form.html",
        {
            "values": data,
            "errors": errors,
            "packages": package_service.active_packages(db, "hotspot"),
            "routers": list(db.scalars(select(Router).where(Router.is_active.is_(True)).order_by(Router.name))),
        },
    )


@router.get("/export.csv")
def export_csv(
    batch_code: str = "",
    status: str = "",
    user: User = Depends(require_permission("vouchers.view")),
    db: Session = Depends(get_db),
):
    stmt = select(HotspotVoucher)
    if batch_code:
        stmt = stmt.where(HotspotVoucher.batch_code == batch_code)
    if status:
        stmt = stmt.where(HotspotVoucher.status == status)
    vouchers = list(db.scalars(stmt.order_by(HotspotVoucher.id.desc()).limit(2000)))
    csv_text = voucher_service.export_csv(vouchers)
    fname = f"vouchers_{batch_code or 'all'}.csv"
    return Response(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.post("/{voucher_id}/sold")
async def mark_sold(request: Request, voucher_id: int, user: User = Depends(require_permission("vouchers.manage")), db: Session = Depends(get_db)):
    v = _get(db, voucher_id)
    form = await request.form()
    buyer = str(form.get("sold_to", "Loket"))
    voucher_service.mark_sold(db, v, buyer, user, request)
    return toast_response(f"Voucher {v.username} ditandai terjual", events=["vouchersChanged"], close_modal=False)


@router.post("/{voucher_id}/cancel-sold")
def cancel_sold(request: Request, voucher_id: int, user: User = Depends(require_permission("vouchers.manage")), db: Session = Depends(get_db)):
    if not (user.role and user.role.name in ("superadmin", "admin")):
        raise HTTPException(403, "Hanya Admin / Super Admin yang dapat membatalkan status SOLD")
    v = _get(db, voucher_id)
    try:
        voucher_service.cancel_sold(db, v, user, request)
    except ServiceError as exc:
        return toast_response(exc.message, "warning", close_modal=False)
    return toast_response(f"Status SOLD voucher {v.username} dibatalkan (kembali AVAILABLE)", events=["vouchersChanged"], close_modal=False)


@router.get("/{voucher_id}/send-wa")
def send_wa_form(request: Request, voucher_id: int, user: User = Depends(require_permission("vouchers.manage")), db: Session = Depends(get_db)):
    v = _get(db, voucher_id)
    return render(
        request,
        "vouchers/_send_wa_form.html",
        {
            "v": v,
            "password": voucher_service.reveal_password(v),
            "phone": "",
            "buyer_name": "",
            "mark_sold": v.status == "available",
            "error": "",
        },
    )


@router.post("/{voucher_id}/send-wa")
async def send_wa_submit(request: Request, voucher_id: int, user: User = Depends(require_permission("vouchers.manage")), db: Session = Depends(get_db)):
    v = _get(db, voucher_id)
    form = await request.form()
    phone = str(form.get("phone") or "").strip()
    buyer_name = str(form.get("buyer_name") or "").strip()
    should_mark_sold = str(form.get("mark_sold") or "").lower() in ("true", "1", "on", "yes")

    ok, msg = notification_service.send_voucher_whatsapp(db, v, phone, user=user)
    if not ok:
        return render(
            request,
            "vouchers/_send_wa_form.html",
            {
                "v": v,
                "password": voucher_service.reveal_password(v),
                "phone": phone,
                "buyer_name": buyer_name,
                "mark_sold": should_mark_sold,
                "error": msg,
            },
        )
    if should_mark_sold and v.status == "available":
        sold_label = f"{buyer_name} ({phone})" if buyer_name else f"WA {phone}"
        voucher_service.mark_sold(db, v, sold_label, user, request)
        msg = f"{msg} & ditandai SOLD"
    return toast_response(msg, "success", events=["vouchersChanged"])


@router.post("/{voucher_id}/toggle")
def toggle(request: Request, voucher_id: int, user: User = Depends(require_permission("vouchers.manage")), db: Session = Depends(get_db)):
    v = _get(db, voucher_id)
    voucher_service.toggle_disable(db, v, user, request)
    return toast_response(f"Voucher {v.username} sekarang {v.status}", events=["vouchersChanged"], close_modal=False)


@router.post("/bulk-delete")
async def bulk_delete(
    request: Request,
    user: User = Depends(require_permission("vouchers.manage")),
    db: Session = Depends(get_db),
):
    form = await request.form()
    raw_ids = form.getlist("voucher_ids")
    ids = [int(x) for x in raw_ids if str(x).isdigit()]
    if not ids:
        return toast_response("Pilih minimal satu voucher terlebih dahulu", "warning", close_modal=False)
    count = voucher_service.delete_vouchers_bulk(db, ids, user, request)
    return toast_response(f"{count} voucher berhasil dihapus", events=["vouchersChanged"], close_modal=False)


@router.post("/{voucher_id}/delete")
def delete(request: Request, voucher_id: int, user: User = Depends(require_permission("vouchers.manage")), db: Session = Depends(get_db)):
    v = _get(db, voucher_id)
    uname = v.username
    voucher_service.delete_voucher(db, v, user, request)
    return toast_response(f"Voucher {uname} dihapus", events=["vouchersChanged"], close_modal=False)
