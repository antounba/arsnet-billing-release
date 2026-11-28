"""Internet packages."""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy import CheckConstraint, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.base import TimestampMixin

SERVICE_TYPES = ("pppoe", "hotspot")
PACKAGE_STATUSES = ("active", "inactive")


class Package(TimestampMixin, Base):
    __tablename__ = "packages"
    __table_args__ = (
        UniqueConstraint("name", "service_type", name="uq_package_name_type"),
        CheckConstraint("service_type in ('pppoe','hotspot')", name="ck_package_service_type"),
        CheckConstraint("status in ('active','inactive')", name="ck_package_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), index=True)
    service_type: Mapped[str] = mapped_column(String(10), index=True)
    download_kbps: Mapped[int] = mapped_column(Integer, default=0)
    upload_kbps: Mapped[int] = mapped_column(Integer, default=0)
    monthly_price: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0)
    voucher_price: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0)
    # Name of PPP Profile (pppoe) or Hotspot User Profile (hotspot) on MikroTik
    mikrotik_profile: Mapped[str] = mapped_column(String(100), default="")
    # Optional queue / simple queue name or parent
    queue_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # Hotspot voucher duration (minutes) - null = unlimited / monthly
    duration_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Voucher validity after first login (minutes)
    validity_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    quota_mb: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(10), default="active", index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    @property
    def rate_limit(self) -> str:
        """MikroTik rate-limit string (upload/download), e.g. '5M/10M'."""

        # RouterOS uses decimal units: 1M = 1000k
        def fmt(kbps: int) -> str:
            if kbps <= 0:
                return "0"
            if kbps % 1000 == 0:
                return f"{kbps // 1000}M"
            return f"{kbps}k"

        return f"{fmt(self.upload_kbps)}/{fmt(self.download_kbps)}"

    @property
    def speed_label(self) -> str:
        def fmt(kbps: int) -> str:
            if kbps <= 0:
                return "-"
            if kbps >= 1000:
                return f"{kbps / 1000:g} Mbps"
            return f"{kbps} Kbps"

        return f"↓ {fmt(self.download_kbps)} / ↑ {fmt(self.upload_kbps)}"
