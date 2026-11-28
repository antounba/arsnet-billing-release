"""Payment gateway adapters (Midtrans & Xendit QRIS)."""
from app.integrations.payment.base import PaymentGatewayAdapter, PaymentGatewayError, QrisChargeResult, WebhookEventData
from app.integrations.payment.midtrans import MidtransAdapter
from app.integrations.payment.xendit import XenditAdapter


def get_payment_adapter(provider: str) -> PaymentGatewayAdapter:
    p = (provider or "midtrans").lower()
    if p == "xendit":
        return XenditAdapter()
    return MidtransAdapter()


__all__ = [
    "MidtransAdapter",
    "PaymentGatewayAdapter",
    "PaymentGatewayError",
    "QrisChargeResult",
    "WebhookEventData",
    "XenditAdapter",
    "get_payment_adapter",
]
