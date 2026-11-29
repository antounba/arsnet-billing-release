"""Import every model so Base.metadata knows all tables."""
from app.models.billing import Invoice, InvoiceItem, Payment, PaymentEvent
from app.models.customer import Customer, PPPoECustomer
from app.models.hotspot import HotspotBinding, HotspotVoucher
from app.models.package import Package
from app.models.router import Router, RouterJob, RouterLog
from app.models.topology import NetworkDevice
from app.models.system import (
    AICommandLog,
    AuditLog,
    NotificationJob,
    NotificationLog,
    SchemaMigration,
    Setting,
    TelegramUser,
)
from app.models.user import Permission, Role, User, role_permissions

__all__ = [
    "AICommandLog",
    "AuditLog",
    "Customer",
    "HotspotBinding",
    "HotspotVoucher",
    "Invoice",
    "InvoiceItem",
    "NetworkDevice",
    "NotificationJob",
    "NotificationLog",
    "PPPoECustomer",
    "Package",
    "Payment",
    "PaymentEvent",
    "Permission",
    "Role",
    "Router",
    "RouterJob",
    "RouterLog",
    "SchemaMigration",
    "Setting",
    "TelegramUser",
    "User",
    "role_permissions",
]
