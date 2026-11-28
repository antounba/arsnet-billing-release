"""Cryptographic offline application licensing (HMAC-SHA256 signed keys + Machine ID binding)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import platform
import uuid
from datetime import date, timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.config import get_settings
from app.services import settings_service
from app.utils.timeutil import today

LICENSE_PREFIX = "ARSNET"


def _signing_secret() -> bytes:
    s = get_settings()
    raw = (s.license_signing_secret or s.secret_key or "arsnet-default-license-key").encode("utf-8")
    return hashlib.sha256(raw).digest()


def get_secret_fingerprint() -> str:
    """Short non-reversible fingerprint to verify matching signing secrets between server and client."""
    return hashlib.sha256(_signing_secret()).hexdigest()[:8].upper()


def get_machine_id() -> str:
    """Stable short fingerprint of this server/machine (safe to share with vendor for license binding)."""
    raw = f"{platform.node()}|{platform.system()}|{platform.machine()}|{uuid.getnode()}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest().upper()
    return f"{digest[:4]}-{digest[4:8]}-{digest[8:12]}-{digest[12:16]}"


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def generate_license_key(
    *,
    licensee: str,
    plan: str = "pro",
    days: int | None = 365,
    max_customers: int = 0,
    max_routers: int = 0,
    machine_id: str | None = None,
) -> str:
    """Generate a signed license key for a buyer/tenant."""
    exp = (today() + timedelta(days=days)).isoformat() if days and days > 0 else "lifetime"
    payload: dict[str, Any] = {
        "licensee": licensee.strip(),
        "plan": plan.strip().lower(),
        "max_customers": max(0, int(max_customers)),
        "max_routers": max(0, int(max_routers)),
        "machine_id": (machine_id or "").strip().upper(),
        "expires_at": exp,
        "issued_at": today().isoformat(),
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    body = _b64e(raw)
    sig = hmac.new(_signing_secret(), body.encode("ascii"), hashlib.sha256).hexdigest()[:32].upper()
    return f"{LICENSE_PREFIX}-{body}.{sig}"


def verify_license_key(key: str | None) -> dict[str, Any]:
    """Verify signature, machine binding, and expiry of a license key."""
    machine = get_machine_id()
    sec_fp = get_secret_fingerprint()
    if not key or not key.strip():
        return {
            "valid": False,
            "status": "unlicensed",
            "message": "Belum ada lisensi aktif (Mode Uji Coba / Trial).",
            "machine_id": machine,
            "secret_id": sec_fp,
            "payload": {},
        }

    k = key.strip()
    if not k.startswith(f"{LICENSE_PREFIX}-") or "." not in k:
        return {
            "valid": False,
            "status": "invalid",
            "message": "Format License Key tidak valid.",
            "machine_id": machine,
            "secret_id": sec_fp,
            "payload": {},
        }

    body, sig = k[len(LICENSE_PREFIX) + 1 :].rsplit(".", 1)
    expected = hmac.new(_signing_secret(), body.encode("ascii"), hashlib.sha256).hexdigest()[:32].upper()
    if not hmac.compare_digest(expected, sig.upper()):
        return {
            "valid": False,
            "status": "invalid",
            "message": "Tanda tangan lisensi tidak cocok (License Key tidak sah).",
            "machine_id": machine,
            "secret_id": sec_fp,
            "payload": {},
        }

    try:
        payload = json.loads(_b64d(body).decode("utf-8"))
    except Exception:
        return {
            "valid": False,
            "status": "invalid",
            "message": "Payload lisensi rusak.",
            "machine_id": machine,
            "secret_id": sec_fp,
            "payload": {},
        }

    bound_machine = (payload.get("machine_id") or "").strip().upper()
    if bound_machine and bound_machine != machine:
        return {
            "valid": False,
            "status": "machine_mismatch",
            "message": f"Lisensi terikat ke Machine ID {bound_machine}, tidak cocok dengan server ini ({machine}).",
            "machine_id": machine,
            "secret_id": sec_fp,
            "payload": payload,
        }

    exp = payload.get("expires_at", "lifetime")
    if exp != "lifetime":
        try:
            exp_date = date.fromisoformat(exp)
            if exp_date < today():
                return {
                    "valid": False,
                    "status": "expired",
                    "message": f"Lisensi telah kedaluwarsa pada {exp_date.strftime('%d/%m/%Y')}.",
                    "machine_id": machine,
                    "secret_id": sec_fp,
                    "payload": payload,
                }
        except ValueError:
            return {
                "valid": False,
                "status": "invalid",
                "message": "Tanggal kedaluwarsa lisensi tidak valid.",
                "machine_id": machine,
                "secret_id": sec_fp,
                "payload": payload,
            }

    return {
        "valid": True,
        "status": "active",
        "message": f"Lisensi aktif atas nama {payload.get('licensee', '-')} (Paket {str(payload.get('plan', 'pro')).upper()}).",
        "machine_id": machine,
        "secret_id": sec_fp,
        "payload": payload,
    }


def get_active_license(db: Session) -> dict[str, Any]:
    key = settings_service.get_setting(db, "license_key", "")
    return verify_license_key(key)


def activate_license(db: Session, key: str) -> dict[str, Any]:
    info = verify_license_key(key)
    if not info["valid"]:
        return info
    settings_service.set_setting(db, "license_key", key.strip(), is_secret=False, commit=True)
    return info
