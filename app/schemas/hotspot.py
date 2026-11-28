"""Validation schemas for Hotspot vouchers and IP bindings."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.schemas.package import UNIT_MINUTES
from app.utils.forms import empty_to_none, normalize_mac, parse_money, validate_ip


class VoucherBatchForm(BaseModel):
    router_id: int | None = None
    package_id: int | None = None
    qty: int = Field(default=10, ge=1, le=500)
    prefix: str = Field(default="ARS", max_length=12)
    code_length: int = Field(default=6, ge=4, le=12)
    same_user_pass: bool = False
    hotspot_profile: str = Field(default="", max_length=100)
    price: Decimal = Decimal(0)
    duration_value: int | None = Field(default=None, ge=1)
    duration_unit: str = "hours"
    duration_minutes: int | None = Field(default=None, ge=1)
    quota_gb: float | None = Field(default=None, gt=0)
    quota_mb: int | None = Field(default=None, ge=1)
    rate_limit: str | None = Field(default=None, max_length=50)
    valid_days: int | None = Field(default=30, ge=1, le=365)
    comment: str | None = Field(default=None, max_length=200)

    @field_validator("router_id", "package_id", "duration_value", "duration_minutes", "quota_gb", "quota_mb", "valid_days", mode="before")
    @classmethod
    def _opt_int(cls, v):
        if isinstance(v, str):
            v = v.replace(",", ".").strip()
        return empty_to_none(v)

    @field_validator("duration_unit")
    @classmethod
    def _unit(cls, v: str) -> str:
        if v not in UNIT_MINUTES:
            raise ValueError("Satuan durasi tidak valid")
        return v

    @model_validator(mode="after")
    def _convert_units(self):
        if self.duration_value is not None and self.duration_value > 0:
            self.duration_minutes = self.duration_value * UNIT_MINUTES[self.duration_unit]
        if self.quota_gb is not None and self.quota_gb > 0:
            self.quota_mb = max(1, int(round(self.quota_gb * 1024)))
        return self

    @field_validator("rate_limit", "comment", mode="before")
    @classmethod
    def _opt_str(cls, v):
        return empty_to_none(v)

    @field_validator("same_user_pass", mode="before")
    @classmethod
    def _bool(cls, v):
        if isinstance(v, bool):
            return v
        return str(v or "").strip().lower() in {"1", "true", "yes", "on"}

    @field_validator("price", mode="before")
    @classmethod
    def _money(cls, v):
        return parse_money(v)

    @field_validator("prefix")
    @classmethod
    def _prefix(cls, v: str) -> str:
        clean = "".join(ch for ch in v.upper() if ch.isalnum())
        return clean[:12]


class BindingForm(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    customer_id: int | None = None
    mac_address: str = Field(min_length=11, max_length=17)
    ip_address: str | None = None
    router_id: int | None = None
    package_id: int | None = None
    hotspot_profile: str | None = Field(default=None, max_length=100)
    installation_date: date | None = None
    binding_type: str = Field(default="regular")
    confirm_bypass: bool = False
    arp_interface: str | None = Field(default=None, max_length=64)
    dhcp_server: str | None = Field(default=None, max_length=64)
    sync_dhcp_lease: bool = True
    sync_arp_static: bool = True
    download_mbps: float | None = Field(default=None, ge=0)
    upload_mbps: float | None = Field(default=None, ge=0)
    sync_simple_queue: bool = True
    queue_parent: str | None = Field(default=None, max_length=100)
    is_enabled: bool = True
    notes: str | None = Field(default=None, max_length=500)

    @property
    def download_kbps(self) -> int | None:
        return int(round(self.download_mbps * 1000)) if self.download_mbps and self.download_mbps > 0 else None

    @property
    def upload_kbps(self) -> int | None:
        return int(round(self.upload_mbps * 1000)) if self.upload_mbps and self.upload_mbps > 0 else None

    @field_validator(
        "customer_id", "router_id", "package_id", "installation_date",
        "hotspot_profile", "arp_interface", "dhcp_server", "download_mbps", "upload_mbps", "queue_parent", "notes",
        mode="before",
    )
    @classmethod
    def _opt(cls, v):
        return empty_to_none(v)

    @field_validator("mac_address")
    @classmethod
    def _mac(cls, v: str) -> str:
        out = normalize_mac(v)
        if not out:
            raise ValueError("MAC address wajib diisi")
        return out

    @field_validator("ip_address", mode="before")
    @classmethod
    def _ip(cls, v):
        return validate_ip(empty_to_none(v))

    @field_validator("binding_type")
    @classmethod
    def _btype(cls, v: str) -> str:
        if v not in ("regular", "blocked", "bypassed"):
            raise ValueError("Tipe binding tidak valid")
        return v

    @field_validator("confirm_bypass", "sync_dhcp_lease", "sync_arp_static", "sync_simple_queue", "is_enabled", mode="before")
    @classmethod
    def _bool(cls, v):
        if isinstance(v, bool):
            return v
        return str(v or "").strip().lower() in {"1", "true", "yes", "on"}

    @model_validator(mode="after")
    def _check_bypass_confirm(self):
        if self.binding_type == "bypassed" and not self.confirm_bypass:
            raise ValueError(
                "Tipe 'bypassed' melewati autentikasi Hotspot. Centang konfirmasi risiko keamanan terlebih dahulu."
            )
        return self
