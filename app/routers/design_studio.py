"""Dedicated Visual Design Studio for Hotspot Vouchers & Payment Receipts (layout, position & spacing controls)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import csrf_protect, require_permission
from app.models import User
from app.services import settings_service
from app.services.audit_service import audit
from app.templating import render
from app.utils.htmx import toast_response

router = APIRouter(prefix="/design-studio", dependencies=[Depends(csrf_protect)])

DESIGN_STR_KEYS = (
    "voucher_theme",
    "voucher_accent_color",
    "voucher_header_text",
    "voucher_footer_text",
    "voucher_width_mm",
    "voucher_layout",
    "voucher_header_align",
    "voucher_price_pos",
    "voucher_padding_top",
    "voucher_padding_x",
    "voucher_font_scale",
    "voucher_qr_size",
    "receipt_theme",
    "receipt_accent_color",
    "receipt_title",
    "receipt_footer",
    "receipt_width_mm",
    "receipt_header_align",
    "receipt_qr_pos",
    "receipt_padding_top",
    "receipt_font_scale",
    "receipt_qr_size",
)

DESIGN_BOOL_KEYS = (
    "voucher_show_qr",
    "voucher_show_price",
    "voucher_show_duration",
    "voucher_show_quota",
    "receipt_show_qr",
    "receipt_show_address",
    "receipt_show_phone",
)


def save_design_form(db: Session, form, user: User, request: Request) -> None:
    for k in DESIGN_STR_KEYS:
        if k in form:
            settings_service.set_setting(db, k, str(form.get(k) or "").strip())
    for k in DESIGN_BOOL_KEYS:
        settings_service.set_setting(db, k, "true" if str(form.get(k) or "").lower() in ("true", "1", "on", "yes") else "false")
    audit(db, "design.update", "Perbarui desain visual & tata letak Voucher / Kuitansi", user=user, request=request)
    db.commit()


@router.get("")
def index(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    cfg = settings_service.all_settings(db)
    return render(
        request,
        "design/index.html",
        {
            "active_menu": "design_studio",
            "cfg": cfg,
        },
    )


@router.post("")
async def save(request: Request, user: User = Depends(require_permission("notifications.manage")), db: Session = Depends(get_db)):
    form = await request.form()
    save_design_form(db, form, user, request)
    return toast_response("Desain & tata letak Voucher / Kuitansi berhasil disimpan", close_modal=False)
