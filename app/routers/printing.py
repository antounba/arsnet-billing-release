"""Printing routes: thermal 58/80mm browser views, ReportLab PDF receipts & voucher sheets, network ESC/POS."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.dependencies import csrf_protect, require_permission
from app.integrations.printing import (
    build_escpos_receipt,
    generate_receipt_pdf,
    generate_vouchers_pdf,
    send_to_network_printer,
)
from app.models import Customer, HotspotVoucher, Invoice, Payment, User
from app.services import payment_gateway_service, settings_service, voucher_service
from app.templating import get_brand, render
from app.utils.htmx import toast_response

router = APIRouter(prefix="/print", dependencies=[Depends(csrf_protect)])


def _load_receipt_context(db: Session, payment_id: int):
    pay = db.get(Payment, payment_id)
    if pay is None:
        raise HTTPException(404, "Transaksi pembayaran tidak ditemukan")
    inv = db.get(Invoice, pay.invoice_id)
    if inv is None:
        raise HTTPException(404, "Invoice tidak ditemukan")
    cust = db.get(Customer, inv.customer_id) if inv.customer_id else None
    admin = db.get(User, pay.received_by) if pay.received_by else None
    admin_name = (admin.full_name or admin.username) if admin else "Sistem / QRIS"
    return pay, inv, cust, admin_name


@router.get("/receipt/{payment_id}/pdf")
def receipt_pdf(payment_id: int, user: User = Depends(require_permission("invoices.view")), db: Session = Depends(get_db)):
    pay, inv, cust, admin_name = _load_receipt_context(db, payment_id)
    s = get_settings()
    pdf_bytes = generate_receipt_pdf(
        payment=pay,
        invoice=inv,
        customer=cust,
        company_name=get_brand()["name"],
        company_address=settings_service.get_setting(db, "company_address"),
        admin_name=admin_name,
        footer=settings_service.get_setting(db, "receipt_footer"),
    )
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="kuitansi_{pay.payment_number}.pdf"'},
    )


@router.get("/receipt/{payment_id}/thermal")
def receipt_thermal(
    request: Request,
    payment_id: int,
    width: int | None = None,
    user: User = Depends(require_permission("invoices.view")),
    db: Session = Depends(get_db),
):
    pay, inv, cust, admin_name = _load_receipt_context(db, payment_id)
    saved_w = settings_service.get_int_setting(db, "receipt_width_mm", 58)
    w = 80 if (width or saved_w) >= 72 else 58
    verify = f"{get_brand()['name']}|{pay.payment_number}|{inv.invoice_number}|{int(pay.amount or 0)}|{pay.status}"
    qr_uri = payment_gateway_service.qr_data_uri(verify)
    cfg = settings_service.all_settings(db)
    return render(
        request,
        "print/receipt_thermal.html",
        {
            "pay": pay,
            "inv": inv,
            "cust": cust,
            "admin_name": admin_name,
            "width_mm": w,
            "qr_uri": qr_uri,
            "company_address": cfg.get("company_address", ""),
            "company_phone": cfg.get("company_phone", ""),
            "footer": cfg.get("receipt_footer", ""),
            "design": {
                "theme": cfg.get("receipt_theme", "classic"),
                "color": cfg.get("receipt_accent_color", "#0F172A"),
                "title": cfg.get("receipt_title", "KUITANSI PEMBAYARAN"),
                "show_qr": cfg.get("receipt_show_qr", "true") == "true",
                "show_address": cfg.get("receipt_show_address", "true") == "true",
                "show_phone": cfg.get("receipt_show_phone", "true") == "true",
                "header_align": cfg.get("receipt_header_align", "center"),
                "qr_pos": cfg.get("receipt_qr_pos", "bottom_center"),
                "pad_top": int(cfg.get("receipt_padding_top") or 4),
                "font_scale": int(cfg.get("receipt_font_scale") or 100),
                "qr_size": int(cfg.get("receipt_qr_size") or 100),
            },
        },
    )


@router.post("/receipt/{payment_id}/network-print")
def receipt_network_print(
    request: Request,
    payment_id: int,
    user: User = Depends(require_permission("invoices.view")),
    db: Session = Depends(get_db),
):
    pay, inv, cust, admin_name = _load_receipt_context(db, payment_id)
    ip = settings_service.get_setting(db, "printer_ip")
    port = settings_service.get_int_setting(db, "printer_port", 9100)
    raw = build_escpos_receipt(
        payment=pay,
        invoice=inv,
        customer=cust,
        company_name=get_settings().company_name,
        admin_name=admin_name,
        footer=settings_service.get_setting(db, "receipt_footer"),
    )
    ok, msg = send_to_network_printer(ip, port, raw)
    return toast_response(msg, "success" if ok else "error", close_modal=False)


@router.get("/vouchers/pdf")
def vouchers_pdf(batch_code: str = "", user: User = Depends(require_permission("vouchers.view")), db: Session = Depends(get_db)):
    stmt = select(HotspotVoucher)
    if batch_code:
        stmt = stmt.where(HotspotVoucher.batch_code == batch_code)
    else:
        stmt = stmt.where(HotspotVoucher.status.in_(("available", "sold")))
    vouchers = list(db.scalars(stmt.order_by(HotspotVoucher.id.desc()).limit(180)))
    pdf_bytes = generate_vouchers_pdf(vouchers, company_name=get_settings().company_name)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="vouchers_{batch_code or "sheet"}.pdf"'},
    )


def _voucher_design_ctx(db: Session, vouchers: list[HotspotVoucher], width: int | None) -> dict:
    cfg = settings_service.all_settings(db)
    saved_w = settings_service.get_int_setting(db, "voucher_width_mm", 58)
    w = 80 if (width or saved_w) >= 72 else 58
    show_qr = cfg.get("voucher_show_qr", "true") == "true"
    qr_map = {v.id: payment_gateway_service.qr_data_uri(v.username) for v in vouchers} if show_qr else {}
    header_raw = cfg.get("voucher_header_text", "{company} HOTSPOT")
    header_text = header_raw.replace("{company}", get_brand()["name"])
    return {
        "vouchers": vouchers,
        "width_mm": w,
        "reveal_password": voucher_service.reveal_password,
        "qr_map": qr_map,
        "design": {
            "theme": cfg.get("voucher_theme", "classic"),
            "color": cfg.get("voucher_accent_color", "#3B82F6"),
            "header": header_text,
            "footer": cfg.get("voucher_footer_text", ""),
            "show_qr": show_qr,
            "show_price": cfg.get("voucher_show_price", "true") == "true",
            "show_duration": cfg.get("voucher_show_duration", "true") == "true",
            "show_quota": cfg.get("voucher_show_quota", "true") == "true",
            "layout": cfg.get("voucher_layout", "vertical"),
            "header_align": cfg.get("voucher_header_align", "center"),
            "price_pos": cfg.get("voucher_price_pos", "top_center"),
            "pad_top": int(cfg.get("voucher_padding_top") or 4),
            "pad_x": int(cfg.get("voucher_padding_x") or 8),
            "font_scale": int(cfg.get("voucher_font_scale") or 100),
            "qr_size": int(cfg.get("voucher_qr_size") or 96),
        },
    }


@router.get("/vouchers/thermal")
def vouchers_thermal(
    request: Request,
    batch_code: str = "",
    width: int | None = None,
    user: User = Depends(require_permission("vouchers.view")),
    db: Session = Depends(get_db),
):
    stmt = select(HotspotVoucher)
    if batch_code:
        stmt = stmt.where(HotspotVoucher.batch_code == batch_code)
    else:
        stmt = stmt.where(HotspotVoucher.status.in_(("available", "sold")))
    vouchers = list(db.scalars(stmt.order_by(HotspotVoucher.id.desc()).limit(100)))
    return render(request, "print/vouchers_thermal.html", _voucher_design_ctx(db, vouchers, width))


@router.get("/voucher/{voucher_id}/thermal")
def single_voucher_thermal(
    request: Request,
    voucher_id: int,
    width: int | None = None,
    user: User = Depends(require_permission("vouchers.view")),
    db: Session = Depends(get_db),
):
    v = db.get(HotspotVoucher, voucher_id)
    if v is None:
        raise HTTPException(404, "Voucher tidak ditemukan")
    return render(request, "print/vouchers_thermal.html", _voucher_design_ctx(db, [v], width))
