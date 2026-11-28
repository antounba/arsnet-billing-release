"""Xendit QRIS adapter with callback token verification and simulation mode."""
from __future__ import annotations

import base64
import hmac
from datetime import timedelta
from decimal import Decimal
from typing import Any

import httpx

from app.config import get_settings
from app.integrations.payment.base import (
    PaymentGatewayAdapter,
    PaymentGatewayError,
    QrisChargeResult,
    WebhookEventData,
)
from app.utils.timeutil import now


class XenditAdapter(PaymentGatewayAdapter):
    provider_name = "xendit"

    def _secret_key(self) -> str:
        return get_settings().xendit_secret_key.strip()

    def _callback_token(self) -> str:
        return get_settings().xendit_callback_token.strip() or "SIMULATION_XENDIT_TOKEN"

    def is_configured(self) -> bool:
        return bool(self._secret_key()) and not get_settings().is_testing

    def create_qris_charge(
        self,
        *,
        order_id: str,
        amount: Decimal,
        customer_name: str = "",
        expiry_minutes: int = 30,
    ) -> QrisChargeResult:
        expires_at = now() + timedelta(minutes=expiry_minutes)
        gross = int(Decimal(amount).quantize(Decimal("1")))
        if not self.is_configured():
            qr_sim = f"00020101021226580014ID.XENDIT.SIM520454115303360540{gross}5802ID5910ARSNET-XND62{order_id}"
            return QrisChargeResult(
                provider="xendit",
                provider_ref=order_id,
                qr_string=qr_sim,
                expires_at=expires_at,
                is_simulation=True,
                raw={"mode": "simulation", "reference_id": order_id, "amount": gross},
            )

        auth = base64.b64encode(f"{self._secret_key()}:".encode()).decode()
        body = {
            "reference_id": order_id,
            "type": "DYNAMIC",
            "currency": "IDR",
            "amount": gross,
            "expires_at": expires_at.isoformat() + "Z",
        }
        try:
            resp = httpx.post(
                "https://api.xendit.co/qr_codes",
                json=body,
                headers={"Authorization": f"Basic {auth}", "api-version": "2022-07-31"},
                timeout=15,
            )
            data = resp.json()
        except Exception as exc:
            raise PaymentGatewayError(f"Xendit request gagal: {exc}") from exc

        qr_str = data.get("qr_string") or ""
        if resp.status_code >= 400 or not qr_str:
            raise PaymentGatewayError(f"Xendit menolak transaksi: {data.get('message', resp.text[:200])}")

        return QrisChargeResult(
            provider="xendit",
            provider_ref=order_id,
            qr_string=qr_str,
            expires_at=expires_at,
            is_simulation=False,
            raw=data,
        )

    def verify_webhook(self, headers: dict[str, str], payload: dict[str, Any]) -> bool:
        lower = {k.lower(): v for k, v in headers.items()}
        token = lower.get("x-callback-token", "")
        if not token:
            return False
        return hmac.compare_digest(self._callback_token(), token)

    def parse_webhook(self, payload: dict[str, Any]) -> WebhookEventData:
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        ref = str(data.get("reference_id") or data.get("external_id") or "")
        event_id = str(payload.get("id") or data.get("id") or ref)
        raw_status = str(data.get("status") or payload.get("event") or "").upper()
        amount = Decimal(str(data.get("amount") or "0")).quantize(Decimal("1"))

        if raw_status in ("SUCCEEDED", "COMPLETED", "PAID", "QR.PAYMENT"):
            status = "paid"
        elif raw_status in ("EXPIRED",):
            status = "expired"
        elif raw_status in ("FAILED", "VOIDED"):
            status = "failed"
        else:
            status = "pending"

        return WebhookEventData(
            provider="xendit",
            event_key=f"{event_id}:{raw_status}",
            provider_ref=ref,
            status=status,
            amount=amount,
            event_type=raw_status or "unknown",
        )
