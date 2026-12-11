Hãy xây dựng cho tôi một ứng dụng **Python Web** nhẹ, hiệu năng cao để xử lý ảnh hàng loạt, chạy được trên nhiều thiết bị qua mạng nội bộ (LAN). **Tuyệt đối không sử dụng model AI** để tách nền.

### 1. Công nghệ sử dụng
- **Backend:** Python, Flask, Pillow (PIL), NumPy.
- **Frontend:** HTML5, Bootstrap 5 (CDN), JavaScript thuần (Fetch API + EventSource/SSE).
- **Cấu trúc:** Tạo đầy đủ `app.py`, `requirements.txt` và `templates/index.html` gọn gàng, dễ bảo trì.

### 2. Tính năng bắt buộc
1. **Nguồn ảnh (2 chế độ chuyển đổi bằng Tab Bootstrap):**
   - **Tab 1 — Upload từ trình duyệt:** Kéo thả (drag & drop) hoặc chọn nhiều ảnh cùng lúc, hiển thị số lượng ảnh và tổng dung lượng. Tăng giới hạn `max_form_parts = 10000` trên Flask Request để hỗ trợ đẩy số lượng lớn (200 – 500+ ảnh/lượt).
   - **Tab 2 — Chọn trực tiếp thư mục nguồn trên máy chủ:** Dùng chung Modal duyệt thư mục để chọn thẳng thư mục chứa ảnh trên ổ cứng máy chủ (tự động quét các file ảnh `.jpg, .jpeg, .png, .webp, .bmp` bên trong, kèm checkbox tùy chọn quét cả thư mục con). Chế độ này đọc trực tiếp từ ổ cứng không qua upload, xử lý được hàng nghìn ảnh cực nhanh.

2. **Resize & Chuyển đổi định dạng:**
   - Nhập `Width (px)` và `Height (px)` (để trống nếu giữ nguyên).
   - Checkbox `Giữ nguyên tỷ lệ khung hình` (dùng `Image.Resampling.LANCZOS`).
   - Tự động xoay đúng chiều ảnh theo EXIF (`ImageOps.exif_transpose`).
   - Chọn định dạng xuất: `PNG`, `WEBP`, `JPEG`. (Nếu chọn `JPEG` thì tự động tắt tùy chọn tách nền trong suốt và fill nền trắng nếu ảnh gốc có kênh alpha).

3. **Tách nền trắng & Làm mượt viền (Không dùng AI):**
   - Công tắc bật/tắt tách nền trắng thành trong suốt (Transparent).
   - 2 chế độ tách nền:
     - **Global (Nhanh nhất):** Dùng NumPy lọc toàn bộ pixel trắng theo ngưỡng.
     - **Edge (Giữ chi tiết trắng bên trong):** Dùng thuật toán flood-fill (`ImageDraw.floodfill`) loang từ các góc và cạnh ngoài vào.
   - Thanh trượt chỉnh độ nhạy màu trắng (`tolerance` từ 0 đến 100, mặc định 25).
   - **Làm mượt