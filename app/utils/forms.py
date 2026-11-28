"""Form parsing & validation helpers."""
from __future__ import annotations

import ipaddress
import re
from decimal import Decimal, InvalidOperation
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

T = TypeVar("T", bound=BaseModel)

MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$")
USERNAME_RE = re.compile(r"^[A-Za-z0-9._@-]{3,64}$")


def parse_form(model: type[T], data: dict[str, Any]) -> tuple[T | None, dict[str, str]]:
    """Validate a dict with a pydantic model and return (obj, {field: message})."""
    clean = {k: (v.strip() if isinstance(v, str) else v) for k, v in data.items()}
    try:
        return model.model_validate(clean), {}
    except ValidationError as exc:
        errors: dict[str, str] = {}
        for err in exc.errors():
            field = str(err["loc"][0]) if err.get("loc") else "__all__"
            msg = err.get("msg", "Tidak valid")
            msg = msg.removeprefix("Value error, ")
            errors.setdefault(field, msg)
        return None, errors


def normalize_phone(value: str | None) -> str | None:
    if not value:
        return None
    digits = re.sub(r"[^0-9+]", "", value).lstrip("+")
    if digits.startswith("0"):
        digits = "62" + digits[1:]
    elif digits.startswith("8"):
        digits = "62" + digits
    if not digits.isdigit() or not (9 <= len(digits) <= 15):
        raise ValueError("Nomor WhatsApp tidak valid (contoh: 081234567890)")
    return digits


def normalize_mac(value: str | None) -> str | None:
    if not value:
        return None
    if not MAC_RE.match(value):
        raise ValueError("Format MAC address tidak valid (contoh: AA:BB:CC:DD:EE:FF)")
    return value.replace("-", ":").upper()


def validate_ip(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return str(ipaddress.ip_address(value))
    except ValueError as exc:
        raise ValueError("Format IP address tidak valid") from exc


def parse_money(value: Any) -> Decimal:
    if value in (None, ""):
        return Decimal(0)
    if isinstance(value, (int, float, Decimal)):
        d = Decimal(str(value))
    else:
        s = str(value).replace("Rp", "").replace(" ", "").replace(".", "").replace(",", ".")
        try:
            d = Decimal(s)
        except InvalidOperation as exc:
            raise ValueError("Nominal tidak valid") from exc
    if d < 0:
        raise ValueError("Nominal tidak boleh negatif")
    return d.quantize(Decimal("1"))


def empty_to_none(value: Any) -> Any:
    return None if value == "" else value
