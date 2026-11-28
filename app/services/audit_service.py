"""Audit logging. Sensitive values are stripped before persisting."""
from __future__ import annotations

import json
from typing import Any

from fastapi import Request
from sqlalchemy.orm import Session

from app.models import AuditLog, User
from app.utils.timeutil import now

SENSITIVE_KEYS = ("password", "secret", "token", "key", "signature")


def sanitize(data: Any) -> Any:
    if isinstance(data, dict):
        return {
            k: ("***" if any(s in str(k).lower() for s in SENSITIVE_KEYS) else sanitize(v)) for k, v in data.items()
        }
    if isinstance(data, list):
        return [sanitize(v) for v in data]
    if isinstance(data, (str, int, float, bool)) or data is None:
        return data
    return str(data)


def client_ip(request: Request | None) -> str | None:
    if request is None:
        return None
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()[:45]
    return request.client.host if request.client else None


def audit(
    db: Session,
    action: str,
    description: str,
    *,
    user: User | None = None,
    request: Request | None = None,
    entity_type: str | None = None,
    entity_id: int | None = None,
    changes: dict | None = None,
    commit: bool = False,
) -> AuditLog:
    entry = AuditLog(
        user_id=user.id if user else None,
        username=user.username if user else None,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        description=description[:300],
        changes_json=json.dumps(sanitize(changes), ensure_ascii=False, default=str) if changes else None,
        ip_address=client_ip(request),
        created_at=now(),
    )
    db.add(entry)
    if commit:
        db.commit()
    return entry


def diff(before: dict, after: dict) -> dict:
    return {k: {"from": before.get(k), "to": v} for k, v in after.items() if before.get(k) != v}
