# TopTop Live Studio

Công cụ Web App chạy local giúp ghi (download) trực tiếp livestream từ **TikTok** và **Douyin** cho tới khi bạn nhấn **Dừng**, hỗ trợ quay nhiều phiên live song song và xuất file **MP4 an toàn** (không bị hỏng video khi dừng đột ngột).

## Tính năng chính
- **Hỗ trợ TikTok & Douyin Live**:
  - Nhận link đầy đủ (`https://www.tiktok.com/@username/live`, `https://live.douyin.com/123456`)
  - Nhận link rút gọn từ điện thoại (`https://vt.tiktok.com/...`, `https://vm.tiktok.com/...`, `https://v.douyin.com/...`)
  - Dán trực tiếp cả đoạn văn bản chia sẻ copy từ app TikTok / Douyin — tool tự trích xuất URL.
- **Quay nhiều live song song**: Mở nhiều phiên ghi cùng lúc, mỗi phiên hiển thị thời lượng, dung lượng, bitrate theo thời gian thực qua WebSocket và có nút **Dừng & Lưu MP4** riêng.
- **Xuất MP4 an toàn không hỏng file**:
  - Giai đoạn 1: Ghi trực tiếp luồng gốc (`-c copy`, không giảm chất lượng) vào tệp tạm `.part.ts` (MPEG-TS chịu lỗi, không mất dữ liệu dù mạng đứt hoặc dừng đột ngột).
  - Giai đoạn 2: Khi bạn nhấn **Dừng** (hoặc chủ phòng tắt live), FFmpeg tự động remux sang `.mp4` với `-movflags +faststart` để phát mượt trên mọi trình phát & trình duyệt.
- **Thư viện Video tích hợp**: Xem trực tiếp file MP4 ngay trên web, tải về, xóa, hoặc mở nhanh thư mục lưu bằng Windows Explorer.

## Cách chạy

### Cách 1: Nhấn đúp file `start.bat`
Mở thư mục `d:\toptop-tool` và chạy `start.bat`. Trình duyệt sẽ tự mở tại `http://127.0.0.1:8765`.

### Cách 2: Chạy từ PowerShell / Terminal
```powershell
.\.venv\Scripts\python.exe run.py
```
Tùy chọn cổng khác:
```powershell
.\.venv\Scripts\python.exe run.py --port 9000
```

## Lưu ý khi quay TikTok / Douyin
- Nếu một số phòng live Douyin hoặc TikTok giới hạn khu vực / yêu cầu đăng nhập, bạn có thể nhấn nút **Cài đặt** ở góc trên bên phải để dán chuỗi Cookie từ trình duyệt của bạn (hoặc dán ở mục *Tùy chọn nâng cao* cho riêng 1 phiên).
- File video sau khi dừng sẽ lưu tại thư mục `recordings/` (có thể đổi trong **Cài đặt**).
