# Hướng dẫn cài đặt & sử dụng — Batch Image Studio

Ứng dụng web xử lý ảnh hàng loạt tốc độ cao (không dùng AI), đóng gói sẵn **100% offline** bằng Docker, chạy trên cổng **`8686`**, phù hợp để triển khai trên server công ty cho nhiều nhân viên truy cập cùng lúc qua mạng LAN.

---

## 1. Tính năng chính
- **Chọn ảnh linh hoạt trên chính máy người dùng:**
  - Kéo thả / chọn nhiều ảnh cùng lúc (hỗ trợ 200–500+ ảnh/lượt).
  - Chọn **cả thư mục ảnh** trực tiếp từ máy tính (`webkitdirectory`), tự lọc `.jpg, .jpeg, .png, .webp, .bmp` kèm tùy chọn thư mục con.
- **Resize & Chuyển đổi định dạng chất lượng cao:**
  - Tự động xoay đúng chiều EXIF (`exif_transpose`), giữ nguyên **ICC Color Profile** và **DPI** gốc.
  - Resize giữ/không giữ tỷ lệ với `LANCZOS`.
  - Hỗ trợ `PNG` (Lossless 100%), `WEBP` (tùy chọn `Lossless` hoặc chỉnh `Quality 60–100`), `JPEG` (mặc định `Quality 95`, `4:4:4 Full Chroma`, tự động tắt tách nền và fill nền trắng cho ảnh có kênh alpha).
  - Tùy chọn **Tăng độ nét (`Unsharp Mask` chỉ trên kênh RGB)** và **Tối ưu ánh sáng & màu sắc nhẹ (`Auto-Enhance`)**.
- **Tách nền trắng & Làm mượt viền (Không AI):**
  - **Global (Nhanh nhất):** Lọc pixel trắng bằng NumPy, có bảo vệ màu pastel sáng.
  - **Edge (Giữ chi tiết trắng bên trong):** Flood-fill từ các góc và cạnh ngoài vào.
  - **Làm mượt viền:** Anti-aliasing + khử viền trắng (white halo).
  - **Xem trước tách nền** trên 6 nền màu khác màu trắng (Caro tối, Caro sáng, Đen, Xanh lá Chroma, Xanh dương, Hồng đậm) + soi phóng to.
- **Đóng gói ZIP & kiểm tra kết quả trực tiếp:**
  - Xử lý đa luồng (`ThreadPoolExecutor`), đóng gói `ZIP_STORED` chống tràn RAM, tự tránh trùng tên (`_1`, `_2`), log tiến trình thời gian thực qua **SSE**.
  - **Xem kiểm tra toàn bộ ảnh trong file ZIP** trên nền màu trước khi tải về, tự động tải / lưu thẳng vào thư mục trên máy tính người dùng.

---

## 2. Chạy nhanh bằng Docker (Khuyên dùng)

### Yêu cầu
- Đã cài **Docker Desktop** (Windows/macOS) hoặc **Docker Engine + Docker Compose** (Linux server).

### Khởi chạy
```bash
git clone https://github.com/Dev-Dolphin/tool-custom-image.git
cd tool-custom-image
docker compose up -d --build
```

### Truy cập ứng dụng
- **Trên chính máy chạy Docker:** `http://127.0.0.1:8686`
- **Trên máy khác / điện thoại cùng mạng LAN công ty:** `http://<IP-máy-chủ>:8686`
- **Kiểm tra trạng thái sức khỏe (Healthcheck):** `http://127.0.0.1:8686/health`

### Các lệnh Docker hay dùng
```bash
# Xem container đang chạy
docker compose ps

# Xem log realtime
docker compose logs -f

# Cập nhật lại sau khi sửa code
docker compose up -d --build

# Dừng và gỡ container
docker compose down
```

---

## 3. Triển khai lên Server công ty (Offline / Không cần Docker Hub)

Nếu server công ty bị chặn Internet hoặc không muốn đẩy image lên Docker Hub:

### Bước 1: Build & xuất file `.tar` trên máy của bạn
```bash
docker build -t batch-image-studio:latest .
docker save -o batch-image-studio.tar batch-image-studio:latest
```

### Bước 2: Copy file `batch-image-studio.tar` sang server công ty và chạy
```bash
docker load -i batch-image-studio.tar
docker run -d \
  --name batch-image-studio \
  -p 8686:8686 \
  --restart unless-stopped \
  batch-image-studio:latest
```

> **Lưu ý:** Toàn bộ giao diện Bootstrap 5 & Bootstrap Icons đã được nhúng sẵn trong thư mục `static/`, ứng dụng chạy **100% offline** không cần Internet.

---

## 4. Tùy chỉnh biến môi trường (trong `docker-compose.yml`)

| Biến môi trường | Mặc định | Ý nghĩa |
|---|---|---|
| `PORT` | `8686` | Cổng lắng nghe bên trong container |
| `MAX_WORKERS` | `min(CPU, 8)` | Số luồng CPU xử lý ảnh song song |
| `OUTPUT_DIR` | `/tmp/imgbatch_outputs` | Thư mục lưu tạm file ZIP trong container |
| `ZIP_TTL_SECONDS` | `3600` | Tự động xóa file ZIP tạm sau số giây này (mặc định 1 giờ) để tránh đầy ổ cứng server |
| `ENABLE_SERVER_BROWSE` | `false` | Tắt duyệt ổ cứng server để bảo mật đa người dùng. Chỉ đặt `true` nếu muốn gắn thêm thư mục NAS dùng chung |
| `SERVER_BROWSE_ROOT` | *(trống)* | Khóa cứng phạm vi duyệt thư mục server khi `ENABLE_SERVER_BROWSE=true` (ví dụ `/shared`) |

---

## 5. Chạy trực tiếp bằng Python (Không dùng Docker)

### Yêu cầu
- Python 3.10 trở lên.

### Cài đặt & chạy (Windows PowerShell)
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```

### Cài đặt & chạy (Linux / macOS)
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python3 app.py
```

Sau khi chạy, terminal sẽ tự động in ra cả đường dẫn **Localhost** (`http://127.0.0.1:8686`) lẫn **IP mạng LAN** (`http://<IP-LAN>:8686`).

---

## 6. Lưu ý về nút "Chọn thư mục lưu trên máy tính"
- Trình duyệt Chrome / Edge hỗ trợ lưu thẳng file ZIP vào thư mục người dùng chọn (`File System Access API`) khi truy cập qua **`http://127.0.0.1:8686`** hoặc qua **`HTTPS`** (ví dụ gắn Nginx/Caddy reverse proxy có SSL trên server công ty).
- Khi truy cập qua **`http://<IP-LAN>:8686`** (HTTP thường) hoặc trên điện thoại/Firefox/Safari, trình duyệt sẽ tự động tải file ZIP trực tiếp về thư mục **Downloads** của người dùng.

