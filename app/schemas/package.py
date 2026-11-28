"""Pydantic schemas for package forms."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from pydantic import BaseModel, Field, field_validator, model_validator

from app.utils.forms import empty_to_none, parse_money

UNIT_MINUTES = {
    "minutes": 1,
    "hours": 60,
    "days": 1440,
    "weeks": 10080,
    "months": 43200,
}


def _to_kbps(v) -> int:
    if v in (None, ""):
        return 0
    try:
        mbps = Decimal(str(v).replace(",", "."))
    except InvalidOperation as exc:
        raise ValueError("Kecepatan tidak valid") from exc
    if mbps < 0 or mbps > 10000:
        raise ValueError("Kecepatan 0 - 10000 Mbps")
    return int(mbps * 1000)


class PackageForm(BaseModel):
    name: str = Field(min_length=2, max_length=100)
    service_type: str
    download_mbps: int = Field(default=0, alias="download_mbps")  # stored as kbps after validation
    upload_mbps: int = Field(default=0, alias="upload_mbps")
    monthly_price: Decimal = Decimal(0)
    voucher_price: Decimal = Decimal(0)
    mikrotik_profile: str = Field(min_length=1, max_length=100)
    queue_name: str | None = Field(default=None, max_length=100)
    duration_value: int | None = Field(default=None, ge=1)
    duration_unit: str = "hours"
    validity_value: int | None = Field(default=None, ge=1)
    validity_unit: str = "days"
    quota_gb: float | None = Field(default=None, gt=0)
    quota_mb: int | None = Field(default=None, ge=1)
    status: str = "active"
    description: str | None = Field(default=None, max_length=1000)

    @field_validator("queue_name", "duration_value", "validity_value", "quota_gb", "quota_mb", "description", mode="before")
    @classmethod
    def _empty(cls, v):
        if isinstance(v, str):
            v = v.replace(",", ".").strip()
        return empty_to_none(v)

    @field_validator("download_mbps", "upload_mbps", mode="before")
    @classmethod
    def _speed(cls, v):
        return _to_kbps(v)

    @field_validator("monthly_price", "voucher_price", mode="before")
    @classmethod
    def _money(cls, v):
        return parse_money(v)

    @field_validator("service_type")
    @classmethod
    def _type(cls, v):
        if v not in ("pppoe", "hotspot"):
            raise ValueError("Jenis layanan harus PPPoE atau Hotspot")
        return v

    @field_validator("status")
    @classmethod
    def _status(cls, v):
        if v not in ("active", "inactive"):
            raise ValueError("Status tidak valid")
        return v

    @field_validator("duration_unit", "validity_unit")
    @classmethod
    def _unit(cls, v):
        if v not in UNIT_MINUTES:
            raise ValueError("Satuan tidak valid")
        return v

    @model_validator(mode="after")
    def _rules(self):
        if self.quota_gb is not None and self.quota_gb > 0:
            self.quota_mb = max(1, int(round(self.quota_gb * 1024)))
        if self.service_type == "pppoe" and self.monthly_price <= 0:
            raise ValueError("Harga bulanan paket PPPoE wajib diisi")
        if self.service_type == "hotspot" and self.voucher_price <= 0:
            raise ValueError("Harga voucher paket Hotspot wajib diisi")
        return self

    @property
    def download_kbps(self) -> int:
        return self.download_mbps

    @property
    def upload_kbps(self) -> int:
        return self.upload_mbps

    @property
    def duration_minutes(self) -> int | None:
        return self.duration_value * UNIT_MINUTES[self.duration_unit] if self.duration_value else None

    @property
    def validity_minutes(self) -> int | None:
        return self.validity_value * UNIT_MINUTES[self.validity_unit] if self.validity_value else None


def split_minutes(minutes: int | None) -> tuple[int | None, str]:
    """Inverse of duration conversion for the edit form."""
    if not minutes:
        return None, "hours"
    if minutes % 43200 == 0:
        return minutes // 43200, "months"
    if minutes % 10080 == 0:
        return minutes // 10080, "weeks"
    if minutes % 1440 == 0:
        return minutes // 1440, "days"
    if minutes % 60 == 0:
        return minutes // 60, "hours"
    return minutes, "minutes"


def format_minutes(minutes: int | None) -> str:
    if not minutes:
        return "Unlimited"
    v, unit = split_minutes(minutes)
    labels = {"months": "bulan", "weeks": "minggu", "days": "hari", "hours": "jam", "minutes": "menit"}
    return f"{v} {labels[unit]}"


def format_quota(quota_mb: int | None) -> str:
    if not quota_mb:
        return ""
    if quota_mb >= 1024:
        gb = quota_mb / 1024
        txt = f"{gb:.2f}".rstrip("0").rstrip(".").replace(".", ",")
        return f"{txt} GB"
    return f"{quota_mb} MB"
