# Bộ Prompt Hàng Giờ cho Gemini (Đọc Dữ liệu Đồ thị từ Google Sheet)

Sau khi GitHub Actions cập nhật dữ liệu đồ thị lên Google Sheet, bạn có thể dùng một trong các prompt mẫu dưới đây khi trò chuyện với Gemini (kèm link Google Sheet hoặc xuất dữ liệu từ 5 tab dữ liệu tự động).

---

## Prompt 1: Cập nhật Thị trường & Khuyến nghị Hàng Giờ (Nhanh - Đầy đủ)

```text
Hãy đọc dữ liệu mới nhất từ Google Sheet "Theo dõi hiệu suất giao dịch Crypto & NVDA" tại 5 tab dữ liệu tự động:
1. Tab `Tom tat Gemini`: Xem ma trận điểm hội tụ (1M/1W/1D/4H), tín hiệu 1H Trigger, hỗ trợ/kháng cự gần, gợi ý quy mô vốn ($100 risk), trạng thái các lệnh đang mở / chờ khớp và Section 3 Tổng hợp Kết quả Giao dịch.
2. Tab `Khung ngan 15p-30p-1H`: Xem bảng riêng cho giao dịch khung ngắn (15M 30% + 30M 30% + 1H 40%), RSI/EMA20/MACD từng khung ngắn, ATR 15M/1H, S1/R1 (1H), Swing High/Low 15M và sizing theo rủi ro $50/lệnh.
3. Tab `Du lieu Do thi`: Xem chi tiết EMA(7, 20, 50, 200), RSI(14), StochRSI, MACD, Bollinger Bands, ATR(14), ADX(14), Pivot/R1/S1/R2/S2, `TRAMA(99)` (lọc sideway/xu hướng) và `S/R Breaks (LuxAlgo)` (cản Pivot + Volume Oscillator lọc fakeout) cho đủ các khung `15M`, `30M`, `1H`, `4H`, `1D`, `1W`, `1M`.
4. Tab `Nen Lich su`: Xem chuỗi nến OHLCV 24 nến `15M`, 20 nến `30M`, 24 nến `1H`, 18 nến `4H` và 15 nến `1D` gần nhất để đánh giá cấu trúc đỉnh/đáy, breakout/retest hoặc rút râu giả (fakeout).
5. Tab `Vi mo & Derivatives`: Xem DXY, US10Y, NASDAQ, VNINDEX (kèm khung 15M/1H/1D), Funding Rate, Open Interest, Long/Short Ratio và Fear & Greed Index.

Dựa trên khung phân tích TradingAgents (4 góc nhìn: Kỹ thuật Đa khung, Cơ bản/Phái sinh, Vĩ mô, Phản biện Bull/Bear) và quản trị rủi ro cố định $100/lệnh:
- Đánh giá biến động giờ vừa qua và xác nhận nến 1H/4H ĐÃ ĐÓNG (tránh fomo nến đang chạy).
- Kiểm tra các lệnh "Đang mở" và "Chờ khớp" trong `Nhat ky Lenh`: có cảnh báo vô hiệu hóa sớm, dời SL hòa vốn, hay cần hủy lệnh chờ không?
- Nếu xuất hiện thiết lập mới đạt tỷ lệ R:R >= 2.0 (hoặc mục tiêu 10%-20% Swing), ghi rõ: Entry, SL, TP1 (50% - BE), TP2, Vốn vào ($100 / %SL), Luận điểm Bull/Bear và Tín hiệu vô hiệu hóa sớm. Nếu chưa đạt điều kiện, khuyến nghị ĐỨNG NGOÀI / CHỜ ĐỢI.
```

---

## Prompt 2: Soi Riêng Một Mã Coin / Cổ phiếu (Ví dụ: BTC, SOL, NVDA, FPT)

```text
Dựa vào dữ liệu nến lịch sử và chỉ báo mới nhất trong 5 tab (`Tom tat Gemini`, `Khung ngan 15p-30p-1H`, `Du lieu Do thi`, `Nen Lich su`, `Vi mo & Derivatives`), hãy phân tích chuyên sâu mã [BTC / SOL / NVDA / FPT]:
1. Cấu trúc đa khung 1M -> 1W -> 1D -> 4H -> 1H -> 30M -> 15M (xu hướng chính, EMA20/50/200, RSI, MACD, BB squeeze/expansion, Vol Ratio).
2. Phân tích chuỗi 24 nến 15M, 20 nến 30M, 24 nến 1H và 18 nến 4H gần nhất: giá đang tích lũy, breakout hay retest kháng cự/hỗ trợ?
3. Đối chiếu với vĩ mô (DXY, US10Y, NASDAQ) và phái sinh (Funding Rate, OI, Long/Short).
4. Đưa ra kịch bản Long/Short/Đứng ngoài cụ thể với Entry, SL, TP1, TP2, khối lượng theo rủi ro cố định $100 (khung 4H/1D) hoặc $50 (khung 15p-30p-1H) và điều kiện hủy kèo sớm.
```

---

## Prompt 3: Tìm Kèo Giao Dịch Khung Ngắn (15M - 30M - 1H Scalping / Intraday)

```text
Hãy đọc tab `Khung ngan 15p-30p-1H` kết hợp chuỗi 24 nến `15M` và 20 nến `30M` trong `Nen Lich su` + bối cảnh `4H` từ `Tom tat Gemini`:
1. Kiểm tra các mã có `Điểm Khung ngắn` >= +4 hoặc <= -4, đồng thuận giữa `15M`, `30M`, `1H` (tránh vào ngược hẳn xu hướng `4H` trừ khi có phân kỳ RSI/rút râu rõ tại S1/R1).
2. Đối chiếu Funding Rate, Open Interest và Lịch sử đóng gần nhất ở Section 3 của `Tom tat Gemini` để tránh bẫy Short Squeeze / Long Squeeze.
3. Đề xuất tối đa 1-2 kèo khung ngắn R:R >= 1.5 - 2.5 với Risk cố định $50/lệnh (Entry Limit/Stop-Limit, SL theo ATR 15M hoặc Swing High/Low 15M, TP1 1.5R dời BE, TP2 2.5R) hoặc báo ĐỨNG NGOÀI nếu biên độ đang nhiễu.
```
