# Dokumentasi Integrasi & Operasional ARS NET Smart Billing

## 1. Konfigurasi MikroTik RouterOS API

Demi keamanan, **JANGAN mengekspos port API (8728/8729) ke internet publik**. Gunakan jaringan manajemen lokal, WireGuard, atau VPN privat.

1. Buat grup khusus hak akses minimum di MikroTik:
   ```rsc
   /user group add name=arsnet-api policy=api,read,write,test,!ftp,!telnet,!ssh,!reboot,!winbox,!password,!web,!sniff,!sensitive,!romon
   /user add name=arsnet-bot group=arsnet-api password="GANTI_PASSWORD_KUAT" address=10.10.0.0/24
   ```
2. Aktifkan layanan `api` (8728) atau `api-ssl` (8729, disarankan) dan batasi `address` ke IP server billing:
   ```rsc
   /ip service set api address=10.10.0.10/32 disabled=no
   ```
3. Tambahkan router melalui menu **Router MikroTik → Tambah Router**. Password akan dienkripsi dengan `APP_ENCRYPTION_KEY`.
4. **Mode Simulasi**: Gunakan host dengan prefix `sim://` (contoh `sim://router-utama`) untuk menguji fitur tanpa perangkat MikroTik nyata.
5. **Keamanan Hotspot Binding**: Tipe default adalah `regular` (tetap login). Tipe `bypassed` mewajibkan konfirmasi risiko keamanan eksplisit di form karena rentan MAC spoofing.

---

## 2. Konfigurasi WhatsApp Gateway (Fonnte)

1. Daftar akun di Fonnte dan hubungkan perangkat WhatsApp Anda.
2. Salin API Token ke `.env`:
   ```env
   FONNTE_TOKEN=token_fonnte_anda
   ```
3. Atur jadwal reminder (`-7,-3,-1,1,3`), jam pengiriman, dan edit template pesan di menu **WhatsApp Fonnte**.
4. Semua pengiriman masuk ke `notification_jobs` (non-blocking) sehingga tidak menghambat proses pembayaran. Jika `FONNTE_TOKEN` kosong, sistem berjalan dalam **Mode Simulasi** secara transparan.

---

## 3. Konfigurasi Telegram Bot & AI Agent

1. Buat bot baru melalui `@BotFather` dan dapatkan `TELEGRAM_BOT_TOKEN`.
2. Isi `.env`:
   ```env
   TELEGRAM_BOT_TOKEN=123456:ABC...
   TELEGRAM_WEBHOOK_SECRET=secret_acak_panjang
   # Opsional: LLM API OpenAI-compatible (jika kosong, otomatis pakai parser rule-based aman)
   LLM_API_BASE=https://api.openai.com/v1
   LLM_API_KEY=sk-...
   LLM_MODEL=gpt-4o-mini
   ```
3. Set webhook Telegram ke `https://domain-anda.com/api/webhooks/telegram` dengan `secret_token` sesuai `TELEGRAM_WEBHOOK_SECRET`.
4. Daftarkan **Telegram User ID** admin dan pelanggan di menu **Telegram & AI Agent**. User ID yang tidak terdaftar akan ditolak otomatis.
5. **Keamanan AI Agent**: AI hanya boleh memanggil fungsi dari whitelist (tidak pernah menjalankan SQL/shell bebas). Perintah berisiko (`suspend_customer`, `mass_suspend`, `delete_customer`, `delete_voucher`) wajib disetujui admin via dashboard atau `/approve <id>`.

---

## 4. Konfigurasi Payment Gateway QRIS (Midtrans / Xendit)

### Midtrans
- Isi `MIDTRANS_SERVER_KEY` dan `MIDTRANS_IS_PRODUCTION` (`false` untuk Sandbox, `true` untuk Produksi).
- Set Payment Notification URL di Dashboard Midtrans ke:
  `https://domain-anda.com/api/webhooks/payment/midtrans`

### Xendit
- Isi `XENDIT_SECRET_KEY` dan `XENDIT_CALLBACK_TOKEN`.
- Set QRIS Callback URL di Dashboard Xendit ke:
  `https://domain-anda.com/api/webhooks/payment/xendit`

Semua webhook memverifikasi **signature/token**, **nominal**, dan menggunakan **idempotency** (`payment_events`) agar pembayaran maupun auto-voucher tidak pernah diproses dua kali.

---

## 5. Konfigurasi Printer (Thermal 58/80mm & A4 PDF)

- **Printer USB Client**: Gunakan tombol **Thermal 58mm / 80mm** atau **Download PDF** di halaman detail invoice/voucher. Browser client mencetak langsung ke printer USB lokal (server tidak mengasumsikan akses langsung ke USB client).
- **Printer Jaringan (TCP/IP ESC/POS)**: Isi `IP Printer Jaringan` dan `Port` (default `9100`) di menu **Pengaturan**.

---

## 6. Backup & Restore SQLite

- Backup otomatis berjalan harian via APScheduler (02:30) dan backup manual tersedia di menu **Backup & Restore**.
- Menggunakan `sqlite3.Connection.backup()` yang konsisten saat WAL aktif, diikuti validasi `PRAGMA integrity_check` dan retensi otomatis (`BACKUP_RETENTION_DAYS`).
- Sebelum restore, sistem otomatis membuat snapshot `pre_restore_*.db`.
- **PENTING**: Selalu simpan salinan `APP_ENCRYPTION_KEY` dari `.env` di tempat aman. Tanpa key tersebut, password terenkripsi tidak dapat didekripsi setelah restore di server baru.
