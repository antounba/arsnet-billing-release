"""Midtrans Core API QRIS adapter with signature verification and simulation mode."""
from __future__ import annotations

import base64
import hashlib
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


class MidtransAdapter(PaymentGatewayAdapter):
    provider_name = "midtrans"

    def _server_key(self) -> str:
        return get_settings().midtrans_server_key.strip()

    def is_configured(self) -> bool:
        return bool(self._server_key()) and not get_settings().is_testing

    def _base_url(self) -> str:
        return (
            "https://api.midtrans.com"
            if get_settings().midtrans_is_production
            else "https://api.sandbox.midtrans.com"
        )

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
            qr_sim = f"00020101021226580014ID.ARSNET.SIM520454115303360540{gross}5802ID5910ARSNET-SIM62{order_id}"
            return QrisChargeResult(
                provider="midtrans",
                provider_ref=order_id,
                qr_string=qr_sim,
                expires_at=expires_at,
                is_simulation=True,
                raw={"mode": "simulation", "order_id": order_id, "gross_amount": gross},
            )

        auth = base64.b64encode(f"{self._server_key()}:".encode()).decode()
        body = {
            "payment_type": "qris",
            "transaction_details": {"order_id": order_id, "gross_amount": gross},
            "custom_expiry": {"expiry_duration": expiry_minutes, "unit": "minute"},
            "customer_details": {"first_name": customer_name or "Pelanggan ARS NET"},
        }
        try:
            resp = httpx.post(
                f"{self._base_url()}/v2/charge",
                json=body,
                headers={"Authorization": f"Basic {auth}", "Accept": "application/json"},
                timeout=15,
            )
            data = resp.json()
        except Exception as exc:
            raise PaymentGatewayError(f"Midtrans request gagal: {exc}") from exc

        qr_str = data.get("qr_string") or ""
        if not qr_str:
            for act in data.get("actions") or []:
                if act.get("name") in ("generate-qr-code", "generate-qr-code-v2"):
                    qr_str = act.get("url", "")
                    break
        if resp.status_code >= 400 or not qr_str:
            raise PaymentGatewayError(f"Midtrans menolak transaksi: {data.get('status_message', resp.text[:200])}")

        return QrisChargeResult(
            provider="midtrans",
            provider_ref=order_id,
            qr_string=qr_str,
            expires_at=expires_at,
            is_simulation=False,
            raw=data,
        )

    def compute_signature(self, order_id: str, status_code: str, gross_amount: str, server_key: str | None = None) -> str:
        key = server_key if server_key is not None else (self._server_key() or "SIMULATION_MIDTRANS_KEY")
        raw = f"{order_id}{status_code}{gross_amount}{key}"
        return hashlib.sha512(raw.encode()).hexdigest()

    def verify_webhook(self, headers: dict[str, str], payload: dict[str, Any]) -> bool:
        sig = str(payload.get("signature_key") or "")
        order_id = str(payload.get("order_id") or "")
        status_code = str(payload.get("status_code") or "")
        gross_amount = str(payload.get("gross_amount") or "")
        if not (sig and order_id and status_code and gross_amount):
            return False
        expected = self.compute_signature(order_id, status_code, gross_amount)
        return hmac.compare_digest(expected.lower(), sig.lower())

    def parse_webhook(self, payload: dict[str, Any]) -> WebhookEventData:
        order_id = str(payload.get("order_id") or "")
        tx_status = str(payload.get("transaction_status") or "").lower()
        tx_id = str(payload.get("transaction_id") or order_id)
        gross = Decimal(str(payload.get("gross_amount") or "0")).quantize(Decimal("1"))

        if tx_status in ("settlement", "capture"):
            status = "paid"
        elif tx_status == "expire":
            status = "expired"
        elif tx_status in ("cancel", "deny", "failure"):
            status = "failed"
        else:
            status = "pending"

        event_key = f"{tx_id}:{tx_status}"
        return WebhookEventData(
            provider="midtrans",
            event_key=event_key,
            provider_ref=order_id,
            status=status,
            amount=gross,
            event_type=tx_status or "unknown",
        )
