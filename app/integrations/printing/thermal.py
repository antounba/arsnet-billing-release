"""Thermal ESC/POS receipt builder and optional TCP network printer sender."""
from __future__ import annotations

import socket

from app.models import Customer, Invoice, Payment
from app.templating import rupiah


def build_escpos_receipt(
    *,
    payment: Payment,
    invoice: Invoice,
    customer: Customer | None,
    company_name: str = "ARS NET",
    admin_name: str = "Admin",
    footer: str = "Terima kasih.",
    width_chars: int = 32,
) -> bytes:
    """Build raw ESC/POS bytes suitable for 58mm (32 chars) or 80mm (48 chars) thermal printers."""
    line = "-" * width_chars
    cust_name = customer.name if customer else (invoice.buyer_name or "-")
    lines = [
        company_name.center(width_chars),
        "KUITANSI PEMBAYARAN".center(width_chars),
        line,
        f"No Trx : {payment.payment_number}",
        f"Invoice: {invoice.invoice_number}",
        f"Nama   : {cust_name[:width_chars - 9]}",
        f"Metode : {payment.method.upper()}",
        f"Tanggal: {payment.paid_at.strftime('%d/%m/%Y %H:%M') if payment.paid_at else '-'}",
        f"Kasir  : {admin_name}",
        line,
        f"TOTAL  : {rupiah(payment.amount)}",
        f"STATUS : {invoice.status.upper()}",
        line,
        footer[:width_chars].center(width_chars),
        "\n\n",
    ]
    # ESC @ (init) + text + GS V 1 (partial cut)
    return b"\x1b@" + ("\n".join(lines)).encode("ascii", errors="replace") + b"\x1dV\x01"


def send_to_network_printer(ip: str, port: int, data: bytes, timeout: int = 5) -> tuple[bool, str]:
    """Send raw ESC/POS bytes to a TCP/IP thermal printer (usually port 9100)."""
    if not ip:
        return False, "IP printer jaringan belum dikonfigurasi"
    try:
        with socket.create_connection((ip, int(port or 9100)), timeout=timeout) as sock:
            sock.sendall(data)
        return True, f"Terkirim ke printer {ip}:{port}"
    except Exception as exc:
        return False, f"Gagal mencetak ke {ip}:{port} ({exc})"
