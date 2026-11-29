"""Database initialisation, safe migrations and seed data.

Migrations are *additive only*: tables are created when missing and new columns are
added with ALTER TABLE ADD COLUMN. Nothing is ever dropped automatically.
"""
from __future__ import annotations

import logging
from collections.abc import Callable

from sqlalchemy import inspect, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app import models  # noqa: F401  (register tables)
from app.config import get_settings
from app.database import Base, SessionLocal, get_engine
from app.models import Permission, Role, SchemaMigration, User
from app.security import hash_password, validate_password_strength
from app.utils.timeutil import now

log = logging.getLogger(__name__)

PERMISSIONS: dict[str, str] = {
    "dashboard.view": "Melihat dashboard",
    "customers.view": "Melihat pelanggan",
    "customers.manage": "Tambah/edit pelanggan",
    "customers.delete": "Hapus pelanggan",
    "packages.view": "Melihat paket",
    "packages.manage": "Kelola paket",
    "routers.view": "Melihat router",
    "routers.manage": "Kelola router",
    "vouchers.view": "Melihat voucher",
    "vouchers.manage": "Kelola voucher",
    "bindings.view": "Melihat hotspot binding",
    "bindings.manage": "Kelola hotspot binding",
    "invoices.view": "Melihat invoice",
    "invoices.manage": "Kelola invoice",
    "payments.manage": "Terima pembayaran",
    "notifications.manage": "Kelola notifikasi",
    "settings.manage": "Kelola pengaturan",
    "backups.manage": "Kelola backup",
    "users.manage": "Kelola pengguna",
    "audit.view": "Melihat audit log",
}

ROLES: dict[str, tuple[str, list[str]]] = {
    "superadmin": ("Super Admin", list(PERMISSIONS)),
    "admin": (
        "Admin",
        [p for p in PERMISSIONS if p not in ("users.manage", "backups.manage")],
    ),
    "kasir": (
        "Kasir",
        [
            "dashboard.view",
            "customers.view",
            "packages.view",
            "vouchers.view",
            "vouchers.manage",
            "bindings.view",
            "invoices.view",
            "invoices.manage",
            "payments.manage",
        ],
    ),
    "teknisi": (
        "Teknisi",
        [
            "dashboard.view",
            "customers.view",
            "packages.view",
            "routers.view",
            "routers.manage",
            "vouchers.view",
            "bindings.view",
            "bindings.manage",
        ],
    ),
}


# --------------------------------------------------------------------------- migrations
def _add_column_if_missing(engine: Engine, table: str, column: str, ddl: str) -> None:
    cols = {c["name"] for c in inspect(engine).get_columns(table)}
    if column not in cols:
        with engine.begin() as conn:
            conn.execute(text(f'ALTER TABLE "{table}" ADD COLUMN {column} {ddl}'))
        log.info("Migration: added column %s.%s", table, column)


def _m0001_initial(engine: Engine) -> None:
    # Tables are created by create_all(); nothing else to do.
    return None


def _m0002_binding_arp_dhcp(engine: Engine) -> None:
    _add_column_if_missing(engine, "hotspot_bindings", "arp_interface", "VARCHAR(64)")
    _add_column_if_missing(engine, "hotspot_bindings", "dhcp_server", "VARCHAR(64)")
    _add_column_if_missing(engine, "hotspot_bindings", "sync_dhcp_lease", "BOOLEAN NOT NULL DEFAULT 1")
    _add_column_if_missing(engine, "hotspot_bindings", "sync_arp_static", "BOOLEAN NOT NULL DEFAULT 1")
    _add_column_if_missing(engine, "hotspot_bindings", "dhcp_remote_id", "VARCHAR(32)")
    _add_column_if_missing(engine, "hotspot_bindings", "arp_remote_id", "VARCHAR(32)")


def _m0003_customer_service_type(engine: Engine) -> None:
    _add_column_if_missing(engine, "customers", "service_type", "VARCHAR(12) NOT NULL DEFAULT 'pppoe'")


def _m0004_router_is_default(engine: Engine) -> None:
    _add_column_if_missing(engine, "routers", "is_default", "BOOLEAN NOT NULL DEFAULT 0")


def _m0005_binding_simple_queue(engine: Engine) -> None:
    _add_column_if_missing(engine, "hotspot_bindings", "download_kbps", "INTEGER")
    _add_column_if_missing(engine, "hotspot_bindings", "upload_kbps", "INTEGER")
    _add_column_if_missing(engine, "hotspot_bindings", "sync_simple_queue", "BOOLEAN NOT NULL DEFAULT 1")
    _add_column_if_missing(engine, "hotspot_bindings", "queue_parent", "VARCHAR(100)")
    _add_column_if_missing(engine, "hotspot_bindings", "queue_remote_id", "VARCHAR(32)")


def _m0006_user_pin(engine: Engine) -> None:
    _add_column_if_missing(engine, "users", "pin_hash", "VARCHAR(255)")


def _m0007_network_topology(engine: Engine) -> None:
    # network_devices table is created automatically by Base.metadata.create_all()
    return None


# (version, description, function). Append new migrations at the end. Never edit old ones.
MIGRATIONS: list[tuple[str, str, Callable[[Engine], None]]] = [
    ("0001_initial", "Skema awal ARS NET Smart Billing", _m0001_initial),
    ("0002_binding_arp_dhcp", "Kolom static ARP dan DHCP lease pada hotspot_bindings", _m0002_binding_arp_dhcp),
    ("0003_customer_service_type", "Dukungan pelanggan bulanan Hotspot Binding (service_type)", _m0003_customer_service_type),
    ("0004_router_is_default", "Kolom is_default pada routers", _m0004_router_is_default),
    ("0005_binding_simple_queue", "Kolom Simple Queue (download/upload) pada hotspot_bindings", _m0005_binding_simple_queue),
    ("0006_user_pin", "Kolom pin_hash untuk login PIN pada users", _m0006_user_pin),
    ("0007_network_topology", "Tabel network_devices untuk Topologi Map & Monitoring Alat", _m0007_network_topology),
]


def run_migrations(engine: Engine | None = None) -> list[str]:
    engine = engine or get_engine()
    Base.metadata.create_all(engine)  # creates missing tables only
    applied: list[str] = []
    with Session(engine) as db:
        done = set(db.scalars(select(SchemaMigration.version)))
        for version, desc, fn in MIGRATIONS:
            if version in done:
                continue
            fn(engine)
            db.add(SchemaMigration(version=version, description=desc, applied_at=now()))
            db.commit()
            applied.append(version)
            log.info("Migration applied: %s", version)
    return applied


# --------------------------------------------------------------------------- seeds
def seed_rbac(db: Session) -> None:
    existing = {p.code: p for p in db.scalars(select(Permission))}
    for code, desc in PERMISSIONS.items():
        if code not in existing:
            p = Permission(code=code, description=desc)
            db.add(p)
            existing[code] = p
    db.flush()
    for name, (label, perms) in ROLES.items():
        role = db.scalar(select(Role).where(Role.name == name))
        if role is None:
            role = Role(name=name, label=label)
            db.add(role)
            role.permissions = [existing[c] for c in perms]
        elif name == "superadmin":
            role.permissions = [existing[c] for c in perms]
        else:
            # Ensure newly introduced read permission (bindings.view) is granted to existing roles
            if "bindings.view" in perms and "bindings.view" not in role.permission_codes:
                role.permissions.append(existing["bindings.view"])
            if name == "admin" and "backups.manage" in role.permission_codes:
                role.permissions = [p for p in role.permissions if p.code != "backups.manage"]
    db.commit()


def create_user(db: Session, username: str, password: str, role_name: str = "superadmin", full_name: str = "") -> User:
    err = validate_password_strength(password)
    if err:
        raise ValueError(err)
    role = db.scalar(select(Role).where(Role.name == role_name))
    if role is None:
        raise ValueError(f"Role '{role_name}' tidak ditemukan")
    if db.scalar(select(User).where(User.username == username)):
        raise ValueError(f"Username '{username}' sudah dipakai")
    user = User(username=username, full_name=full_name or username, password_hash=hash_password(password), role_id=role.id)
    db.add(user)
    db.commit()
    return user


def seed_initial_admin(db: Session) -> None:
    s = get_settings()
    if db.scalar(select(User.id).limit(1)) is not None:
        return
    if s.initial_admin_username and s.initial_admin_password:
        create_user(db, s.initial_admin_username, s.initial_admin_password, "superadmin", "Administrator")
        log.warning("Admin awal '%s' dibuat dari .env. Segera ganti password dan hapus INITIAL_ADMIN_PASSWORD.", s.initial_admin_username)
    else:
        log.warning("Belum ada user. Jalankan: python -m app.cli create-admin")


def init_db() -> None:
    engine = get_engine()
    run_migrations(engine)
    db = SessionLocal()
    try:
        seed_rbac(db)
        seed_initial_admin(db)
    finally:
        db.close()
