"""Command line utilities.

    python -m app.cli init-env        Create .env with random secret keys
    python -m app.cli init-db         Create/migrate database and seed roles
    python -m app.cli create-admin    Create a superadmin user (interactive)
    python -m app.cli create-user USERNAME --role kasir
"""
from __future__ import annotations

import argparse
import getpass
import secrets
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def cmd_init_env(args) -> int:
    from cryptography.fernet import Fernet

    target = BASE_DIR / ".env"
    if target.exists() and not args.force:
        print(f"{target} sudah ada. Gunakan --force untuk menimpa (key lama akan hilang!).")
        return 1
    example = (BASE_DIR / ".env.example").read_text(encoding="utf-8")
    lines = []
    for line in example.splitlines():
        if line.startswith("APP_SECRET_KEY="):
            line = f"APP_SECRET_KEY={secrets.token_urlsafe(48)}"
        elif line.startswith("APP_ENCRYPTION_KEY="):
            line = f"APP_ENCRYPTION_KEY={Fernet.generate_key().decode()}"
        lines.append(line)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f".env dibuat di {target}. SIMPAN APP_ENCRYPTION_KEY dengan aman (dibutuhkan untuk restore).")
    return 0


def _prepare():
    from app.config import get_settings
    from app.migrations import init_db

    s = get_settings()
    s.validate()
    s.ensure_dirs()
    init_db()


def cmd_init_db(args) -> int:
    _prepare()
    print("Database siap.")
    return 0


def _create(username: str, role: str) -> int:
    from app.database import SessionLocal
    from app.migrations import create_user

    _prepare()
    pwd = getpass.getpass("Password: ")
    if pwd != getpass.getpass("Ulangi password: "):
        print("Password tidak sama.")
        return 1
    db = SessionLocal()
    try:
        create_user(db, username, pwd, role)
    except ValueError as e:
        print(f"Gagal: {e}")
        return 1
    finally:
        db.close()
    print(f"User '{username}' ({role}) dibuat.")
    return 0


def cmd_create_admin(args) -> int:
    username = args.username or input("Username admin: ").strip()
    return _create(username, "superadmin")


def cmd_create_user(args) -> int:
    return _create(args.username, args.role)


def cmd_generate_license(args) -> int:
    from app.services.license_service import generate_license_key, get_machine_id

    machine = get_machine_id() if args.this_machine else (args.machine_id or None)
    key = generate_license_key(
        licensee=args.name,
        plan=args.plan,
        days=args.days,
        max_customers=args.max_customers,
        max_routers=args.max_routers,
        machine_id=machine,
    )
    print("License Key berhasil dibuat:")
    print(key)
    if machine:
        print(f"Terikat ke Machine ID: {machine}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m app.cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("init-env")
    e.add_argument("--force", action="store_true")
    e.set_defaults(fn=cmd_init_env)
    sub.add_parser("init-db").set_defaults(fn=cmd_init_db)
    a = sub.add_parser("create-admin")
    a.add_argument("username", nargs="?")
    a.set_defaults(fn=cmd_create_admin)
    u = sub.add_parser("create-user")
    u.add_argument("username")
    u.add_argument("--role", default="kasir", choices=["superadmin", "admin", "kasir", "teknisi"])
    u.set_defaults(fn=cmd_create_user)
    lic = sub.add_parser("generate-license")
    lic.add_argument("--name", required=True, help="Nama usaha / pemilik lisensi")
    lic.add_argument("--plan", default="pro", choices=["basic", "pro", "enterprise"])
    lic.add_argument("--days", type=int, default=365, help="Masa aktif (hari), 0 = lifetime")
    lic.add_argument("--max-customers", type=int, default=0, help="0 = unlimited")
    lic.add_argument("--max-routers", type=int, default=0, help="0 = unlimited")
    lic.add_argument("--machine-id", default="", help="Machine ID server pembeli (kosong = bebas)")
    lic.add_argument("--this-machine", action="store_true", help="Ikat ke Machine ID komputer ini")
    lic.set_defaults(fn=cmd_generate_license)
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
