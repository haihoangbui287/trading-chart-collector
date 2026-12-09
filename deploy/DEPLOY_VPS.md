# Hướng dẫn chạy Web Dashboard Realtime & Telegram Bot (Local + VPS Miễn phí)

## 1. Tạo Telegram Bot miễn phí (2 phút)
1. Mở Telegram, tìm **@BotFather** -> nhắn `/newbot`.
2. Đặt tên Bot (VD: `Trading Desk 24/7`) và username kết thúc bằng `bot` (VD: `haihoang_trading_bot`).
3. Copy **Bot Token** (`123456789:ABC...`) dán vào `TELEGRAM_BOT_TOKEN` trong file `.env`.
4. Chạy server (bước 2 bên dưới), sau đó mở Bot vừa tạo trên Telegram và nhắn `/id` -> Bot sẽ trả về **Chat ID** của bạn.
5. Dán **Chat ID** đó vào `TELEGRAM_CHAT_ID` và `TELEGRAM_ALLOWED_CHAT_IDS` trong file `.env`, rồi khởi động lại server.

> **Mẹo dùng ngay với GitHub Actions:** Bạn cũng có thể thêm `TELEGRAM_BOT_TOKEN` và `TELEGRAM_CHAT_ID` vào *GitHub Repo -> Settings -> Secrets -> Actions* để GitHub Actions bắn cảnh báo SL/TP/Entry về Telegram ngay cả khi chưa dựng VPS.

### Các lệnh hỗ trợ trên Telegram
- `/tomtat` — Điểm hội tụ 10 mã (`BTC`, `ETH`, `SOL`, `BNB`, `NVDA`, `GOOGL`, `AVGO`, `MSFT`, `ANT`, `FPT`) + Vĩ mô + Fear & Greed.
- `/gia ANT` (hoặc `/gia BTC`, `/gia NVDA`, `/gia FPT`) — Giá live, trạng thái phiên 23/5, điểm đa khung, hỗ trợ/kháng cự, SL/TP gợi ý.
- `/khungngan` — Tín hiệu khung ngắn `15M–30M–1H`.
- `/lenh` — Lệnh đang mở/chờ khớp, PnL tạm tính, % cách SL và Portfolio Heat.
- `/id` — Xem Chat ID hiện tại.

---

## 2. Chạy thử ngay trên máy tính Windows này
```powershell
# 1. Tạo file .env từ mẫu (nếu chưa có) và điền TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID (tùy chọn)
copy .env.example .env

# 2. Khởi động Web Dashboard Realtime + Telegram Bot
python -m src.web.server
```
Mở trình duyệt tại: **http://127.0.0.1:8000**

---

## 3. Triển khai 24/7 lên VPS Miễn phí trọn đời

### Lựa chọn VPS miễn phí tốt nhất
1. **Oracle Cloud Always Free** (Khuyên dùng): Miễn phí vĩnh viễn máy ảo Ubuntu (ARM 4 OCPU / 24GB RAM hoặc AMD 1GB RAM).
2. **Google Cloud Free Tier**: Miễn phí vĩnh viễn 1 máy `e2-micro` (Ubuntu, vùng `us-west1` / `us-central1` / `us-east1`).

### Cách cài đặt bằng 1 lệnh trên VPS Ubuntu
SSH vào VPS rồi chạy:
```bash
git clone -b web-dashboard https://github.com/haihoangbui287/trading-chart-collector.git
cd trading-chart-collector
cp .env.example .env
nano .env   # Điền TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (và APPS_SCRIPT_WEBHOOK_URL nếu muốn nhập lệnh từ Sheet)
bash deploy/setup_vps.sh
```
Hoặc nếu VPS có sẵn Docker:
```bash
docker compose up -d --build
```

### Mở truy cập Web an toàn trên điện thoại (không cần mở cổng firewall thủ công)
Trên VPS, bạn có thể dùng **Cloudflare Tunnel miễn phí** (`cloudflared tunnel --url http://127.0.0.1:8000`) hoặc cài **Caddy** để tự động cấp HTTPS cho tên miền riêng. Nếu mở cổng 8000 trực tiếp, hãy mở TCP port `8000` trong Security List / Firewall của Oracle Cloud hoặc GCP.
