"""Pydantic schemas for customer forms (supports both PPPoE and Hotspot Binding)."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.utils.forms import USERNAME_RE, empty_to_none, normalize_mac, normalize_phone, parse_money, validate_ip


class CustomerForm(BaseModel):
    service_type: str = "pppoe"
    name: str = Field(min_length=2, max_length=120)
    phone: str | None = None
    address: str | None = Field(default=None, max_length=500)
    installation_date: date | None = None
    due_day: int = Field(default=10, ge=1, le=28)
    installation_fee: Decimal = Decimal(0)
    monthly_fee: Decimal = Decimal(0)
    status: str = "active"
    notes: str | None = Field(default=None, max_length=1000)

    # PPPoE fields (required when service_type == 'pppoe')
    pppoe_username: str | None = None
    pppoe_password: str | None = None
    package_id: int | None = None
    router_id: int | None = None
    ip_address: str | None = None
    mac_address: str | None = None

    # Binding fields (used when service_type == 'binding')
    existing_binding_id: int | None = None
    binding_type: str = "bypassed"
    confirm_bypass: bool = False
    hotspot_server: str | None = Field(default=None, max_length=100)
    arp_interface: str | None = Field(default=None, max_length=64)
    dhcp_server: str | None = Field(default=None, max_length=64)
    sync_dhcp_lease: bool = True
    sync_arp_static: bool = True
    download_mbps: float | None = Field(default=None, ge=0)
    upload_mbps: float | None = Field(default=None, ge=0)
    sync_simple_queue: bool = True
    queue_parent: str | None = Field(default=None, max_length=100)

    @property
    def download_kbps(self) -> int | None:
        return int(round(self.download_mbps * 1000)) if self.download_mbps and self.download_mbps > 0 else None

    @property
    def upload_kbps(self) -> int | None:
        return int(round(self.upload_mbps * 1000)) if self.upload_mbps and self.upload_mbps > 0 else None

    @field_validator(
        "phone", "address", "notes", "pppoe_username", "pppoe_password",
        "installation_date", "package_id", "router_id", "ip_address", "mac_address",
        "existing_binding_id", "hotspot_server", "arp_interface", "dhcp_server",
        "download_mbps", "upload_mbps", "queue_parent",
        mode="before",
    )
    @classmethod
    def _empty(cls, v):
        return empty_to_none(v)

    @field_validator("service_type")
    @classmethod
    def _stype(cls, v: str) -> str:
        if v not in ("pppoe", "binding"):
            raise ValueError("Jenis layanan harus PPPoE atau Binding")
        return v

    @field_validator("confirm_bypass", "sync_dhcp_lease", "sync_arp_static", "sync_simple_queue", mode="before")
    @classmethod
    def _bool(cls, v):
        if isinstance(v, bool):
            return v
        return str(v or "").strip().lower() in {"1", "true", "yes", "on"}

    @field_validator("phone")
    @classmethod
    def _phone(cls, v):
        return normalize_phone(v)

    @field_validator("mac_address")
    @classmethod
    def _mac(cls, v):
        return normalize_mac(v)

    @field_validator("ip_address")
    @classmethod
    def _ip(cls, v):
        return validate_ip(v)

    @field_validator("installation_fee", "monthly_fee", mode="before")
    @classmethod
    def _money(cls, v):
        return parse_money(v)

    @field_validator("status")
    @classmethod
    def _status(cls, v):
        if v not in ("active", "suspended", "inactive"):
            raise ValueError("Status tidak valid")
        return v

    @field_validator("binding_type")
    @classmethod
    def _btype(cls, v):
        if v not in ("regular", "blocked", "bypassed"):
            raise ValueError("Tipe binding tidak valid")
        return v

    @field_validator("pppoe_password")
    @classmethod
    def _password(cls, v):
        if v is not None and not (4 <= len(v) <= 64):
            raise ValueError("Password PPPoE 4-64 karakter")
        if v is not None and any(c.isspace() for c in v):
            raise ValueError("Password PPPoE tidak boleh mengandung spasi")
        return v

    @model_validator(mode="after")
    def _check_by_service(self):
        if self.service_type == "pppoe":
            if not self.package_id:
                raise ValueError("Paket wajib dipilih")
            if not USERNAME_RE.match(self.pppoe_username or ""):
                raise ValueError("Username PPPoE 3-64 karakter: huruf, angka, titik, _, -, @")
        else:
            if not self.mac_address:
                raise ValueError("MAC address wajib diisi untuk pelanggan Hotspot Binding")
            if self.binding_type == "bypassed" and not self.confirm_bypass:
                raise ValueError(
                    "Tipe 'bypassed' melewati autentikasi Hotspot. Centang konfirmasi risiko keamanan terlebih dahulu."
                )
        return self
