"""Fonnte WhatsApp API client (reads gateway URL, delay & encrypted token from DB settings, with .env fallback)."""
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


def _load_db_gateway(db: Session | None = None) -> dict[str, str]:
    """Return gateway config dict from DB settings, or defaults on failure."""
    defaults = {
        "token": "",
        "api_url": "",
        "device_url": "https://api.fonnte.com/device",
        "country_code": "62",
        "delay": "2-5",
    }
    try:
        from app.database import SessionLocal
        from app.services import settings_service

        def _read(sess: Session) -> dict[str, str]:
            return {
                "token": settings_service.get_setting(sess, "fonnte_token", "").strip(),
                "api_url": settings_service.get_setting(sess, "fonnte_api_url", "").strip(),
                "device_url": settings_service.get_setting(sess, "fonnte_device_url", "https://api.fonnte.com/device").strip()
                or "https://api.fonnte.com/device",
                "country_code": settings_service.get_setting(sess, "fonnte_country_code", "62").strip() or "62",
                "delay": settings_service.get_setting(sess, "fonnte_delay", "2-5").strip(),
            }

        if db is not None:
            return _read(db)
        with SessionLocal() as sess:
            return _read(sess)
    except Exception:
        return defaults


class FonnteClient:
    def __init__(
        self,
        token: str | None = None,
        api_url: str | None = None,
        country_code: str | None = None,
        delay: str | None = None,
        device_url: str | None = None,
        db: Session | None = None,
    ) -> None:
        s = get_settings()
        gw = _load_db_gateway(db)
        self._token = (token if token is not None else (gw["token"] or s.fonnte_token)).strip()
        self._api_url = (api_url or gw["api_url"] or s.fonnte_api_url or "https://api.fonnte.com/send").strip()
        self._device_url = (device_url or gw["device_url"] or "https://api.fonnte.com/device").strip()
        self._country_code = (country_code or gw["country_code"] or "62").strip()
        self._delay = (delay if delay is not None else gw["delay"]).strip()

    @property
    def is_configured(self) -> bool:
        return bool(self._token) and not get_settings().is_testing

    def check_device_status(self) -> FonnteResult:
        """Query Fonnte /device endpoint to inspect live WhatsApp connection & quota."""
        if not self.is_configured:
            return FonnteResult(
                ok=False,
                simulation=True,
                detail="Token Fonnte belum diisi (atau sedang mode testing).",
                raw={"mode": "simulation"},
            )
        try:
            resp = httpx.post(self._device_url, headers={"Authorization": self._token}, timeout=15)
            payload = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {"raw": resp.text[:300]}
            ok = resp.status_code < 400 and bool(payload.get("status", False))
            if ok:
                dev = payload.get("device") or "-"
                name = payload.get("name") or "-"
                dstatus = payload.get("device_status") or "connected"
                quota = payload.get("quota") or "-"
                exp = payload.get("expired") or "-"
                detail = f"Device: {name} ({dev}) · Status: {dstatus} · Kuota: {quota} · Exp: {exp}"
            else:
                detail = str(payload.get("reason") or payload.get("detail") or f"HTTP {resp.status_code}")
            return FonnteResult(ok=ok, simulation=False, detail=detail, raw=payload)
        except Exception as exc:
            return FonnteResult(ok=False, simulation=False, detail=f"Gagal cek device Fonnte: {exc}", raw={})

    def send_message(self, target: str, message: str, *, attachment_path: str | None = None, delay: str | None = None) -> FonnteResult:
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
        use_delay = delay if delay is not None else self._delay
        if use_delay:
            data["delay"] = use_delay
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
