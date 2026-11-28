"""Fonnte WhatsApp API client (reads gateway URL & encrypted token from DB settings, with .env fallback)."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.config import get_settings


@dataclass
class FonnteResult:
    ok: bool
    simulation: bool
    detail: str
    raw: dict[str, Any]


def _load_db_gateway(db: Session | None = None) -> tuple[str, str, str]:
    """Return (token, api_url, country_code) from DB settings, or empty strings on failure."""
    try:
        from app.database import SessionLocal
        from app.services import settings_service

        if db is not None:
            return (
                settings_service.get_setting(db, "fonnte_token", "").strip(),
                settings_service.get_setting(db, "fonnte_api_url", "").strip(),
                settings_service.get_setting(db, "fonnte_country_code", "62").strip() or "62",
            )
        with SessionLocal() as sess:
            return (
                settings_service.get_setting(sess, "fonnte_token", "").strip(),
                settings_service.get_setting(sess, "fonnte_api_url", "").strip(),
                settings_service.get_setting(sess, "fonnte_country_code", "62").strip() or "62",
            )
    except Exception:
        return "", "", "62"


class FonnteClient:
    def __init__(
        self,
        token: str | None = None,
        api_url: str | None = None,
        country_code: str | None = None,
        db: Session | None = None,
    ) -> None:
        s = get_settings()
        db_token, db_url, db_cc = _load_db_gateway(db)
        self._token = (token if token is not None else (db_token or s.fonnte_token)).strip()
        self._api_url = (api_url or db_url or s.fonnte_api_url or "https://api.fonnte.com/send").strip()
        self._country_code = (country_code or db_cc or "62").strip()

    @property
    def is_configured(self) -> bool:
        return bool(self._token) and not get_settings().is_testing

    def send_message(self, target: str, message: str, *, attachment_path: str | None = None) -> FonnteResult:
        if not target:
            return FonnteResult(ok=False, simulation=not self.is_configured, detail="Nomor tujuan kosong", raw={})

        if not self.is_configured:
            return FonnteResult(
                ok=True,
                simulation=True,
                detail=f"[SIMULASI] Pesan WhatsApp ke {target} dicatat (Token Fonnte belum diisi di Pengaturan Gateway)",
                raw={"mode": "simulation", "target": target, "has_file": bool(attachment_path)},
            )

        headers = {"Authorization": self._token}
        data: dict[str, Any] = {
            "target": target,
            "message": message,
            "countryCode": self._country_code,
        }
        files = None
        f_handle = None
        try:
            if attachment_path and Path(attachment_path).is_file():
                f_handle = open(attachment_path, "rb")
                files = {"file": (Path(attachment_path).name, f_handle)}
            resp = httpx.post(self._api_url, headers=headers, data=data, files=files, timeout=20)
            payload = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {"raw": resp.text[:300]}
            ok = resp.status_code < 400 and bool(payload.get("status", True))
            detail = str(payload.get("detail") or payload.get("reason") or ("Terkirim" if ok else f"HTTP {resp.status_code}"))
            return FonnteResult(ok=ok, simulation=False, detail=detail, raw=payload)
        except Exception as exc:
            return FonnteResult(ok=False, simulation=False, detail=f"Fonnte error: {exc}", raw={})
        finally:
            if f_handle:
                f_handle.close()
