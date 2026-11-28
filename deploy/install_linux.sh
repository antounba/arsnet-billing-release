#!/usr/bin/env bash
# ARS NET Smart Billing - Installer for Ubuntu / Debian / Armbian / Proxmox LXC
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/arsnet_billing}"
APP_USER="${APP_USER:-arsnet}"

echo "[1/6] Memasang dependensi sistem..."
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip nginx sqlite3

echo "[2/6] Membuat user & direktori aplikasi..."
id -u "$APP_USER" &>/dev/null || sudo useradd --system --create-home --shell /bin/bash "$APP_USER"
sudo mkdir -p "$APP_DIR"
sudo rsync -a --exclude '.venv' --exclude 'data/*.db*' --exclude '.env' ./ "$APP_DIR/"
sudo chown -R "$APP_USER:$APP_USER" "$APP_DIR"

echo "[3/6] Menyiapkan Python virtual environment..."
sudo -u "$APP_USER" python3 -m venv "$APP_DIR/.venv"
sudo -u "$APP_USER" "$APP_DIR/.venv/bin/pip" install --upgrade pip
sudo -u "$APP_USER" "$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt"

echo "[4/6] Inisialisasi .env & database SQLite..."
if [ ! -f "$APP_DIR/.env" ]; then
  sudo -u "$APP_USER" bash -c "cd $APP_DIR && .venv/bin/python -m app.cli init-env"
fi
sudo -u "$APP_USER" bash -c "cd $APP_DIR && .venv/bin/python -m app.cli init-db"

echo "[5/6] Memasang systemd service..."
sudo cp "$APP_DIR/deploy/arsnet-billing.service" /etc/systemd/system/arsnet-billing.service
sudo systemctl daemon-reload
sudo systemctl enable --now arsnet-billing

echo "[6/6] Selesai!"
echo "Buat akun superadmin: cd $APP_DIR && sudo -u $APP_USER .venv/bin/python -m app.cli create-admin"
echo "Salin konfigurasi Nginx: sudo cp $APP_DIR/deploy/nginx-arsnet.conf /etc/nginx/sites-available/arsnet && sudo ln -sf /etc/nginx/sites-available/arsnet /etc/nginx/sites-enabled/ && sudo nginx -t && sudo systemctl reload nginx"
