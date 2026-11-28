"""Fonnte WhatsApp API client with clear simulation mode when FONNTE_TOKEN is not set."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from app.config import get_settings


@dataclass
class FonnteResult:
    ok: bool
    simulation: bool
    detail: str
    raw: dict[str, Any]


class FonnteClient:
    def __init__(self, token: str | None = None, api_url: str | None = None) -> None:
        s = get_settings()
        self._token = (token if token is not None else s.fonnte_token).strip()
        self._api_url = (api_url or s.fonnte_api_url).strip()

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
                detail=f"[SIMULASI] Pesan WhatsApp ke {target} dicatat (FONNTE_TOKEN belum dikonfigurasi)",
                raw={"mode": "simulation", "target": target, "has_file": bool(attachment_path)},
            )

        headers = {"Authorization": self._token}
        data: dict[str, Any] = {"target": target, "message": message}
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
