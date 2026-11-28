"""ReportLab PDF generator for payment receipts (with QR verification) and Hotspot voucher sheets."""
from __future__ import annotations

import io
from typing import Iterable

import qrcode
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from app.models import Customer, HotspotVoucher, Invoice, Payment
from app.services import voucher_service
from app.templating import rupiah


def _qr_image_reader(data: str) -> ImageReader:
    img = qrcode.make(data)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return ImageReader(buf)


def generate_receipt_pdf(
    *,
    payment: Payment,
    invoice: Invoice,
    customer: Customer | None,
    company_name: str = "ARS NET",
    company_address: str = "",
    admin_name: str = "Sistem",
    footer: str = "Terima kasih telah menggunakan layanan kami.",
) -> bytes:
    """Generate an A4 official payment receipt PDF with verification QR code."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    w, h = A4

    # Header
    y = h - 25 * mm
    c.setFont("Helvetica-Bold", 16)
    c.drawString(20 * mm, y, f"{company_name} — KUITANSI PEMBAYARAN")
    y -= 6 * mm
    c.setFont("Helvetica", 9)
    if company_address:
        c.drawString(20 * mm, y, company_address)
        y -= 5 * mm
    c.line(20 * mm, y, w - 20 * mm, y)

    # Transaction details
    y -= 10 * mm
    pkg_name = "-"
    username = "-"
    if customer and customer.pppoe:
        username = customer.pppoe.username
        pkg_name = customer.pppoe.package.name if customer.pppoe.package else "-"
    elif invoice.invoice_type == "voucher":
        pkg_name = f"Voucher x{invoice.voucher_qty or 1}"

    rows = [
        ("No. Transaksi", payment.payment_number),
        ("No. Invoice", invoice.invoice_number),
        ("Nama Pelanggan", customer.name if customer else (invoice.buyer_name or "-")),
        ("Username", username),
        ("Paket Internet", pkg_name),
        ("Metode Pembayaran", payment.method.upper()),
        ("Tanggal Bayar", payment.paid_at.strftime("%d/%m/%Y %H:%M") if payment.paid_at else "-"),
        ("Admin / Kasir", admin_name),
        ("Nominal Dibayar", rupiah(payment.amount)),
        ("Status Invoice", invoice.status.upper()),
    ]
    for label, val in rows:
        c.setFont("Helvetica-Bold", 10)
        c.drawString(20 * mm, y, label)
        c.setFont("Helvetica", 10)
        c.drawString(68 * mm, y, f": {val}")
        y -= 7 * mm

    # Verification QR Code
    verify_payload = f"ARSNET|{payment.payment_number}|{invoice.invoice_number}|{int(payment.amount or 0)}|{payment.status}"
    qr = _qr_image_reader(verify_payload)
    c.drawImage(qr, w - 58 * mm, h - 98 * mm, width=35 * mm, height=35 * mm)
    c.setFont("Helvetica", 7)
    c.drawCentredString(w - 40.5 * mm, h - 102 * mm, "QR Verifikasi Kuitansi")

    y -= 6 * mm
    c.line(20 * mm, y, w - 20 * mm, y)
    y -= 8 * mm
    c.setFont("Helvetica-Oblique", 9)
    c.drawString(20 * mm, y, footer)

    c.showPage()
    c.save()
    return buf.getvalue()


def generate_vouchers_pdf(vouchers: Iterable[HotspotVoucher], company_name: str = "ARS NET") -> bytes:
    """Generate a grid of printable Hotspot voucher cards on A4 paper."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    w, h = A4

    cols, rows_per_page = 3, 6
    margin_x, margin_y = 12 * mm, 14 * mm
    gap_x, gap_y = 4 * mm, 4 * mm
    card_w = (w - 2 * margin_x - (cols - 1) * gap_x) / cols
    card_h = (h - 2 * margin_y - (rows_per_page - 1) * gap_y) / rows_per_page

    idx = 0
    for v in vouchers:
        pos = idx % (cols * rows_per_page)
        if idx > 0 and pos == 0:
            c.showPage()
        col = pos % cols
        row = pos // cols
        x = margin_x + col * (card_w + gap_x)
        y = h - margin_y - (row + 1) * card_h - row * gap_y

        c.roundRect(x, y, card_w, card_h, 3 * mm)
        c.setFont("Helvetica-Bold", 9)
        c.drawString(x + 3 * mm, y + card_h - 6 * mm, f"{company_name} HOTSPOT")
        c.setFont("Helvetica-Bold", 10)
        c.drawRightString(x + card_w - 3 * mm, y + card_h - 6 * mm, rupiah(v.price))

        c.line(x + 2 * mm, y + card_h - 9 * mm, x + card_w - 2 * mm, y + card_h - 9 * mm)

        pwd = voucher_service.reveal_password(v)
        c.setFont("Helvetica", 8)
        c.drawString(x + 3 * mm, y + card_h - 15 * mm, f"User : {v.username}")
        c.drawString(x + 3 * mm, y + card_h - 21 * mm, f"Pass : {pwd}")
        c.setFont("Helvetica", 7)
        dur = f"{v.duration_minutes} menit" if v.duration_minutes else "Unlimited"
        c.drawString(x + 3 * mm, y + 6 * mm, f"Profil: {v.hotspot_profile} | {dur}")
        c.drawString(x + 3 * mm, y + 2.5 * mm, f"Batch: {v.batch_code}")
        idx += 1

    if idx == 0:
        c.setFont("Helvetica", 12)
        c.drawString(20 * mm, h - 30 * mm, "Tidak ada voucher untuk dicetak.")

    c.showPage()
    c.save()
    return buf.getvalue()
