"""Abstract payment gateway interface for QRIS providers."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any


class PaymentGatewayError(RuntimeError):
    """Raised when payment gateway API fails or returns invalid data."""


@dataclass
class QrisChargeResult:
    provider: str
    provider_ref: str
    qr_string: str
    expires_at: datetime
    is_simulation: bool
    raw: dict[str, Any]


@dataclass
class WebhookEventData:
    provider: str
    event_key: str
    provider_ref: str
    status: str  # paid | pending | expired | failed
    amount: Decimal
    event_type: str


class PaymentGatewayAdapter(ABC):
    provider_name: str = ""

    @abstractmethod
    def is_configured(self) -> bool:
        """Return True when real credentials are configured."""

    @abstractmethod
    def create_qris_charge(
        self,
        *,
        order_id: str,
        amount: Decimal,
        customer_name: str = "",
        expiry_minutes: int = 30,
    ) -> QrisChargeResult:
        """Create a dynamic QRIS payment charge."""

    @abstractmethod
    def verify_webhook(self, headers: dict[str, str], payload: dict[str, Any]) -> bool:
        """Verify webhook signature/token."""

    @abstractmethod
    def parse_webhook(self, payload: dict[str, Any]) -> WebhookEventData:
        """Normalize provider webhook payload into WebhookEventData."""
