Hãy xây dựng cho tôi một ứng dụng **Python Web** nhẹ, hiệu năng cao để xử lý ảnh hàng loạt, chạy được trên nhiều thiết bị qua mạng nội bộ (LAN). **Tuyệt đối không sử dụng model AI** để tách nền.

### 1. Công nghệ sử dụng
- **Backend:** Python, Flask, Pillow (PIL), NumPy.
- **Frontend:** HTML5, Bootstrap 5 (CDN), JavaScript thuần (Fetch API + EventSource/SSE).
- **Cấu trúc:** Tạo đầy đủ `app.py`, `requirements.txt` và tách gọn `templates/index.html` (hoặc cấu trúc rõ ràng, dễ bảo trì).

### 2. Tính năng bắt buộc
1. **Upload nhiều ảnh:**
   - Giao diện kéo thả (drag & drop) hoặc bấm chọn nhiều ảnh cùng lúc, hiển thị số lượng ảnh và tổng dung lượng đã chọn.
   - Tăng giới hạn `max_form_parts = 10000` trên Flask Request để hỗ trợ đẩy số lượng lớn (200 – 500+ ảnh/lượt).
2. **Resize & Chuyển đổi định dạng:**
   - Nhập `Width (px)` và `Height (px)` (để trống nếu giữ nguyên).
   - Checkbox `Giữ nguyên tỷ lệ khung hình` (keep aspect ratio, dùng `Image.Resampling.LANCZOS`).
   - Tự động xoay đúng chiều ảnh theo EXIF (`ImageOps.exif_transpose`).
   - Chọn định dạng xuất: `PNG`, `WEBP`, `JPEG`. (Nếu chọn `JPEG` thì tự động tắt tùy chọn tách nền trong suốt và fill nền trắng nếu ảnh gốc có kênh alpha).
3. **Tách nền trắng thành trong suốt (Transparent - Không dùng AI):**
   - Công tắc bật/tắt tách nền trắng.
   - 2 chế độ tách nền:
     - **Global (Nhanh nhất):** Dùng NumPy lọc toàn bộ pixel trắng theo ngưỡng độ nhạy.
     - **Edge (Giữ chi tiết trắng bên trong):** Dùng thuật toán flood-fill (`ImageDraw.floodfill`) loang từ các góc và cạnh ngoài vào.
   - Thanh trượt chỉnh độ nhạy màu trắng (`tolerance` từ 0 đến 100, mặc định 25).
4. **Chọn thư mục lưu file ZIP bằng tay:**
   - Ô nhập đường dẫn thư mục lưu trên máy chủ + nút **Chọn thư mục** mở Modal duyệt cây thư mục (hỗ trợ liệt kê ổ đĩa trên Windows và thư mục gốc trên macOS/Linux) để chọn trực tiếp từ bất kỳ thiết bị nào trong mạng LAN.
   - Ô nhập tên file ZIP tùy chọn (nếu trống tự đặt theo ngày giờ).
   - Sau khi nén xong, vừa lưu vào thư mục đã chọn vừa cung cấp nút tải file ZIP về thiết bị đang truy cập.
5. **Log tiến trình thời gian thực (Real-time Log & Progress Bar):**
   - Dùng **Server-Sent Events (SSE)** để cập nhật thanh phần trăm tiến độ (`Progress Bar`) và khung log tối màu (console style) hiển thị trực tiếp từng ảnh đã xử lý xong: `[STT/Tổng] ✔ tên_ảnh_gốc → tên_ảnh_mới (thời_gian_ms)` hoặc báo lỗi nếu file hỏng.

### 3. Yêu cầu tối ưu hiệu năng (Quan trọng)
- **Xử lý đa luồng:** Dùng `ThreadPoolExecutor` (`max_workers = min(os.cpu_count() or 4, 8)`) để xử lý song song các ảnh.
- **Chống tràn RAM:** Lưu tạm file upload ra `tempfile.mkdtemp()`, xử lý từng ảnh rồi ghi thẳng vào file ZIP, sau khi xong (kể cả khi lỗi) phải tự động xóa sạch thư mục tạm bằng `shutil.rmtree`.
- **Tối ưu tốc độ nén:** Dùng `zipfile.ZIP_STORED` khi đóng gói file ZIP (vì PNG/WEBP/JPEG đã nén sẵn), và dùng `compress_level=3` cho PNG để đạt tốc độ nhanh nhất.
- **Tránh trùng tên file:** Tự động thêm hậu tố `_1`, `_2` nếu trong cùng lượt có nhiều ảnh trùng tên gốc.
- **Chạy mạng LAN:** Bind server ở `host="0.0.0.0"`, `port=5000`, `threaded=True`. Khi khởi động, tự động lấy và in ra Terminal cả link `localhost` lẫn link IP mạng LAN để mở trên điện thoại/máy khác.

### 4. Đầu ra mong muốn
- Khởi tạo toàn bộ code hoàn chỉnh, cài đặt các thư viện cần thiết trong `requirements.txt` và chạy thử server để kiểm tra không có lỗi.