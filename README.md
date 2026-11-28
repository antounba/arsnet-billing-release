# ARS NET Smart Billing

Aplikasi manajemen RT/RW Net berbasis **Python (FastAPI + SQLAlchemy + SQLite)** dan frontend ringan (**Tailwind CSS + HTMX + Alpine.js + Lucide Icons**).

## Status Implementasi (Lengkap Tahap 1 – 7)

- [x] **Tahap 1**: Setup project, database SQLite (WAL, foreign keys, migrasi aman), autentikasi (Argon2 + CSRF + RBAC + rate limit), dashboard real-time, CRUD Paket Internet, CRUD Pelanggan PPPoE (password terenkripsi).
- [x] **Tahap 2**: Multi-router MikroTik (`librouteros` + mode simulasi `sim://`), monitoring resource/interface/PPP/Hotspot Active, sinkronisasi PPPoE & job queue, Hotspot Voucher (batch generate, CSV, sync), Hotspot IP Binding (deteksi MAC duplikat & konfirmasi bypass).
- [x] **Tahap 3**: Invoice, pembayaran manual, auto billing bulanan (APScheduler), auto suspend (grace period, disable PPP secret tanpa menghapus) & auto reactivate saat lunas.
- [x] **Tahap 4**: Payment Gateway QRIS (Midtrans & Xendit adapter + simulasi), webhook signature & nominal validation + idempotency (`payment_events`), Auto Voucher QRIS.
- [x] **Tahap 5**: WhatsApp Gateway (Fonnte API + simulasi), template editor, jadwal reminder H-7/H-3/H-1/H+1/H+3, broadcast gangguan/maintenance, notification queue non-blocking.
- [x] **Tahap 6**: Telegram Bot (admin & pelanggan berbasis whitelist Telegram User ID), AI Agent dengan strict function whitelist, approval admin untuk perintah berisiko, dan audit log AI.
- [x] **Tahap 7**: Print thermal 58mm/80mm & ESC/POS jaringan, PDF kuitansi & voucher (ReportLab + QR verifikasi), Backup & Restore SQLite (`sqlite3.backup()` + `PRAGMA integrity_check`), Audit Log UI, Settings & RBAC Users, systemd + Nginx + installer Linux.

## Menjalankan Aplikasi

### Linux (Ubuntu / Debian / Armbian / Proxmox LXC)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

python -m app.cli init-env
python -m app.cli init-db
python -m app.cli create-admin

uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Atau jalankan installer otomatis: `bash deploy/install_linux.sh`

### Windows (PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

python -m app.cli init-env
python -m app.cli init-db
python -m app.cli create-admin

uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## Dokumentasi

- Panduan lengkap MikroTik, Fonnte, Telegram Bot, AI Agent, QRIS, Printer, dan Backup/Restore: [docs/INTEGRATIONS.md](docs/INTEGRATIONS.md)
- Konfigurasi deployment: `deploy/install_linux.sh`, `deploy/arsnet-billing.service`, `deploy/nginx-arsnet.conf`, `deploy/run.sh`, `deploy/run.ps1`

## Menjalankan Test Suite

```bash
pytest -v
```
