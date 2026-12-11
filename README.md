# Batch Image Studio

Ứng dụng web Python xử lý ảnh hàng loạt tốc độ cao qua mạng LAN / Docker (không dùng AI, chạy **100% offline** trên cổng **`8686`**).

- **Backend:** Python, Flask, Pillow, NumPy, Gunicorn
- **Frontend:** HTML5, Bootstrap 5 & Bootstrap Icons (offline trong `static/`), Vanilla JS + SSE

👉 Xem hướng dẫn cài đặt, chạy Docker, triển khai server công ty và cấu hình chi tiết tại **[GUIDE.md](GUIDE.md)**.

### Chạy nhanh với Docker
```bash
docker compose up -d --build
```
Mở trình duyệt tại: `http://127.0.0.1:8686`
