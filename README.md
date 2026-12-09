# Hệ thống Thu thập Dữ liệu Đồ thị Giao dịch 24/24 lên Google Sheets

Hệ thống tự động thu thập dữ liệu nến **OHLCV đa khung (`15M`, `30M`, `1H`, `4H`, `1D`, `1W`, `1M`)**, tính toán **chỉ báo kỹ thuật chuẩn TradingView** và đẩy lên Google Sheet **[Theo dõi hiệu suất giao dịch Crypto & NVDA](https://docs.google.com/spreadsheets/d/1NJA45NXmJNivzWEpvs2mCLcVQkVEwDAaRSeZM7nXhe0/edit)** thông qua **GitHub Actions** (chạy 24/7 trên đám mây, không cần bật máy tính).

---

## 1. Dữ liệu được thu thập & cập nhật

### Tài sản theo dõi (`config/assets.json`)
- **Crypto (24/7):** `BTC`, `ETH`, `SOL`, `BNB`
  - Nguồn OHLCV dự phòng nhiều lớp (tối ưu chạy từ server Mỹ của GitHub Actions): `Binance Vision (data-api.binance.vision)` -> `Binance Spot` -> `OKX` -> `Yahoo Finance`.
  - Phái sinh Perpetual: `Funding Rate (8h & Năm)`, `Mark/Index Basis`, `Open Interest`, `Long/Short Ratio`, `Taker Buy/Sell Ratio` (`Binance Futures` -> `OKX Swap`).
  - Tâm lý thị trường: `Crypto Fear & Greed Index` (`Alternative.me`), `BTC Dominance`, `ETH Dominance`, `Total Market Cap` (`CoinGecko`).
- **Cổ phiếu Mỹ (giao dịch 23/5 gồm Overnight 09:00–16:00 + Pre/Regular/After-hours):** `NVDA`, `GOOGL`, `AVGO`, `MSFT`, `ANT`, `AMD`, `MU`, `PLTR`, `TSLA`, `META`, `AMZN` (`Yahoo Finance v8` kết hợp `Nasdaq 23/5`, tự động tổng hợp khung `4H` từ `1H` và `fulldayPrice` live).
- **Cổ phiếu Việt Nam:** `FPT` (HOSE — `DNSE` -> `VNDirect` -> `Yahoo Finance FPT.VN`).
- **Vĩ mô & Chỉ số tham chiếu:** `DXY`, `US10Y (^TNX)`, `NASDAQ (^IXIC)`, `SP500 (^GSPC)`, `VIX (^VIX)`, `VNINDEX`.

### 5 Tab dữ liệu được tạo tự động (KHÔNG ghi đè các tab nhật ký thủ công của bạn)
1. **`Tom tat Gemini`**: Bảng tổng hợp 1 màn hình cho Gemini — điểm hội tụ đa khung (`1M 20% + 1W 30% + 1D 30% + 4H 20%`), xếp hạng 5 bậc, tín hiệu trigger `1H`, RSI/EMA/ATR `4H`, hỗ trợ/kháng cự gần, gợi ý vốn theo rủi ro `$100`, tự động đối chiếu các lệnh `"Đang mở"` / `"Chờ khớp"` từ `Nhat ky Lenh`, **và Section 3 Tổng hợp Kết quả Giao dịch (Win Rate, Profit Factor, Lãi/Lỗ ròng theo mã & lịch sử đóng gần nhất)**.
2. **`Khung ngan 15p-30p-1H`**: Bảng chuyên biệt cho giao dịch intraday/scalping khung ngắn — điểm hội tụ `15M (30%) + 30M (30%) + 1H (40%)`, ngữ cảnh `4H`, RSI/EMA20/MACD từng khung, ATR `15M/1H`, hỗ trợ/kháng cự `S1/R1 (1H)` & `Swing High/Low 15M`, sizing theo rủi ro mẫu `$50/lệnh` và `TP1 (1.5R) / TP2 (2.5R)` (cập nhật giá live mỗi 1 phút).
3. **`Du lieu Do thi`**: Toàn bộ thông số kỹ thuật từng `(Tài sản, Khung TG)` — đầy đủ từ `15M`, `30M`, `1H` đến `1M` (`EMA 7/20/50/200`, `RSI(14)`, `StochRSI`, `MACD`, `Bollinger Bands`, `ATR(14)`, `ADX(14)`, `Pivot/R1/S1/R2/S2`, `Swing High/Low 20`, `Volume Ratio`, mẫu hình nến).
4. **`Nen Lich su`**: Chuỗi nến OHLCV + `EMA20` + `EMA50` + `RSI(14)` + `Vol Ratio` của **24 nến `15M`**, **20 nến `30M`**, **24 nến `1H`**, **18 nến `4H`**, **15 nến `1D`** gần nhất cho mỗi tài sản (và `15M/1H/1D` cho vĩ mô) để Gemini đọc trực tiếp hình thái đồ thị.
5. **`Vi mo & Derivatives`**: Fear & Greed, BTC.D, Funding Rate, Open Interest, Long/Short, Taker Buy/Sell và bảng chỉ số vĩ mô.

> [!NOTE]
> Mặc định `SYNC_MATRIX_PRICES=false` để giữ nguyên toàn bộ tab `Tong quan Hieu suat`, `Nhat ky Lenh` và `Ma tran & Phan bien` của bạn. Nếu muốn cập nhật thêm cột giá hiện tại (`B6:B15`) trong `Ma tran & Phan bien`, bật `SYNC_MATRIX_PRICES=true` trong GitHub Variables hoặc khi chạy thủ công.

---

## 2. Hướng dẫn cài đặt chạy 24/24 trên GitHub (Miễn phí)

Hệ thống hỗ trợ **2 cách kết nối** vào Google Sheet (ưu tiên **Cách 1** vì cực nhanh, không cần Google Cloud Console):

### Cách 1: Google Apps Script Webhook *(Khuyên dùng — 1 phút, không cần Google Cloud Console)*
1. Mở Google Sheet **[Theo dõi hiệu suất giao dịch Crypto & NVDA](https://docs.google.com/spreadsheets/d/1NJA45NXmJNivzWEpvs2mCLcVQkVEwDAaRSeZM7nXhe0/edit)** -> chọn **Tiện ích mở rộng (Extensions) -> Apps Script**.
2. Dán toàn bộ nội dung file [`apps_script/Code.gs`](apps_script/Code.gs) vào trình soạn thảo Apps Script (thay dòng `"REPLACE_WITH_YOUR_APPS_SCRIPT_SECRET"` bằng một chuỗi mật khẩu bí mật của bạn, hoặc đặt trong *Project Settings -> Script Properties -> `WEBHOOK_SECRET`*).
3. Bấm **Deploy (Triển khai) -> New deployment (Tùy chọn triển khai mới)**:
   - Type: **Web app**
   - Execute as: **Me**
   - Who has access: **Anyone** *(đã được bảo vệ bằng `APPS_SCRIPT_SECRET` trong body JSON)*
4. Bấm **Deploy** -> cấp quyền cho Google Sheet -> copy **Web app URL** (`https://script.google.com/macros/s/.../exec`).
5. Trên GitHub Repository (`Settings -> Secrets and variables -> Actions`), thêm 2 Secrets:
   - `APPS_SCRIPT_WEBHOOK_URL`: dán Web app URL vừa copy.
   - `APPS_SCRIPT_SECRET`: chuỗi mật khẩu trùng khớp với trong `Code.gs`.
6. *(Tùy chọn - Giá nhảy liên tục mỗi 1 phút trong Google Sheet)*: Trong trình soạn thảo Apps Script, chọn hàm **`setupLivePriceTrigger`** ở thanh công cụ phía trên và bấm **Run (Chạy)** 1 lần duy nhất -> Google Sheet sẽ tự cập nhật giá live và PnL các lệnh đang mở **mỗi 60 giây** 24/7, song song với GitHub Actions cập nhật toàn bộ đồ thị & chỉ báo kỹ thuật **mỗi 15 phút**.

### Cách 2: Google Service Account JSON *(Tùy chọn nâng cao qua Google Cloud Console)*
1. Truy cập [Google Cloud Console](https://console.cloud.google.com/) -> tạo Project -> bật **Google Sheets API**.
2. Vào **IAM & Admin -> Service Accounts** -> tạo Service Account -> tải **JSON Key** -> chia sẻ Google Sheet (quyền **Editor**) cho `client_email` trong file JSON.
3. Trên GitHub Repository (`Settings -> Secrets and variables -> Actions`), thêm `GOOGLE_SERVICE_ACCOUNT_JSON` (toàn bộ nội dung JSON) và `SPREADSHEET_ID` (`1NJA45NXmJNivzWEpvs2mCLcVQkVEwDAaRSeZM7nXhe0`).

> **Quan trọng:** Tuyệt đối **KHÔNG** commit file `service_account.json`, `.env`, hay chuỗi `WEBHOOK_SECRET` thật lên GitHub (nếu dùng repo Public).

### Bước 3: Kích hoạt GitHub Actions 24/24
1. Vào tab **Actions** trên GitHub Repository -> bật workflow nếu GitHub hỏi.
2. Chọn workflow **24/7 Market Chart Collector to Google Sheets** -> bấm **Run workflow** để chạy thử lần đầu ngay lập tức.
3. Từ đó trở đi, hệ thống sẽ tự động chạy mỗi giờ (`cron: "5 * * * *"` — phút thứ 05 UTC hàng giờ, 24/7) để cập nhật dữ liệu mới nhất trước khi bạn hỏi Gemini.

---

## 3. Chạy thử trên máy cá nhân (Local)

```bash
# 1. Cài đặt thư viện
pip install -r requirements.txt

# 2. Chạy thử không ghi lên Sheet (kiểm tra dữ liệu thực tế & xuất output/latest_snapshot.json)
python -m src.main --dry-run

# 3. Nếu muốn ghi trực tiếp lên Google Sheet từ máy cá nhân:
# Đặt file service_account.json vào thư mục gốc dự án rồi chạy:
python -m src.main --init-format

# 4. Chế độ chạy liên tục 24/7 trên máy/VPS (mỗi 60 phút):
python -m src.main --loop --interval-minutes 60
```

---

## 4. Web Dashboard Realtime & Telegram Bot (Chạy Local hoặc VPS Miễn phí)

Hệ thống tích hợp sẵn **Web Dashboard Realtime** (Binance WebSocket nhảy giá từng giây cho Crypto + SSE cập nhật 10s cho cổ phiếu Mỹ 23/5 & FPT + biểu đồ nến Canvas + quản lý lệnh SQLite) và **Telegram Bot 2 chiều** (cảnh báo sát SL/TP/Entry tức thời + lệnh `/tomtat`, `/gia ANT`, `/khungngan`, `/lenh`).

```bash
# Chạy Web Dashboard + Telegram Bot ngay trên máy:
python -m src.web.server
# Mở trình duyệt: http://127.0.0.1:8000
```

Xem hướng dẫn tạo Bot Telegram và triển khai miễn phí 24/7 lên **Oracle Cloud Always Free / Google Cloud Free Tier** tại [`deploy/DEPLOY_VPS.md`](deploy/DEPLOY_VPS.md).

---

## 5. Tùy chỉnh thêm/bớt mã giao dịch

Mở file [`config/assets.json`](config/assets.json) để thêm coin (Crypto), cổ phiếu Mỹ (`us_stock`), hoặc cổ phiếu Việt Nam (`vn_stock`), sau đó push lên GitHub — lần chạy tiếp theo sẽ tự cập nhật mã mới vào bảng.

Xem thêm bộ câu lệnh gợi ý cho Gemini tại [`GEMINI_PROMPT.md`](GEMINI_PROMPT.md).
