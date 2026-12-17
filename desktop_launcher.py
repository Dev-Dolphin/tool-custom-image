"""
Windows Desktop Launcher for Batch Image Studio (.exe).

- Starts the local Flask app via Waitress on 127.0.0.1:<port> (no console window needed).
- Reuses an existing running instance on port 8686 if the user double-clicks the .exe again.
- Automatically opens the user's default browser (Chrome/Edge) once healthy.
- Shows a clean Windows System Tray icon (pystray) to reopen the UI, open models/, or quit & free RAM.
- Supports `--smoke-test` for automated CI verification of the built .exe.
"""

import ctypes
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
import webbrowser
from typing import Optional

from PIL import Image, ImageDraw


APP_NAME = "Batch Image Studio"
DEFAULT_PORT = 8686


def _get_app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def _get_local_appdata_dir() -> str:
    if sys.platform == "darwin":
        base = os.path.join(os.path.expanduser("~"), "Library", "Application Support")
    elif os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    path = os.path.join(base, "BatchImageStudio")
    os.makedirs(path, exist_ok=True)
    return path


def _setup_noconsole_logging() -> str:
    """
    Prevent `NoneType.write` crashes from libraries like tqdm/pooch/rembg when built
    with PyInstaller `console=False`, while keeping a helpful diagnostic log file.
    """
    log_dir = _get_local_appdata_dir()
    log_path = os.path.join(log_dir, "launcher.log")
    if sys.stdout is None or sys.stderr is None:
        try:
            log_fp = open(log_path, "a", encoding="utf-8", buffering=1)
        except OSError:
            log_fp = open(os.devnull, "w", encoding="utf-8")
        if sys.stdout is None:
            sys.stdout = log_fp
        if sys.stderr is None:
            sys.stderr = log_fp
    return log_path


def _show_error_dialog(title: str, message: str) -> None:
    try:
        if os.name == "nt":
            ctypes.windll.user32.MessageBoxW(0, message, title, 0x10)
        elif sys.platform == "darwin":
            safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
            safe_msg = message.replace("\\", "\\\\").replace('"', '\\"')
            subprocess.run(
                ["osascript", "-e", f'display alert "{safe_title}" message "{safe_msg}" as critical'],
                check=False,
            )
    except Exception:
        pass


def _is_writable_dir(path: str) -> bool:
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, f".write_test_{os.getpid()}")
        with open(probe, "w", encoding="utf-8") as fp:
            fp.write("ok")
        os.remove(probe)
        return True
    except OSError:
        return False


def _sync_bundled_models(target_dir: str) -> None:
    """Copy any preloaded .onnx models bundled inside a macOS .app or portable package into target_dir."""
    candidates = [
        os.path.join(getattr(sys, "_MEIPASS", _get_app_dir()), "models"),
        os.path.join(_get_app_dir(), "models"),
    ]
    for src_dir in candidates:
        if not os.path.isdir(src_dir) or os.path.abspath(src_dir) == os.path.abspath(target_dir):
            continue
        try:
            for entry in os.scandir(src_dir):
                if entry.is_file() and entry.name.lower().endswith(".onnx"):
                    dest_file = os.path.join(target_dir, entry.name)
                    if not os.path.exists(dest_file):
                        shutil.copy2(entry.path, dest_file)
        except OSError:
            continue


def _resolve_models_dir() -> str:
    env_dir = os.environ.get("U2NET_HOME", "").strip()
    if env_dir and _is_writable_dir(env_dir):
        return os.path.abspath(env_dir)

    # On macOS, always store writable AI models in ~/Library/Application Support/BatchImageStudio/models
    # so the app works reliably even inside /Applications or under Gatekeeper App Translocation.
    if sys.platform == "darwin":
        mac_models_dir = os.path.join(_get_local_appdata_dir(), "models")
        os.makedirs(mac_models_dir, exist_ok=True)
        _sync_bundled_models(mac_models_dir)
        return os.path.abspath(mac_models_dir)

    portable_dir = os.path.join(_get_app_dir(), "models")
    if _is_writable_dir(portable_dir):
        return os.path.abspath(portable_dir)

    fallback_dir = os.path.join(_get_local_appdata_dir(), "models")
    os.makedirs(fallback_dir, exist_ok=True)
    return os.path.abspath(fallback_dir)


def _check_existing_instance(port: int) -> bool:
    url = f"http://127.0.0.1:{port}/health"
    try:
        with urllib.request.urlopen(url, timeout=0.6) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                if isinstance(data, dict) and data.get("status") == "ok" and "ai_bg_status" in data:
                    return True
    except Exception:
        return False
    return False


def _find_free_port(start_port: int = DEFAULT_PORT, end_port: int = DEFAULT_PORT + 20) -> int:
    for candidate in range(start_port, end_port + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", candidate))
                return candidate
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_until_healthy(port: int, timeout_s: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if _check_existing_instance(port):
            return True
        time.sleep(0.15)
    return False


def _create_tray_icon_image(size: int = 64) -> Image.Image:
    """Generate a crisp brand icon in memory for the Windows System Tray."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = max(2, size // 16)
    radius = max(6, size // 4)
    # Indigo/blue rounded square badge
    draw.rounded_rectangle(
        (pad, pad, size - pad - 1, size - pad - 1),
        radius=radius,
        fill=(37, 99, 235, 255),
    )

    # Inner photo frame outline
    m = int(size * 0.22)
    draw.rounded_rectangle(
        (m, m, size - m, size - m),
        radius=max(3, size // 12),
        outline=(255, 255, 255, 255),
        width=max(2, size // 18),
    )

    # Stylized mountain + sun inside frame
    base_y = int(size * 0.72)
    draw.polygon(
        [
            (int(size * 0.28), base_y),
            (int(size * 0.45), int(size * 0.48)),
            (int(size * 0.58), base_y),
        ],
        fill=(255, 255, 255, 235),
    )
    draw.polygon(
        [
            (int(size * 0.48), base_y),
            (int(size * 0.62), int(size * 0.54)),
            (int(size * 0.74), base_y),
        ],
        fill=(191, 219, 254, 240),
    )
    sun_r = max(2, int(size * 0.065))
    sun_cx, sun_cy = int(size * 0.63), int(size * 0.36)
    draw.ellipse(
        (sun_cx - sun_r, sun_cy - sun_r, sun_cx + sun_r, sun_cy + sun_r),
        fill=(253, 224, 71, 255),
    )
    return img


def _open_folder_in_explorer(folder_path: str) -> None:
    try:
        os.makedirs(folder_path, exist_ok=True)
        if os.name == "nt":
            os.startfile(folder_path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", folder_path])
        else:
            subprocess.Popen(["xdg-open", folder_path])
    except Exception:
        pass


def _run_smoke_test(port: int) -> int:
    """Verify the frozen server responds cleanly on /health, / and /api/process/one."""
    base_url = f"http://127.0.0.1:{port}"
    with urllib.request.urlopen(f"{base_url}/health", timeout=5) as resp:
        assert resp.status == 200, f"/health status {resp.status}"
        health = json.loads(resp.read().decode("utf-8"))
        assert health.get("status") == "ok", f"unexpected /health payload: {health}"

    with urllib.request.urlopen(f"{base_url}/", timeout=5) as resp:
        assert resp.status == 200, f"/ status {resp.status}"
        html = resp.read().decode("utf-8", errors="ignore")
        assert "Batch Image Studio" in html, "index.html missing app title"

    # Build a 400x400 PNG and send it to /api/process/one with contain resize 300x200
    sample = Image.new("RGB", (400, 400), (220, 40, 40))
    buf = io.BytesIO()
    sample.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    boundary = "----BatchImageStudioSmokeTestBoundary"
    parts = [
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"width\"\r\n\r\n300\r\n".encode(),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"height\"\r\n\r\n200\r\n".encode(),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"resize_mode\"\r\n\r\ncontain\r\n".encode(),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"remove_bg\"\r\n\r\nfalse\r\n".encode(),
        (
            f"--{boundary}\r\n"
            f"Content-Disposition: form-data; name=\"file\"; filename=\"smoke.png\"\r\n"
            f"Content-Type: image/png\r\n\r\n"
        ).encode()
        + png_bytes
        + f"\r\n--{boundary}--\r\n".encode(),
    ]
    body = b"".join(parts)
    req = urllib.request.Request(
        f"{base_url}/api/process/one",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        assert resp.status == 200, f"/api/process/one status {resp.status}"
        out_bytes = resp.read()
        with Image.open(io.BytesIO(out_bytes)) as out_img:
            assert out_img.size == (300, 200), f"expected (300, 200), got {out_img.size}"

    print(f"[SMOKE TEST OK] {base_url} healthy, index rendered, contain resize 400x400 -> 300x200 passed.")
    return 0


def main() -> int:
    smoke_test = "--smoke-test" in sys.argv
    no_browser = "--no-browser" in sys.argv or smoke_test
    log_path = _setup_noconsole_logging()

    # If an instance is already running on the default port, reuse it immediately
    if not smoke_test and _check_existing_instance(DEFAULT_PORT):
        webbrowser.open(f"http://127.0.0.1:{DEFAULT_PORT}")
        return 0

    models_dir = _resolve_models_dir()
    temp_out_dir = os.path.join(tempfile.gettempdir(), "BatchImageStudio_outputs")
    os.makedirs(temp_out_dir, exist_ok=True)

    # Configure desktop-optimized defaults BEFORE importing app / ai_bg_provider
    os.environ["U2NET_HOME"] = models_dir
    os.environ.setdefault("OUTPUT_DIR", temp_out_dir)
    os.environ.setdefault("ENABLE_SERVER_BROWSE", "false")
    os.environ.setdefault("AI_ALLOW_DOWNLOAD", "true")
    os.environ.setdefault("AI_MAX_WORKERS", "1")
    os.environ.setdefault("MAX_CONCURRENT_IMAGE_OPS", "4")

    try:
        from waitress import create_server
        from app import app as flask_app
    except Exception:
        err_text = traceback.format_exc()
        print(err_text, file=sys.stderr)
        if not smoke_test:
            _show_error_dialog(
                f"{APP_NAME} — Lỗi khởi động",
                f"Không thể khởi chạy ứng dụng.\nXem chi tiết tại:\n{log_path}",
            )
        return 1

    port = _find_free_port(DEFAULT_PORT if not smoke_test else 18686)
    url = f"http://127.0.0.1:{port}"

    server = create_server(
        flask_app,
        host="127.0.0.1",
        port=port,
        threads=8,
        channel_timeout=600,
        max_request_body_size=2 * 1024 * 1024 * 1024,
    )

    server_thread = threading.Thread(target=server.run, name="WaitressServer", daemon=True)
    server_thread.start()

    if not _wait_until_healthy(port, timeout_s=15.0):
        try:
            server.close()
        except Exception:
            pass
        if not smoke_test:
            _show_error_dialog(
                f"{APP_NAME} — Không thể khởi động máy chủ nội bộ",
                f"Máy chủ local trên cổng {port} không phản hồi.\nXem chi tiết tại:\n{log_path}",
            )
        return 1

    if smoke_test:
        try:
            return _run_smoke_test(port)
        finally:
            try:
                server.close()
            except Exception:
                pass

    if not no_browser:
        webbrowser.open(url)

    # Run Windows System Tray icon so user can reopen the app or quit cleanly
    tray_icon: Optional[object] = None
    try:
        import pystray

        def on_open(_icon, _item):
            webbrowser.open(url)

        def on_open_models(_icon, _item):
            _open_folder_in_explorer(models_dir)

        def on_quit(icon, _item):
            try:
                server.close()
            except Exception:
                pass
            icon.stop()

        menu = pystray.Menu(
            pystray.MenuItem(f"Mở {APP_NAME}", on_open, default=True),
            pystray.MenuItem(f"Địa chỉ: {url}", on_open),
            pystray.MenuItem("Mở thư mục models/ (AI)", on_open_models),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Thoát hoàn toàn (Giải phóng RAM)", on_quit),
        )
        tray_icon = pystray.Icon(
            "BatchImageStudio",
            _create_tray_icon_image(64),
            f"{APP_NAME} ({url})",
            menu,
        )
        tray_icon.run()
    except Exception:
        # Fallback if tray cannot initialize: keep running until interrupted
        print(f"{APP_NAME} đang chạy tại {url}. Nhấn Ctrl+C để thoát.")
        try:
            server_thread.join()
        except KeyboardInterrupt:
            pass
    finally:
        try:
            server.close()
        except Exception:
            pass

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
