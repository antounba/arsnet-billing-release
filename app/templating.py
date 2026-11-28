"""Jinja2 template environment, filters and render helper."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.templating import Jinja2Templates

from app.config import get_settings
from app.schemas.package import format_minutes, format_quota
from app.security import get_or_create_csrf_token

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATE_DIR))


def rupiah(value: Any) -> str:
    try:
        v = Decimal(value or 0)
    except Exception:  # noqa: BLE001
        return str(value)
    s = f"{v:,.0f}".replace(",", ".")
    return f"Rp {s}"


def fmt_date(value: date | datetime | None, fmt: str = "%d %b %Y") -> str:
    if not value:
        return "-"
    return value.strftime(fmt)


def fmt_datetime(value: datetime | None) -> str:
    if not value:
        return "-"
    return value.strftime("%d %b %Y %H:%M")


def fmt_number(value: Any) -> str:
    try:
        return f"{int(value or 0):,}".replace(",", ".")
    except (TypeError, ValueError):
        return str(value)


templates.env.filters["rupiah"] = rupiah
templates.env.filters["date"] = fmt_date
templates.env.filters["datetime"] = fmt_datetime
templates.env.filters["number"] = fmt_number
templates.env.filters["fmt_duration"] = format_minutes
templates.env.filters["fmt_quota"] = format_quota
templates.env.globals["settings"] = get_settings()

_brand_cache: dict[str, str] | None = None


def invalidate_brand_cache() -> None:
    global _brand_cache
    _brand_cache = None


def get_brand() -> dict[str, str]:
    global _brand_cache
    if _brand_cache is not None:
        return _brand_cache
    s = get_settings()
    name = s.company_name
    tagline = "Smart Billing"
    try:
        from app.database import SessionLocal
        from app.services import settings_service

        with SessionLocal() as db:
            db_name = settings_service.get_setting(db, "company_name", "").strip()
            db_tag = settings_service.get_setting(db, "company_tagline", "Smart Billing").strip()
            if db_name:
                name = db_name
            if db_tag:
                tagline = db_tag
    except Exception:
        pass
    _brand_cache = {"name": name, "tagline": tagline, "app_title": f"{name} {tagline}".strip()}
    return _brand_cache


def is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def render(request: Request, name: str, context: dict | None = None, status_code: int = 200, headers: dict | None = None):
    ctx: dict[str, Any] = {
        "request": request,
        "csrf_token": get_or_create_csrf_token(request.session),
        "current_user": getattr(request.state, "user", None),
        "brand": get_brand(),
        "active_menu": "",
    }
    if context:
        ctx.update(context)
    return templates.TemplateResponse(request, name, ctx, status_code=status_code, headers=headers)
