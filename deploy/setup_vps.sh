#!/usr/bin/env bash
# Script cài đặt nhanh Web Dashboard + Telegram Bot 24/7 trên VPS Ubuntu/Debian miễn phí
# (Oracle Cloud Always Free / Google Cloud e2-micro Free Tier)
set -euo pipefail

APP_DIR="${APP_DIR:-$HOME/trading-chart-collector}"
REPO_URL="${REPO_URL:-https://github.com/haihoangbui287/trading-chart-collector.git}"
BRANCH="${BRANCH:-web-dashboard}"
SERVICE_NAME="trading-desk"

echo "=== 1. Tạo swap 2GB nếu RAM thấp (E2.1.Micro 1GB) & cài đặt Python3, venv, git ==="
if [ "$(swapon --show | wc -l)" -eq 0 ] && [ ! -f /swapfile ]; then
  sudo fallocate -l 2G /swapfile || sudo dd if=/dev/zero of=/swapfile bs=1M count=2048
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile
  sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip git

echo "=== 2. Tải hoặc cập nhật mã nguồn tại $APP_DIR (nhánh $BRANCH) ==="
if [ -d "$APP_DIR/.git" ]; then
  git -C "$APP_DIR" fetch origin "$BRANCH"
  git -C "$APP_DIR" checkout "$BRANCH"
  git -C "$APP_DIR" pull --ff-only origin "$BRANCH"
else
  git clone -b "$BRANCH" "$REPO_URL" "$APP_DIR"
fi

echo "=== 3. Tạo virtualenv và cài thư viện ==="
cd "$APP_DIR"
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

if [ ! -f "$APP_DIR/.env" ]; then
  cp "$APP_DIR/.env.example" "$APP_DIR/.env"
  echo "Đã tạo $APP_DIR/.env từ mẫu — hãy điền TELEGRAM_BOT_TOKEN và TELEGRAM_CHAT_ID."
fi

echo "=== 4. Cài đặt systemd service chạy nền 24/7 ==="
sudo tee "/etc/systemd/system/${SERVICE_NAME}.service" >/dev/null <<EOF
[Unit]
Description=Trading Desk 24/7 Realtime Web & Telegram Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$USER
WorkingDirectory=$APP_DIR
EnvironmentFile=$APP_DIR/.env
ExecStart=$APP_DIR/.venv/bin/python -m src.web.server
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable "${SERVICE_NAME}"
sudo systemctl restart "${SERVICE_NAME}"
sudo systemctl status "${SERVICE_NAME}" --no-pager

echo "=== 5. Mở cổng TCP 8000 trên firewall nội bộ (Oracle Cloud Ubuntu iptables/ufw) ==="
if command -v iptables >/dev/null 2>&1; then
  if ! sudo iptables -C INPUT -m state --state NEW -p tcp --dport 8000 -j ACCEPT 2>/dev/null; then
    sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 8000 -j ACCEPT 2>/dev/null || \
      sudo iptables -A INPUT -m state --state NEW -p tcp --dport 8000 -j ACCEPT 2>/dev/null || true
    if command -v netfilter-persistent >/dev/null 2>&1; then
      sudo netfilter-persistent save || true
    fi
  fi
fi
if command -v ufw >/dev/null 2>&1 && sudo ufw status | grep -q "Status: active"; then
  sudo ufw allow 8000/tcp || true
fi

echo ""
echo "✅ Hoàn tất! Web đang chạy tại cổng 8000 (http://<IP-VPS>:8000)."
echo "   Xem log trực tiếp: journalctl -u ${SERVICE_NAME} -f"
