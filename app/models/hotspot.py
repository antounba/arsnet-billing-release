"""Hotspot vouchers and IP bindings."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.base import TimestampMixin

VOUCHER_STATUSES = ("available", "sold", "active", "used", "expired", "disabled")
BINDING_TYPES = ("regular", "blocked", "bypassed")


class HotspotVoucher(TimestampMixin, Base):
    __tablename__ = "hotspot_vouchers"
    __table_args__ = (UniqueConstraint("router_id", "username", name="uq_voucher_router_username"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    batch_code: Mapped[str] = mapped_column(String(40), index=True)
    router_id: Mapped[int | None] = mapped_column(ForeignKey("routers.id", ondelete="SET NULL"), index=True, nullable=True)
    package_id: Mapped[int | None] = mapped_column(ForeignKey("packages.id", ondelete="SET NULL"), index=True, nullable=True)
    invoice_id: Mapped[int | None] = mapped_column(ForeignKey("invoices.id", ondelete="SET NULL"), index=True, nullable=True)
    username: Mapped[str] = mapped_column(String(64), index=True)
    password_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    hotspot_profile: Mapped[str] = mapped_column(String(100), default="default")
    price: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0)
    duration_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    quota_mb: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rate_limit: Mapped[str | None] = mapped_column(String(50), nullable=True)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(12), default="available", index=True)
    sold_to: Mapped[str | None] = mapped_column(String(120), nullable=True)
    sold_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    remote_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sync_status: Mapped[str] = mapped_column(String(12), default="not_synced")
    comment: Mapped[str | None] = mapped_column(String(200), nullable=True)


class HotspotBinding(TimestampMixin, Base):
    __tablename__ = "hotspot_bindings"
    __table_args__ = (UniqueConstraint("router_id", "mac_address", name="uq_binding_router_mac"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("customers.id", ondelete="SET NULL"), index=True, nullable=True)
    name: Mapped[str] = mapped_column(String(120))
    mac_address: Mapped[str] = mapped_column(String(17), index=True)
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    router_id: Mapped[int | None] = mapped_column(ForeignKey("routers.id", ondelete="SET NULL"), index=True, nullable=True)
    package_id: Mapped[int | None] = mapped_column(ForeignKey("packages.id", ondelete="SET NULL"), index=True, nullable=True)
    hotspot_profile: Mapped[str | None] = mapped_column(String(100), nullable=True)
    installation_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    binding_type: Mapped[str] = mapped_column(String(10), default="regular")
    bypass_confirmed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    bypass_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    arp_interface: Mapped[str | None] = mapped_column(String(64), nullable=True)
    dhcp_server: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sync_dhcp_lease: Mapped[bool] = mapped_column(Boolean, default=True)
    sync_arp_static: Mapped[bool] = mapped_column(Boolean, default=True)
    dhcp_remote_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    arp_remote_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    download_kbps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    upload_kbps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sync_simple_queue: Mapped[bool] = mapped_column(Boolean, default=True)
    queue_parent: Mapped[str | None] = mapped_column(String(100), nullable=True)
    queue_remote_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    remote_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sync_status: Mapped[str] = mapped_column(String(12), default="not_synced")
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    @property
    def rate_limit(self) -> str | None:
        """MikroTik Simple Queue max-limit string (upload/download), e.g. '5M/10M'."""
        dl = int(self.download_kbps or 0)
        ul = int(self.upload_kbps or 0)
        if dl <= 0 and ul <= 0:
            return None

        def fmt(kbps: int) -> str:
            if kbps <= 0:
                return "0"
            if kbps % 1000 == 0:
                return f"{kbps // 1000}M"
            return f"{kbps}k"

        return f"{fmt(ul)}/{fmt(dl)}"
