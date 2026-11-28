"""Customers and PPPoE service accounts."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.models.base import TimestampMixin
from app.models.hotspot import HotspotBinding
from app.models.package import Package
from app.models.router import Router

CUSTOMER_STATUSES = ("active", "suspended", "inactive")
CUSTOMER_STATUS_LABELS = {"active": "Aktif", "suspended": "Suspend", "inactive": "Berhenti"}
CUSTOMER_SERVICE_TYPES = ("pppoe", "binding")
SYNC_STATUSES = ("not_synced", "pending", "synced", "failed")
CONN_STATUSES = ("unknown", "online", "offline")


class Customer(TimestampMixin, Base):
    __tablename__ = "customers"
    __table_args__ = (
        CheckConstraint("status in ('active','suspended','inactive')", name="ck_customer_status"),
        CheckConstraint("due_day between 1 and 28", name="ck_customer_due_day"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    customer_code: Mapped[str] = mapped_column(String(30), unique=True, index=True)
    service_type: Mapped[str] = mapped_column(String(12), default="pppoe", index=True)
    name: Mapped[str] = mapped_column(String(120), index=True)
    phone: Mapped[str | None] = mapped_column(String(20), index=True, nullable=True)
    address: Mapped[str | None] = mapped_column(Text, nullable=True)
    installation_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    due_day: Mapped[int] = mapped_column(Integer, default=10)
    installation_fee: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0)
    monthly_fee: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0)
    status: Mapped[str] = mapped_column(String(12), default="active", index=True)
    suspend_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    suspended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    pppoe: Mapped["PPPoECustomer | None"] = relationship(
        back_populates="customer", uselist=False, cascade="all, delete-orphan", lazy="joined"
    )
    bindings: Mapped[list[HotspotBinding]] = relationship(
        "HotspotBinding", foreign_keys=[HotspotBinding.customer_id], lazy="selectin"
    )

    @property
    def primary_binding(self) -> HotspotBinding | None:
        return self.bindings[0] if self.bindings else None

    @property
    def status_label(self) -> str:
        return CUSTOMER_STATUS_LABELS.get(self.status, self.status)


class PPPoECustomer(TimestampMixin, Base):
    __tablename__ = "pppoe_customers"

    id: Mapped[int] = mapped_column(primary_key=True)
    customer_id: Mapped[int] = mapped_column(
        ForeignKey("customers.id", ondelete="CASCADE"), unique=True, index=True
    )
    router_id: Mapped[int | None] = mapped_column(ForeignKey("routers.id", ondelete="SET NULL"), index=True, nullable=True)
    package_id: Mapped[int] = mapped_column(ForeignKey("packages.id", ondelete="RESTRICT"), index=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    password_encrypted: Mapped[str] = mapped_column(Text)
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    mac_address: Mapped[str | None] = mapped_column(String(17), nullable=True, index=True)

    # Router synchronisation
    remote_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sync_status: Mapped[str] = mapped_column(String(12), default="not_synced")
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    sync_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Monitoring snapshot (filled by router monitoring)
    conn_status: Mapped[str] = mapped_column(String(10), default="unknown", index=True)
    active_ip: Mapped[str | None] = mapped_column(String(45), nullable=True)
    uptime: Mapped[str | None] = mapped_column(String(50), nullable=True)
    caller_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    customer: Mapped[Customer] = relationship(back_populates="pppoe")
    package: Mapped[Package] = relationship(lazy="joined")
    router: Mapped[Router | None] = relationship(lazy="joined")
