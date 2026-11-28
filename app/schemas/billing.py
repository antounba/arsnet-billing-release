"""Validation schemas for Invoices, Payments and Auto Voucher Orders."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, Field, field_validator

from app.utils.forms import empty_to_none, normalize_phone, parse_money


class InvoiceForm(BaseModel):
    customer_id: int
    invoice_type: str = "monthly"
    period: str | None = None
    due_date: date | None = None
    package_amount: Decimal = Decimal(0)
    addon_description: str | None = Field(default=None, max_length=200)
    addon_amount: Decimal = Decimal(0)
    discount: Decimal = Decimal(0)
    penalty: Decimal = Decimal(0)
    notes: str | None = Field(default=None, max_length=500)

    @field_validator("period", "due_date", "addon_description", "notes", mode="before")
    @classmethod
    def _opt(cls, v):
        return empty_to_none(v)

    @field_validator("package_amount", "addon_amount", "discount", "penalty", mode="before")
    @classmethod
    def _money(cls, v):
        return parse_money(v)

    @field_validator("invoice_type")
    @classmethod
    def _itype(cls, v: str) -> str:
        if v not in ("monthly", "installation", "voucher", "other"):
            raise ValueError("Jenis invoice tidak valid")
        return v


class ManualPaymentForm(BaseModel):
    amount: Decimal
    method: str = "cash"
    notes: str | None = Field(default=None, max_length=300)

    @field_validator("amount", mode="before")
    @classmethod
    def _amt(cls, v):
        d = parse_money(v)
        if d <= 0:
            raise ValueError("Nominal pembayaran harus lebih dari 0")
        return d

    @field_validator("method")
    @classmethod
    def _method(cls, v: str) -> str:
        if v not in ("cash", "transfer", "qris"):
            raise ValueError("Metode pembayaran tidak valid")
        return v

    @field_validator("notes", mode="before")
    @classmethod
    def _opt(cls, v):
        return empty_to_none(v)


class AutoVoucherOrderForm(BaseModel):
    package_id: int
    router_id: int | None = None
    qty: int = Field(default=1, ge=1, le=20)
    buyer_name: str = Field(min_length=2, max_length=120)
    buyer_phone: str | None = None
    provider: str = "midtrans"

    @field_validator("router_id", mode="before")
    @classmethod
    def _opt(cls, v):
        return empty_to_none(v)

    @field_validator("buyer_phone", mode="before")
    @classmethod
    def _phone(cls, v):
        return normalize_phone(empty_to_none(v))

    @field_validator("provider")
    @classmethod
    def _prov(cls, v: str) -> str:
        v = (v or "midtrans").lower()
        if v not in ("midtrans", "xendit"):
            raise ValueError("Provider QRIS harus midtrans atau xendit")
        return v
