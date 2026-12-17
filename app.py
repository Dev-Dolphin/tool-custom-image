import base64
import ctypes
import io
import json
import math
import os
import re
import shutil
import socket
import string
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from collections import OrderedDict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import numpy as np
from flask import Flask, Request, Response, jsonify, render_template, request, send_file
from PIL import Image, ImageFilter, ImageOps

from ai_bg_provider import (
    AIBackgroundNotReadyError,
    ensure_ai_session_ready,
    get_ai_bg_status,
    predict_ai_alpha,
    validate_ai_model,
)

# ---------------------------------------------------------------------------
# App & Request Configuration
# ---------------------------------------------------------------------------

SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
RESOURCE_DIR = os.path.abspath(
    getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
)
BASE_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)
DEFAULT_OUTPUT_DIR = os.path.abspath(
    os.environ.get("OUTPUT_DIR", "").strip() or os.path.join(BASE_DIR, "output")
)
ENABLE_SERVER_BROWSE = os.environ.get("ENABLE_SERVER_BROWSE", "false").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
SERVER_BROWSE_ROOT = os.environ.get("SERVER_BROWSE_ROOT", "").strip()
if SERVER_BROWSE_ROOT:
    SERVER_BROWSE_ROOT = os.path.realpath(os.path.abspath(SERVER_BROWSE_ROOT))

try:
    _env_workers = int(os.environ.get("MAX_WORKERS", "0"))
except ValueError:
    _env_workers = 0
MAX_WORKERS = _env_workers if _env_workers > 0 else min(os.cpu_count() or 4, 8)

try:
    _env_ai_workers = int(os.environ.get("AI_MAX_WORKERS", "1"))
except ValueError:
    _env_ai_workers = 1
AI_MAX_WORKERS = max(1, _env_ai_workers)

try:
    _env_max_jobs = int(os.environ.get("MAX_CONCURRENT_JOBS", "3"))
except ValueError:
    _env_max_jobs = 3
MAX_CONCURRENT_JOBS = max(1, _env_max_jobs)
JOB_EXECUTION_SEMAPHORE = threading.Semaphore(MAX_CONCURRENT_JOBS)

try:
    _env_max_img_ops = int(os.environ.get("MAX_CONCURRENT_IMAGE_OPS", "4"))
except ValueError:
    _env_max_img_ops = 4
MAX_CONCURRENT_IMAGE_OPS = max(1, _env_max_img_ops)
IMAGE_OP_SEMAPHORE = threading.Semaphore(MAX_CONCURRENT_IMAGE_OPS)

try:
    ZIP_TTL_SECONDS = max(0, int(os.environ.get("ZIP_TTL_SECONDS", "3600")))
except ValueError:
    ZIP_TTL_SECONDS = 3600

try:
    _env_min_kb = max(0, int(os.environ.get("MIN_COMPRESS_SIZE_KB", "400")))
except ValueError:
    _env_min_kb = 400
MIN_COMPRESS_SIZE_BYTES = _env_min_kb * 1024

MAX_STORED_JOBS = 100


class LargeFormRequest(Request):
    """Custom Flask Request allowing large batches (200-500+ images/upload)."""

    max_form_parts = 10000


app = Flask(
    __name__,
    template_folder=os.path.join(RESOURCE_DIR, "templates"),
    static_folder=os.path.join(RESOURCE_DIR, "static"),
)
app.request_class = LargeFormRequest
app.config["MAX_CONTENT_LENGTH"] = None  # Allow large multi-image uploads

# Prevent Pillow DecompressionBombError on very high-res legitimate photos
Image.MAX_IMAGE_PIXELS = None


# ---------------------------------------------------------------------------
# Job State Management & Automatic Temp ZIP Cleanup (Multi-User Safe)
# ---------------------------------------------------------------------------


class ProcessingJob:
    def __init__(
        self,
        job_id: str,
        total: int,
        zip_path: str,
        zip_filename: str,
        auto_cleanup_zip: bool = True,
    ):
        self.job_id = job_id
        self.total = total
        self.zip_path = zip_path
        self.zip_filename = zip_filename
        self.auto_cleanup_zip = auto_cleanup_zip
        self.events: List[Dict[str, Any]] = []
        self.condition = threading.Condition()
        self.finished = False
        self.created_at = time.time()
        self.finished_at: Optional[float] = None

    def push_event(self, event_type: str, payload: Dict[str, Any], finished: bool = False) -> None:
        with self.condition:
            self.events.append({"event": event_type, "data": payload})
            if finished:
                self.finished = True
                self.finished_at = time.time()
            self.condition.notify_all()


JOBS: "OrderedDict[str, ProcessingJob]" = OrderedDict()
JOBS_LOCK = threading.Lock()


def _safe_remove_file(path: str) -> None:
    try:
        if path and os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


def register_job(job: ProcessingJob) -> None:
    evicted: List[ProcessingJob] = []
    with JOBS_LOCK:
        JOBS[job.job_id] = job
        while len(JOBS) > MAX_STORED_JOBS:
            _, old_job = JOBS.popitem(last=False)
            evicted.append(old_job)
    for old_job in evicted:
        if old_job.auto_cleanup_zip and old_job.finished:
            _safe_remove_file(old_job.zip_path)


def get_job(job_id: str) -> Optional[ProcessingJob]:
    with JOBS_LOCK:
        return JOBS.get(job_id)


def cleanup_expired_zips() -> None:
    """Remove expired temporary ZIP files so multi-user Docker deployments never fill disk."""
    if ZIP_TTL_SECONDS <= 0:
        return
    now = time.time()
    expired_paths: List[str] = []

    with JOBS_LOCK:
        expired_ids = []
        for jid, job in JOBS.items():
            ref_time = job.finished_at or job.created_at
            if job.finished and job.auto_cleanup_zip and (now - ref_time) > ZIP_TTL_SECONDS:
                expired_ids.append(jid)
                expired_paths.append(job.zip_path)
        for jid in expired_ids:
            JOBS.pop(jid, None)

    for path in expired_paths:
        _safe_remove_file(path)

    # Also sweep orphaned temp job_*.zip files left over from previous container restarts
    if os.path.isdir(DEFAULT_OUTPUT_DIR):
        try:
            for entry in os.scandir(DEFAULT_OUTPUT_DIR):
                if (
                    entry.is_file()
                    and entry.name.startswith("job_")
                    and entry.name.endswith(".zip")
                ):
                    try:
                        if (now - entry.stat().st_mtime) > ZIP_TTL_SECONDS:
                            os.remove(entry.path)
                    except OSError:
                        pass
        except OSError:
            pass


def _cleanup_loop() -> None:
    while True:
        time.sleep(300)
        cleanup_expired_zips()


_CLEANUP_THREAD = threading.Thread(target=_cleanup_loop, daemon=True)
_CLEANUP_THREAD.start()


# ---------------------------------------------------------------------------
# Filesystem & Network Utilities
# ---------------------------------------------------------------------------


def get_windows_drives() -> List[Dict[str, str]]:
    """Return available logical drives on Windows without hanging on unavailable paths."""
    drives: List[Dict[str, str]] = []
    if os.name != "nt":
        return drives
    try:
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        for idx, letter in enumerate(string.ascii_uppercase):
            if bitmask & (1 << idx):
                drive_path = f"{letter}:\\"
                drives.append({"name": f"Ổ đĩa ({letter}:)", "path": drive_path})
    except Exception:
        for letter in string.ascii_uppercase:
            drive_path = f"{letter}:\\"
            if os.path.exists(drive_path):
                drives.append({"name": f"Ổ đĩa ({letter}:)", "path": drive_path})
    return drives


def is_path_within_browse_root(target_path: str) -> bool:
    """When SERVER_BROWSE_ROOT is set, strictly jail all server browsing inside it."""
    if not SERVER_BROWSE_ROOT:
        return True
    try:
        target_real = os.path.realpath(os.path.abspath(target_path))
        return os.path.commonpath([SERVER_BROWSE_ROOT, target_real]) == SERVER_BROWSE_ROOT
    except ValueError:
        return False


def get_quick_shortcuts() -> List[Dict[str, str]]:
    """Provide convenient folder shortcuts for the directory browser modal."""
    if SERVER_BROWSE_ROOT and os.path.isdir(SERVER_BROWSE_ROOT):
        return [{"name": "Thư mục dùng chung", "path": SERVER_BROWSE_ROOT}]

    shortcuts: List[Dict[str, str]] = []
    home = os.path.expanduser("~")
    candidates = [
        ("Thư mục App", BASE_DIR),
        ("Home", home),
        ("Desktop", os.path.join(home, "Desktop")),
        ("Pictures", os.path.join(home, "Pictures")),
        ("Downloads", os.path.join(home, "Downloads")),
    ]
    seen = set()
    for label, path in candidates:
        norm = os.path.abspath(path)
        key = norm.lower() if os.name == "nt" else norm
        if key not in seen and os.path.isdir(norm):
            seen.add(key)
            shortcuts.append({"name": label, "path": norm})
    return shortcuts


def scan_image_files(folder_path: str, include_subfolders: bool = False) -> List[Tuple[str, str, int]]:
    """
    Scan a directory for supported image files.
    Returns list of tuples: (full_path, display_name, file_size_bytes).
    """
    results: List[Tuple[str, str, int]] = []
    abs_root = os.path.abspath(folder_path)

    if include_subfolders:
        for dirpath, dirnames, filenames in os.walk(abs_root):
            dirnames.sort(key=str.lower)
            filenames.sort(key=str.lower)
            for fname in filenames:
                ext = os.path.splitext(fname)[1].lower()
                if ext in SUPPORTED_EXTENSIONS:
                    full_path = os.path.join(dirpath, fname)
                    if not is_path_within_browse_root(full_path):
                        continue
                    try:
                        size = os.path.getsize(full_path)
                    except OSError:
                        size = 0
                    rel_display = os.path.relpath(full_path, abs_root)
                    results.append((full_path, rel_display, size))
    else:
        try:
            entries = sorted(os.scandir(abs_root), key=lambda e: e.name.lower())
        except OSError:
            return results
        for entry in entries:
            if entry.is_file():
                ext = os.path.splitext(entry.name)[1].lower()
                if ext in SUPPORTED_EXTENSIONS:
                    if not is_path_within_browse_root(entry.path):
                        continue
                    try:
                        size = entry.stat().st_size
                    except OSError:
                        size = 0
                    results.append((entry.path, entry.name, size))

    return results


def sanitize_filename(name: str, fallback: str = "image") -> str:
    """Remove characters that are invalid in filenames across Windows/macOS/Linux."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().strip(".")
    return cleaned if cleaned else fallback


def normalize_zip_filename(zip_name_raw: str) -> str:
    raw = (zip_name_raw or "").strip()
    if raw:
        if raw.lower().endswith(".zip"):
            raw = raw[:-4]
        base = sanitize_filename(raw, fallback="processed_images")
    else:
        base = f"processed_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    return f"{base}.zip"


def build_zip_output_path(
    output_dir: str,
    zip_name_raw: str,
    job_id: Optional[str] = None,
    isolated_temp: bool = False,
) -> Tuple[str, str]:
    """
    Resolve and create output directory, sanitize ZIP filename, and avoid overwriting.
    When isolated_temp=True (default multi-user web mode), stores on disk under a unique
    job_<id>_<name> prefix while preserving the clean download filename for the user.
    """
    os.makedirs(output_dir, exist_ok=True)
    clean_filename = normalize_zip_filename(zip_name_raw)

    if isolated_temp and job_id:
        disk_name = f"job_{job_id[:12]}_{clean_filename}"
        return os.path.join(output_dir, disk_name), clean_filename

    base = clean_filename[:-4]
    candidate_name = clean_filename
    candidate_path = os.path.join(output_dir, candidate_name)
    counter = 1
    while os.path.exists(candidate_path):
        candidate_name = f"{base}_{counter}.zip"
        candidate_path = os.path.join(output_dir, candidate_name)
        counter += 1

    return candidate_path, candidate_name


def allocate_unique_output_names(
    items: List[Tuple[str, str]],
    out_ext: str,
    keep_jpg_format: bool = False,
) -> List[Tuple[str, str, str]]:
    """
    Pre-assign deterministic, collision-free output filenames with _1, _2 suffixes.
    Input items: [(src_path, original_display_name), ...]
    Output: [(src_path, original_display_name, unique_output_name), ...]
    """
    used_lower = set()
    allocated: List[Tuple[str, str, str]] = []
    default_ext = out_ext.lower().lstrip(".")

    for src_path, display_name in items:
        base_file = os.path.basename(display_name)
        raw_stem, raw_ext = os.path.splitext(base_file)
        stem = sanitize_filename(raw_stem, fallback="image")
        ext = "jpg" if (keep_jpg_format and raw_ext.lower() in (".jpg", ".jpeg")) else default_ext
        candidate = f"{stem}.{ext}"
        if candidate.lower() in used_lower:
            idx = 1
            while True:
                candidate = f"{stem}_{idx}.{ext}"
                if candidate.lower() not in used_lower:
                    break
                idx += 1
        used_lower.add(candidate.lower())
        allocated.append((src_path, display_name, candidate))

    return allocated


def get_lan_ips() -> List[str]:
    """Detect local LAN IPv4 addresses for display on startup."""
    ips: List[str] = []
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            primary_ip = sock.getsockname()[0]
            if primary_ip and not primary_ip.startswith("127."):
                ips.append(primary_ip)
        finally:
            sock.close()
    except OSError:
        pass

    try:
        _, _, host_ips = socket.gethostbyname_ex(socket.gethostname())
        for ip in host_ips:
            if (
                ip
                and not ip.startswith("127.")
                and not ip.startswith("169.254.")
                and ip not in ips
            ):
                ips.append(ip)
    except OSError:
        pass

    return ips


# ---------------------------------------------------------------------------
# Pure Pillow + NumPy Image Processing (Zero AI)
# ---------------------------------------------------------------------------


def parse_positive_int(val: Any) -> Optional[int]:
    if val is None or str(val).strip() == "":
        return None
    try:
        num = int(str(val).strip())
        return num if num > 0 else None
    except (ValueError, TypeError):
        return None


def parse_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def parse_float(val: Any, default: float, min_val: float, max_val: float) -> float:
    try:
        num = float(val)
    except (ValueError, TypeError):
        return default
    return max(min_val, min(max_val, num))


def parse_int_clamped(val: Any, default: int, min_val: int, max_val: int) -> int:
    try:
        num = int(float(val))
    except (ValueError, TypeError):
        return default
    return max(min_val, min(max_val, num))


def compute_resize_plan(
    orig_w: int,
    orig_h: int,
    target_w: Optional[int],
    target_h: Optional[int],
    resize_mode: str = "contain",
    max_dimension: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Compute exact resize plan while supporting aspect-preserving framing:
    - No manual width/height: optionally downscale long edge to max_dimension (keeps aspect).
    - Single dimension (width OR height):
      * contain / cover: scales proportionally to preserve original aspect ratio.
      * stretch: replaces only the given dimension, keeping the other original.
    - Both width AND height:
      * contain: scales proportionally to fit inside (width, height), then center-pads canvas.
      * cover: scales proportionally to cover (width, height), then center-crops.
      * stretch: stretches directly to (width, height).
    """
    mode = resize_mode if resize_mode in ("contain", "cover", "stretch") else "contain"

    if target_w is None and target_h is None:
        if max_dimension is not None and max_dimension > 0 and max(orig_w, orig_h) > max_dimension:
            scale = max_dimension / max(orig_w, orig_h)
            rw = max(1, round(orig_w * scale))
            rh = max(1, round(orig_h * scale))
            return {"resize_wh": (rw, rh), "final_wh": (rw, rh), "action": "resize"}
        return {"resize_wh": (orig_w, orig_h), "final_wh": (orig_w, orig_h), "action": "none"}

    if target_w is None or target_h is None:
        if mode == "stretch":
            rw = target_w or orig_w
            rh = target_h or orig_h
        elif target_w is not None:
            scale = target_w / orig_w
            rw = target_w
            rh = max(1, round(orig_h * scale))
        else:
            scale = target_h / orig_h
            rw = max(1, round(orig_w * scale))
            rh = target_h
        action = "none" if (rw, rh) == (orig_w, orig_h) else "resize"
        return {"resize_wh": (rw, rh), "final_wh": (rw, rh), "action": action}

    if mode == "stretch":
        action = "none" if (target_w, target_h) == (orig_w, orig_h) else "resize"
        return {"resize_wh": (target_w, target_h), "final_wh": (target_w, target_h), "action": action}

    if mode == "cover":
        scale = max(target_w / orig_w, target_h / orig_h)
        cov_w = max(target_w, round(orig_w * scale))
        cov_h = max(target_h, round(orig_h * scale))
        if (cov_w, cov_h) == (target_w, target_h):
            action = "none" if (cov_w, cov_h) == (orig_w, orig_h) else "resize"
        else:
            action = "cover"
        return {"resize_wh": (cov_w, cov_h), "final_wh": (target_w, target_h), "action": action}

    # mode == "contain"
    scale = min(target_w / orig_w, target_h / orig_h)
    fit_w = max(1, min(target_w, round(orig_w * scale)))
    fit_h = max(1, min(target_h, round(orig_h * scale)))
    if (fit_w, fit_h) == (target_w, target_h):
        action = "none" if (fit_w, fit_h) == (orig_w, orig_h) else "resize"
    else:
        action = "contain"
    return {"resize_wh": (fit_w, fit_h), "final_wh": (target_w, target_h), "action": action}


def _center_crop_image(img: Image.Image, target_w: int, target_h: int) -> Image.Image:
    w, h = img.size
    if (w, h) == (target_w, target_h):
        return img
    left = max(0, (w - target_w) // 2)
    top = max(0, (h - target_h) // 2)
    return img.crop((left, top, left + target_w, top + target_h))


def _center_pad_image(img: Image.Image, target_w: int, target_h: int, out_fmt: str) -> Image.Image:
    w, h = img.size
    if (w, h) == (target_w, target_h):
        return img
    offset_x = (target_w - w) // 2
    offset_y = (target_h - h) // 2
    if out_fmt == "JPEG":
        canvas = Image.new("RGB", (target_w, target_h), (255, 255, 255))
        if "A" in img.getbands():
            rgba = img.convert("RGBA")
            canvas.paste(rgba, (offset_x, offset_y), mask=rgba.getchannel("A"))
        else:
            canvas.paste(img.convert("RGB"), (offset_x, offset_y))
        return canvas
    canvas = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 0))
    src_rgba = img if img.mode == "RGBA" else img.convert("RGBA")
    canvas.paste(src_rgba, (offset_x, offset_y))
    return canvas


def _box_mean(x: np.ndarray, r: int) -> np.ndarray:
    """O(N) 2D box filter using float64 prefix sums (zero drift even on 8K images)."""
    if r <= 0:
        return x.astype(np.float32, copy=True)
    padded = np.pad(x.astype(np.float64, copy=False), ((r, r), (r, r)), mode="edge")
    win = 2 * r + 1
    cs_y = np.zeros((padded.shape[0] + 1, padded.shape[1]), dtype=np.float64)
    np.cumsum(padded, axis=0, out=cs_y[1:, :])
    sum_y = cs_y[win:, :] - cs_y[:-win, :]

    cs_x = np.zeros((sum_y.shape[0], sum_y.shape[1] + 1), dtype=np.float64)
    np.cumsum(sum_y, axis=1, out=cs_x[:, 1:])
    sum_xy = cs_x[:, win:] - cs_x[:, :-win]
    return (sum_xy / float(win * win)).astype(np.float32)


def _box_sum_int(mask: np.ndarray, r: int, pad_val: int = 0) -> np.ndarray:
    """Exact O(N) integer box sum for fast binary morphology (dilate / erode)."""
    if r <= 0:
        return mask.astype(np.int32, copy=True)
    padded = np.pad(
        mask.astype(np.int32, copy=False),
        ((r, r), (r, r)),
        mode="constant",
        constant_values=pad_val,
    )
    win = 2 * r + 1
    cs_y = np.zeros((padded.shape[0] + 1, padded.shape[1]), dtype=np.int32)
    np.cumsum(padded, axis=0, out=cs_y[1:, :])
    sum_y = cs_y[win:, :] - cs_y[:-win, :]

    cs_x = np.zeros((sum_y.shape[0], sum_y.shape[1] + 1), dtype=np.int32)
    np.cumsum(sum_y, axis=1, out=cs_x[:, 1:])
    return cs_x[:, win:] - cs_x[:, :-win]


def _binary_dilate(mask: np.ndarray, r: int) -> np.ndarray:
    if r <= 0:
        return mask.astype(bool, copy=True)
    return _box_sum_int(mask, r, pad_val=0) > 0


def _resize_float2d(arr: np.ndarray, size_wh: Tuple[int, int]) -> np.ndarray:
    img_f = Image.fromarray(arr.astype(np.float32, copy=False), mode="F")
    resized = img_f.resize(size_wh, Image.Resampling.BILINEAR)
    return np.asarray(resized, dtype=np.float32)


def _guided_filter_rgb(
    rgb_norm: np.ndarray,
    src: np.ndarray,
    radius: int,
    eps: float = 2e-4,
) -> np.ndarray:
    """
    Fast Color Guided Filter (He et al., TPAMI 2013 / Fast Guided Filter 2015) in pure NumPy.
    Aligns soft alpha transitions tightly to true RGB object contours (sub-pixel anti-aliasing).
    """
    h, w = src.shape
    r = max(1, int(radius))
    if h < 3 or w < 3:
        return src.astype(np.float32, copy=True)

    # Use 2x subsampling for very large images (exact full-res guide is still applied at the end)
    use_fast = max(h, w) > 1800 and r >= 3
    if use_fast:
        sw, sh = max(2, w // 2), max(2, h // 2)
        Ir = _resize_float2d(rgb_norm[:, :, 0], (sw, sh))
        Ig = _resize_float2d(rgb_norm[:, :, 1], (sw, sh))
        Ib = _resize_float2d(rgb_norm[:, :, 2], (sw, sh))
        p = _resize_float2d(src, (sw, sh))
        r_eff = max(1, r // 2)
    else:
        Ir = rgb_norm[:, :, 0]
        Ig = rgb_norm[:, :, 1]
        Ib = rgb_norm[:, :, 2]
        p = src
        r_eff = r

    mean_Ir = _box_mean(Ir, r_eff)
    mean_Ig = _box_mean(Ig, r_eff)
    mean_Ib = _box_mean(Ib, r_eff)
    mean_p = _box_mean(p, r_eff)

    mean_Ip_r = _box_mean(Ir * p, r_eff)
    mean_Ip_g = _box_mean(Ig * p, r_eff)
    mean_Ip_b = _box_mean(Ib * p, r_eff)

    cov_Ip_r = mean_Ip_r - mean_Ir * mean_p
    cov_Ip_g = mean_Ip_g - mean_Ig * mean_p
    cov_Ip_b = mean_Ip_b - mean_Ib * mean_p

    # Symmetric 3x3 local covariance + eps * I
    v_rr = _box_mean(Ir * Ir, r_eff) - mean_Ir * mean_Ir + eps
    v_rg = _box_mean(Ir * Ig, r_eff) - mean_Ir * mean_Ig
    v_rb = _box_mean(Ir * Ib, r_eff) - mean_Ir * mean_Ib
    v_gg = _box_mean(Ig * Ig, r_eff) - mean_Ig * mean_Ig + eps
    v_gb = _box_mean(Ig * Ib, r_eff) - mean_Ig * mean_Ib
    v_bb = _box_mean(Ib * Ib, r_eff) - mean_Ib * mean_Ib + eps

    # Closed-form inverse of 3x3 symmetric positive-definite matrix
    c00 = v_gg * v_bb - v_gb * v_gb
    c01 = v_gb * v_rb - v_rg * v_bb
    c02 = v_rg * v_gb - v_gg * v_rb
    c11 = v_rr * v_bb - v_rb * v_rb
    c12 = v_rg * v_rb - v_rr * v_gb
    c22 = v_rr * v_gg - v_rg * v_rg

    det = v_rr * c00 + v_rg * c01 + v_rb * c02
    inv_det = 1.0 / np.maximum(det, 1e-12)

    a_r = (c00 * cov_Ip_r + c01 * cov_Ip_g + c02 * cov_Ip_b) * inv_det
    a_g = (c01 * cov_Ip_r + c11 * cov_Ip_g + c12 * cov_Ip_b) * inv_det
    a_b = (c02 * cov_Ip_r + c12 * cov_Ip_g + c22 * cov_Ip_b) * inv_det
    b = mean_p - (a_r * mean_Ir + a_g * mean_Ig + a_b * mean_Ib)

    mean_ar = _box_mean(a_r, r_eff)
    mean_ag = _box_mean(a_g, r_eff)
    mean_ab = _box_mean(a_b, r_eff)
    mean_b = _box_mean(b, r_eff)

    if use_fast:
        mean_ar = _resize_float2d(mean_ar, (w, h))
        mean_ag = _resize_float2d(mean_ag, (w, h))
        mean_ab = _resize_float2d(mean_ab, (w, h))
        mean_b = _resize_float2d(mean_b, (w, h))

    return (
        mean_ar * rgb_norm[:, :, 0]
        + mean_ag * rgb_norm[:, :, 1]
        + mean_ab * rgb_norm[:, :, 2]
        + mean_b
    )


def _estimate_border_bg_color(rgb_f: np.ndarray, orig_alpha: np.ndarray) -> np.ndarray:
    """
    Estimate the actual studio/backdrop white/light color from the outer 4px border.
    Robust to objects touching part of the border (uses median of bright neutral border pixels).
    """
    h, w = rgb_f.shape[:2]
    bw = min(4, h, w)
    if bw <= 0:
        return np.array([255.0, 255.0, 255.0], dtype=np.float32)

    border_mask = np.zeros((h, w), dtype=bool)
    border_mask[:bw, :] = True
    border_mask[-bw:, :] = True
    border_mask[:, :bw] = True
    border_mask[:, -bw:] = True

    b_rgb = rgb_f[border_mask]
    b_alpha = orig_alpha[border_mask]
    c_min = b_rgb.min(axis=1)
    c_max = b_rgb.max(axis=1)
    qualifying = (b_alpha >= 200) & (c_min >= 165.0) & ((c_max - c_min) <= 45.0)

    if int(np.count_nonzero(qualifying)) >= max(8, int(b_rgb.shape[0] * 0.08)):
        med = np.median(b_rgb[qualifying], axis=0)
        return np.clip(med, 165.0, 255.0).astype(np.float32)

    return np.array([255.0, 255.0, 255.0], dtype=np.float32)


def _refine_alpha_and_decontaminate(
    rgb_f: np.ndarray,
    orig_alpha: np.ndarray,
    base_alpha_01: np.ndarray,
    bg_color: np.ndarray,
    bg_dist: Optional[np.ndarray],
    tol_f: float,
    smooth_edges: bool,
    smooth_radius: float,
    is_ai_alpha: bool = False,
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Studio-grade edge refinement & foreground color decontamination (shared by Offline & AI modes):
    1. Color Guided Filter aligns alpha to sub-pixel object contours inside the boundary band.
    2. Definite-foreground color bleeding replaces white/gray contaminated edge RGB cleanly,
       eliminating both white halos on dark backgrounds and dark halos during resize/sharpen.
    Note: Keeps clean foreground color in the 2px outer margin until final encoding so
    subsequent Resize and UnsharpMask never bleed black (0,0,0) into the object border.
    """
    orig_alpha_01 = orig_alpha.astype(np.float32) / 255.0

    if not smooth_edges or smooth_radius <= 0.0:
        final_alpha = np.clip(base_alpha_01 * orig_alpha_01, 0.0, 1.0)
        return rgb_f.copy(), final_alpha

    gf_radius = max(2, int(round(smooth_radius * 2.5)))
    band_r = max(2, int(round(smooth_radius * 2.0)))

    if is_ai_alpha:
        soft_edge = (base_alpha_01 > 0.02) & (base_alpha_01 < 0.98)
        unknown_band = _binary_dilate(soft_edge, max(2, band_r // 2))
    else:
        fg_bin = base_alpha_01 >= 0.5
        bg_bin = ~fg_bin
        unknown_band = _binary_dilate(fg_bin, band_r) & _binary_dilate(bg_bin, band_r)

    if not np.any(unknown_band):
        final_alpha = np.clip(base_alpha_01 * orig_alpha_01, 0.0, 1.0)
        return rgb_f.copy(), final_alpha

    # 1. Color Guided Filter for sub-pixel edge-preserving alpha matting
    rgb_norm = rgb_f / 255.0
    guided = _guided_filter_rgb(rgb_norm, base_alpha_01, radius=gf_radius, eps=2e-4)
    refined = np.where(unknown_band, np.clip(guided, 0.0, 1.0), base_alpha_01)

    # For offline white-bg cutout, suppress residual milky fringe pixels very close to backdrop color
    if (not is_ai_alpha) and (bg_dist is not None) and tol_f > 0.0:
        fringe_cutoff = max(1.0, tol_f * 0.65)
        milky = unknown_band & (bg_dist < fringe_cutoff) & (refined < 0.55)
        if np.any(milky):
            attenuate = np.clip(bg_dist[milky] / fringe_cutoff, 0.0, 1.0)
            refined[milky] = refined[milky] * attenuate

    # Gentle micro-feather inside the transition band for buttery anti-aliasing on hard edges
    micro_r = min(0.65, smooth_radius * 0.35)
    if micro_r >= 0.2:
        ref_u8 = np.clip(np.rint(refined * 255.0), 0, 255).astype(np.uint8)
        blurred = np.asarray(
            Image.fromarray(ref_u8).filter(ImageFilter.GaussianBlur(radius=micro_r)),
            dtype=np.float32,
        ) / 255.0
        refined = np.where(unknown_band, refined * 0.65 + blurred * 0.35, refined)

    # Snap negligible dust so background stays strictly transparent & interior stays strictly solid
    refined = np.where(refined < 0.035, 0.0, refined)
    refined = np.where(refined > 0.965, 1.0, refined)
    final_alpha = np.clip(refined * orig_alpha_01, 0.0, 1.0)

    # 2. Foreground Color Decontamination (propagate definite-foreground RGB outward into edges)
    clean_rgb = rgb_f.copy()
    solid_fg = (final_alpha >= 0.92) & (orig_alpha_01 >= 0.92)
    fg_weight = solid_fg.astype(np.float32)
    fg_rgb = rgb_f * fg_weight[:, :, None]

    prop_iters = max(3, band_r + 2)
    for _ in range(prop_iters):
        w_sum = _box_mean(fg_weight, 1)
        need = (fg_weight < 0.5) & (w_sum > 1e-5)
        if not np.any(need):
            break
        inv_w = 1.0 / np.maximum(w_sum, 1e-5)
        for c in range(3):
            c_sum = _box_mean(fg_rgb[:, :, c], 1)
            fg_rgb[:, :, c] = np.where(need, c_sum * inv_w, fg_rgb[:, :, c])
        fg_weight = np.where(need, 1.0, fg_weight)

    # Apply clean foreground RGB to edge band + 2px outer safety margin (for Resize & UnsharpMask)
    outer_margin = _binary_dilate(final_alpha > 0.01, 2) & (final_alpha < 0.96)
    decontam_zone = (unknown_band | outer_margin) & (final_alpha < 0.96)

    has_bleed = decontam_zone & (fg_weight >= 0.5)
    if np.any(has_bleed):
        blend_t = np.clip((0.96 - final_alpha[has_bleed]) / 0.66, 0.0, 1.0)[:, None]
        clean_rgb[has_bleed] = (
            rgb_f[has_bleed] * (1.0 - blend_t) + fg_rgb[has_bleed] * blend_t
        )

    # Fallback unblending for ultra-thin 1px strokes with no solid foreground neighbor
    no_bleed = unknown_band & (final_alpha > 0.01) & (final_alpha < 0.92) & (fg_weight < 0.5)
    if np.any(no_bleed):
        a_safe = np.maximum(final_alpha[no_bleed], 0.35)[:, None]
        unblended = np.clip(
            (rgb_f[no_bleed] - (1.0 - a_safe) * bg_color[None, :]) / a_safe,
            0.0,
            255.0,
        )
        clean_rgb[no_bleed] = rgb_f[no_bleed] * 0.30 + unblended * 0.70

    return np.clip(clean_rgb, 0.0, 255.0), final_alpha


def remove_white_background(
    img: Image.Image,
    mode: str = "global",
    tolerance: int = 25,
    smooth_edges: bool = True,
    smooth_radius: float = 1.0,
    ai_model: Optional[str] = None,
    zero_transparent_rgb: bool = True,
) -> Image.Image:
    """
    Remove background to transparent with Guided Matting + Foreground Color Decontamination:
    - mode == 'ai': Offline ONNX AI via rembg (ai_bg_provider.py) + shared edge refinement.
    - mode == 'global': Fast full-image white removal (keeps inner holes transparent for logos/text).
    """
    rgba = img.convert("RGBA")
    arr = np.array(rgba, dtype=np.uint8)
    h, w = arr.shape[:2]
    if h == 0 or w == 0:
        return rgba

    rgb_f = arr[:, :, :3].astype(np.float32)
    orig_alpha = arr[:, :, 3]
    bg_color = _estimate_border_bg_color(rgb_f, orig_alpha)

    if mode == "ai":
        ai_alpha_01 = predict_ai_alpha(rgba, model_name=ai_model)
        clean_rgb, final_alpha = _refine_alpha_and_decontaminate(
            rgb_f=rgb_f,
            orig_alpha=orig_alpha,
            base_alpha_01=ai_alpha_01,
            bg_color=bg_color,
            bg_dist=None,
            tol_f=0.0,
            smooth_edges=smooth_edges,
            smooth_radius=smooth_radius,
            is_ai_alpha=True,
        )
    else:
        tol = max(0, min(100, int(tolerance)))
        tol_f = float(tol)

        # Asymmetric perceptual distance to estimated backdrop color
        eff_diff = np.maximum(0.0, bg_color[None, None, :] - rgb_f) + 0.4 * np.maximum(
            0.0, rgb_f - bg_color[None, None, :]
        )
        bg_dist = np.sqrt(
            0.299 * eff_diff[:, :, 0] ** 2
            + 0.587 * eff_diff[:, :, 1] ** 2
            + 0.114 * eff_diff[:, :, 2] ** 2
        ).astype(np.float32)

        c_min = rgb_f.min(axis=2)
        c_max = rgb_f.max(axis=2)
        bg_chroma = float(bg_color.max() - bg_color.min())
        chroma_excess = np.maximum(0.0, (c_max - c_min) - bg_chroma)

        if tol == 0:
            near_bg = c_min >= 254.5
        else:
            max_chroma = max(14.0, tol_f * 0.58)
            near_bg = (bg_dist <= tol_f) & (chroma_excess <= max_chroma)

        base_alpha_01 = np.where(near_bg, 0.0, 1.0).astype(np.float32)

        clean_rgb, final_alpha = _refine_alpha_and_decontaminate(
            rgb_f=rgb_f,
            orig_alpha=orig_alpha,
            base_alpha_01=base_alpha_01,
            bg_color=bg_color,
            bg_dist=bg_dist,
            tol_f=tol_f,
            smooth_edges=smooth_edges,
            smooth_radius=smooth_radius,
            is_ai_alpha=False,
        )

    out_arr = np.empty((h, w, 4), dtype=np.uint8)
    out_arr[:, :, :3] = np.clip(np.rint(clean_rgb), 0, 255).astype(np.uint8)
    out_alpha_u8 = np.clip(np.rint(final_alpha * 255.0), 0, 255).astype(np.uint8)
    out_arr[:, :, 3] = out_alpha_u8

    if zero_transparent_rgb:
        out_arr[out_alpha_u8 == 0, :3] = 0

    return Image.fromarray(out_arr)


def _zero_transparent_rgb(img: Image.Image) -> Image.Image:
    """Zero RGB on fully transparent pixels right before encoding for optimal PNG compression."""
    if img.mode != "RGBA":
        return img
    arr = np.array(img, dtype=np.uint8)
    arr[arr[:, :, 3] == 0, :3] = 0
    return Image.fromarray(arr)


SHARPEN_PRESETS: Dict[str, Tuple[float, int, int]] = {
    "light": (1.0, 80, 3),    # Crisp recovery after LANCZOS resize without noise
    "medium": (1.4, 135, 3),  # Noticeably sharper details
    "strong": (1.8, 190, 2),  # Strong sharpening for soft photos / small text
}


def enhance_image_quality(
    img: Image.Image,
    sharpen: str = "none",
    auto_enhance: bool = False,
) -> Image.Image:
    """
    Non-AI quality enhancements using pure Pillow + NumPy:
    - auto_enhance: Foreground-aware subtle auto-contrast & gentle vibrance boost
      (ignores transparent background pixels so alpha backgrounds never skew colors).
    - sharpen: RGB-only UnsharpMask (preserves smooth alpha edges intact).
    """
    if not auto_enhance and sharpen not in SHARPEN_PRESETS:
        return img

    has_alpha = "A" in img.getbands()
    work = img.convert("RGBA" if has_alpha else "RGB")

    if auto_enhance:
        arr = np.array(work, dtype=np.float32)
        rgb = arr[:, :, :3]
        if has_alpha:
            fg_mask = arr[:, :, 3] > 128
        else:
            fg_mask = np.ones(arr.shape[:2], dtype=bool)

        if np.count_nonzero(fg_mask) > 16:
            # Compute perceptual luminance on foreground only
            lum = 0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]
            fg_lum = lum[fg_mask]
            lo, hi = np.percentile(fg_lum, [0.5, 99.5])

            enhanced = rgb.copy()
            if (hi - lo) > 15.0 and (lo > 2.0 or hi < 253.0):
                scale = 255.0 / (hi - lo)
                stretched = np.clip((rgb - lo) * scale, 0.0, 255.0)
                # Blend 35% to keep natural tones without clipping highlights
                enhanced = rgb * 0.65 + stretched * 0.35

            # Subtle +8% vibrance around luminance for clearer product colors
            lum_e = (
                0.299 * enhanced[:, :, 0]
                + 0.587 * enhanced[:, :, 1]
                + 0.114 * enhanced[:, :, 2]
            )[:, :, None]
            enhanced = np.clip(lum_e + (enhanced - lum_e) * 1.08, 0.0, 255.0)

            if has_alpha:
                # Only update visible pixels; keep alpha=0 pixels zeroed
                vis = arr[:, :, 3] > 0
                arr[:, :, :3][vis] = enhanced[vis]
            else:
                arr[:, :, :3] = enhanced

        work = Image.fromarray(np.clip(np.rint(arr), 0, 255).astype(np.uint8))

    if sharpen in SHARPEN_PRESETS:
        radius, percent, threshold = SHARPEN_PRESETS[sharpen]
        usm = ImageFilter.UnsharpMask(radius=radius, percent=percent, threshold=threshold)
        if has_alpha:
            # Sharpen RGB channels only so transparent anti-aliased edges stay silky smooth
            alpha_ch = work.getchannel("A")
            rgb_sharp = work.convert("RGB").filter(usm)
            rgb_sharp.putalpha(alpha_ch)
            work = rgb_sharp
        else:
            work = work.filter(usm)

    return work


def _valid_dpi(dpi: Any) -> Optional[Tuple[float, float]]:
    if (
        isinstance(dpi, tuple)
        and len(dpi) == 2
        and all(isinstance(v, (int, float)) and 1 <= v <= 2400 for v in dpi)
    ):
        return (float(dpi[0]), float(dpi[1]))
    return None


def _valid_icc(icc: Any) -> Optional[bytes]:
    if isinstance(icc, (bytes, bytearray)) and len(icc) > 0:
        return bytes(icc)
    return None


def resolve_output_format(src_ext: str, options: Dict[str, Any]) -> str:
    """
    Determine actual output format:
    - Always PNG when background removal is active (requires alpha channel).
    - Keep JPEG when input is .jpg/.jpeg AND keep_jpg_format=True AND remove_bg=False
      so compressing JPG photos produces tiny web files instead of bloated PNGs.
    """
    if options.get("remove_bg"):
        return "PNG"
    if options.get("keep_jpg_format", False) and (src_ext or "").strip().lower() in (".jpg", ".jpeg"):
        return "JPEG"
    return "PNG"


def _encode_jpeg_optimized(
    img: Image.Image,
    compression: str,
    icc_bytes: Optional[bytes],
    dpi_tuple: Optional[Tuple[float, float]],
) -> bytes:
    """
    Encode JPEG according to chosen compression preset (only used for .jpg inputs without remove_bg):
    - original: Quality 95, 4:4:4 full chroma, preserves ICC & DPI.
    - balanced: Quality 88, progressive, strips heavy ICC metadata (~40-60% smaller).
    - web:      Quality 82, progressive, ideal for production e-commerce (~75-90% smaller).
    - compact:  Quality 72, progressive, smallest web payload (~85-94% smaller).
    """
    if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.getchannel("A"))
        rgb = bg
    elif img.mode != "RGB":
        rgb = img.convert("RGB")
    else:
        rgb = img

    quality_map = {
        "original": (95, 0, False),
        "balanced": (88, 2, True),
        "web": (82, 2, True),
        "compact": (72, 2, True),
    }
    q, subsampling, progressive = quality_map.get(compression, (95, 0, False))

    buf = io.BytesIO()
    save_kwargs: Dict[str, Any] = {
        "format": "JPEG",
        "quality": q,
        "subsampling": subsampling,
        "optimize": True,
    }
    if progressive:
        save_kwargs["progressive"] = True
    if compression == "original" and icc_bytes:
        save_kwargs["icc_profile"] = icc_bytes
    if dpi_tuple:
        save_kwargs["dpi"] = dpi_tuple

    rgb.save(buf, **save_kwargs)
    data = buf.getvalue()
    buf.close()
    return data


def _encode_png_optimized(
    img: Image.Image,
    compression: str,
    icc_bytes: Optional[bytes],
    dpi_tuple: Optional[Tuple[float, float]],
) -> bytes:
    """
    Encode PNG according to chosen compression preset:
    - original: 32-bit/24-bit lossless PNG (compress_level=3), preserves ICC & DPI (legacy default).
    - balanced: 32-bit/24-bit lossless PNG (compress_level=6, optimize=True), strips heavy ICC metadata.
    - web:      TinyPNG-style 256-color FASTOCTREE PNG-8 with full RGBA transparency (65-85% smaller).
    - compact:  128-color FASTOCTREE PNG-8 with full RGBA transparency (75-90% smaller).
    """
    buf = io.BytesIO()
    if compression in ("web", "compact") and img.mode != "L":
        colors = 256 if compression == "web" else 128
        if img.mode in ("RGB", "RGBA"):
            q_src = img
        elif img.mode == "P" and "transparency" in img.info:
            q_src = img.convert("RGBA")
        else:
            q_src = img.convert("RGBA" if "A" in img.getbands() else "RGB")

        quantized = q_src.quantize(
            colors=colors,
            method=Image.Quantize.FASTOCTREE,
            dither=Image.Dither.NONE,
        )
        save_kwargs: Dict[str, Any] = {
            "format": "PNG",
            "compress_level": 6,
            "optimize": True,
        }
        if dpi_tuple:
            save_kwargs["dpi"] = dpi_tuple
        quantized.save(buf, **save_kwargs)
    elif compression == "balanced" or (compression in ("web", "compact") and img.mode == "L"):
        save_kwargs = {"format": "PNG", "compress_level": 6, "optimize": True}
        if dpi_tuple:
            save_kwargs["dpi"] = dpi_tuple
        img.save(buf, **save_kwargs)
    else:
        save_kwargs = {"format": "PNG", "compress_level": 3}
        if icc_bytes:
            save_kwargs["icc_profile"] = icc_bytes
        if dpi_tuple:
            save_kwargs["dpi"] = dpi_tuple
        img.save(buf, **save_kwargs)

    data = buf.getvalue()
    buf.close()
    return data


def _should_skip_reduction(orig_size: Optional[int]) -> bool:
    """Skip resolution/quality reduction when original file is already under MIN_COMPRESS_SIZE_BYTES (400 KB)."""
    return orig_size is not None and MIN_COMPRESS_SIZE_BYTES > 0 and orig_size < MIN_COMPRESS_SIZE_BYTES


def _can_passthrough_raw(
    orig_size: Optional[int],
    src_ext: str,
    out_fmt: str,
    options: Dict[str, Any],
    exif_orientation: Any = 1,
) -> bool:
    """Return True if an already-small (<400 KB) image needs no edits and can pass through byte-for-byte."""
    if not _should_skip_reduction(orig_size):
        return False
    if options.get("remove_bg"):
        return False
    if options.get("width") is not None or options.get("height") is not None:
        return False
    if options.get("sharpen", "none") != "none" or options.get("auto_enhance", False):
        return False
    if exif_orientation not in (None, 1):
        return False
    ext = (src_ext or "").lower()
    return (out_fmt == "PNG" and ext == ".png") or (out_fmt == "JPEG" and ext in (".jpg", ".jpeg"))


def process_pil_image(
    img: Image.Image,
    options: Dict[str, Any],
    icc_profile: Any = None,
    dpi: Any = None,
    src_ext: str = "",
    orig_size: Optional[int] = None,
) -> Tuple[Image.Image, bytes]:
    """Run background removal, supersampled LANCZOS resize, quality enhancement, and PNG/JPEG encoding."""
    icc_bytes = _valid_icc(icc_profile if icc_profile is not None else img.info.get("icc_profile"))
    dpi_tuple = _valid_dpi(dpi if dpi is not None else img.info.get("dpi"))
    skip_reduction = _should_skip_reduction(orig_size)

    orig_w, orig_h = img.size
    plan = compute_resize_plan(
        orig_w,
        orig_h,
        options["width"],
        options["height"],
        resize_mode=options.get("resize_mode", "contain"),
        max_dimension=None if skip_reduction else options.get("max_dimension"),
    )
    resize_w, resize_h = plan["resize_wh"]
    final_w, final_h = plan["final_wh"]
    resize_action = plan["action"]
    need_resize = (resize_w, resize_h) != (orig_w, orig_h)
    do_remove_bg = bool(options["remove_bg"])
    out_fmt = resolve_output_format(src_ext, options)

    # 2. Remove background BEFORE final downscale so LANCZOS produces crisp supersampled edges.
    #    For large originals downscaled >2x, pre-scale to 2x target to save server CPU & RAM.
    if do_remove_bg:
        if need_resize and max(orig_w, orig_h) > 1800 and max(orig_w, orig_h) > max(resize_w, resize_h) * 2:
            ss_w = min(orig_w, max(resize_w * 2, 1))
            ss_h = min(orig_h, max(resize_h * 2, 1))
            if img.mode == "P":
                img = img.convert("RGBA" if "transparency" in img.info else "RGB")
            img = img.resize((ss_w, ss_h), Image.Resampling.LANCZOS)

        img = remove_white_background(
            img,
            mode=options["bg_mode"],
            tolerance=options["tolerance"],
            smooth_edges=options["smooth_edges"],
            smooth_radius=options["smooth_radius"],
            ai_model=options.get("ai_model"),
            # Keep bled foreground RGB in the 2px margin through Resize & UnsharpMask
            zero_transparent_rgb=False,
        )

    # 3. Resize with LANCZOS (+ center-crop for "cover" mode)
    if img.size != (resize_w, resize_h):
        if img.mode == "P":
            img = img.convert("RGBA" if "transparency" in img.info else "RGB")
        img = img.resize((resize_w, resize_h), Image.Resampling.LANCZOS)
    if resize_action == "cover" and img.size != (final_w, final_h):
        img = _center_crop_image(img, final_w, final_h)

    # 4. Normalize color mode for PNG/JPEG output
    if not do_remove_bg:
        if out_fmt == "JPEG":
            if img.mode != "RGB":
                img = img.convert("RGB")
        elif img.mode == "CMYK":
            img = img.convert("RGB")
        elif img.mode == "P" and "transparency" in img.info:
            img = img.convert("RGBA")
        elif img.mode not in ("RGB", "RGBA", "L", "LA"):
            img = img.convert("RGBA" if "A" in img.getbands() else "RGB")

    # 5. Optional non-AI quality enhancement (runs before contain-padding so UnsharpMask never halos pad seams)
    img = enhance_image_quality(
        img,
        sharpen=options.get("sharpen", "none"),
        auto_enhance=options.get("auto_enhance", False),
    )

    # 6. Zero RGB on strictly transparent pixels right before padding/encoding for compact PNG
    if do_remove_bg:
        img = _zero_transparent_rgb(img)

    # 6b. Center-pad onto target canvas for "contain" mode (transparent for PNG, white for JPEG)
    if resize_action == "contain" and img.size != (final_w, final_h):
        img = _center_pad_image(img, final_w, final_h, out_fmt=out_fmt)

    # 7. High-fidelity or web-optimized encode (PNG or kept JPEG)
    compression = "original" if skip_reduction else options.get("png_compression", "balanced")
    if out_fmt == "JPEG":
        data = _encode_jpeg_optimized(
            img,
            compression=compression,
            icc_bytes=icc_bytes,
            dpi_tuple=dpi_tuple,
        )
    else:
        data = _encode_png_optimized(
            img,
            compression=compression,
            icc_bytes=icc_bytes,
            dpi_tuple=dpi_tuple,
        )
    return img, data


def compute_transparency_stats(img: Image.Image) -> Tuple[bool, float]:
    """Return (has_transparency, transparent_pixel_percent) for preview inspection."""
    if "A" not in img.getbands():
        return False, 0.0
    alpha_arr = np.asarray(img.getchannel("A"), dtype=np.uint8)
    total_px = alpha_arr.size
    if total_px == 0:
        return False, 0.0
    transparent_px = int(np.count_nonzero(alpha_arr < 250))
    pct = round((transparent_px / total_px) * 100.0, 1)
    return transparent_px > 0, pct


def encode_original_for_preview(img: Image.Image, max_side: int = 1200) -> str:
    """Encode original EXIF-corrected image as lightweight PNG/JPEG data URL for side-by-side preview."""
    preview_img = img.copy()
    if max(preview_img.size) > max_side:
        preview_img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)

    has_alpha = (
        preview_img.mode in ("RGBA", "LA", "PA")
        or (preview_img.mode == "P" and "transparency" in preview_img.info)
    )
    buf = io.BytesIO()
    if has_alpha:
        if preview_img.mode != "RGBA":
            preview_img = preview_img.convert("RGBA")
        preview_img.save(buf, format="PNG", compress_level=1)
        mime = "image/png"
    else:
        if preview_img.mode != "RGB":
            preview_img = preview_img.convert("RGB")
        preview_img.save(buf, format="JPEG", quality=85)
        mime = "image/jpeg"

    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    buf.close()
    return f"data:{mime};base64,{encoded}"


def process_single_image(src_path: str, options: Dict[str, Any]) -> bytes:
    """Process one image file according to options and return encoded output bytes."""
    src_ext = os.path.splitext(src_path)[1].lower()
    orig_size = os.path.getsize(src_path) if os.path.isfile(src_path) else None
    out_fmt = resolve_output_format(src_ext, options)

    with Image.open(src_path) as opened:
        exif_orientation = opened.getexif().get(274, 1)
        if _can_passthrough_raw(orig_size, src_ext, out_fmt, options, exif_orientation):
            with open(src_path, "rb") as raw_fp:
                return raw_fp.read()
        icc_profile = opened.info.get("icc_profile")
        dpi = opened.info.get("dpi")
        # 1. Auto-orient based on EXIF
        img = ImageOps.exif_transpose(opened)
        img.load()

    _, data = process_pil_image(
        img, options, icc_profile=icc_profile, dpi=dpi, src_ext=src_ext, orig_size=orig_size
    )
    return data


# ---------------------------------------------------------------------------
# Background Batch Runner (Multi-threaded + Low RAM + Guaranteed Cleanup)
# ---------------------------------------------------------------------------


def run_batch_job(
    job: ProcessingJob,
    tasks: List[Tuple[str, str, str]],
    options: Dict[str, Any],
    temp_dir: Optional[str] = None,
) -> None:
    """
    Process all images concurrently using ThreadPoolExecutor and stream directly
    into the target ZIP file (ZIP_STORED). Cleans up temp_dir in finally.
    """
    start_all = time.perf_counter()
    total = len(tasks)
    completed = 0
    success_count = 0
    error_count = 0
    zip_lock = threading.Lock()

    try:
        is_ai_job = bool(options.get("remove_bg") and options.get("bg_mode") == "ai")
        with JOB_EXECUTION_SEMAPHORE:
            if is_ai_job:
                # Pre-load/download ONNX model once before spawning worker threads
                ensure_ai_session_ready(options.get("ai_model"))

            with zipfile.ZipFile(
                job.zip_path,
                mode="w",
                compression=zipfile.ZIP_STORED,
                allowZip64=True,
            ) as zf:

                def worker(task: Tuple[str, str, str]) -> Dict[str, Any]:
                    src_path, display_name, out_name = task
                    t0 = time.perf_counter()
                    try:
                        encoded_bytes = process_single_image(src_path, options)
                        with zip_lock:
                            zf.writestr(out_name, encoded_bytes)
                        del encoded_bytes
                        elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
                        return {
                            "status": "ok",
                            "src_name": display_name,
                            "out_name": out_name,
                            "ms": elapsed_ms,
                        }
                    except Exception as exc:
                        elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
                        return {
                            "status": "error",
                            "src_name": display_name,
                            "out_name": out_name,
                            "ms": elapsed_ms,
                            "error": str(exc),
                        }

                # AI jobs use fewer concurrent Python threads because ONNX Runtime already
                # parallelizes internally across CPU cores (prevents thread thrashing & OOM).
                effective_workers = AI_MAX_WORKERS if is_ai_job else MAX_WORKERS
                max_in_flight = effective_workers * (2 if is_ai_job else 4)
                task_iter = iter(tasks)
                in_flight = set()

                with ThreadPoolExecutor(max_workers=effective_workers) as executor:
                    for _ in range(min(max_in_flight, total)):
                        try:
                            in_flight.add(executor.submit(worker, next(task_iter)))
                        except StopIteration:
                            break

                    while in_flight:
                        done_futures, in_flight = wait(in_flight, return_when=FIRST_COMPLETED)
                        for fut in done_futures:
                            result = fut.result()
                            completed += 1
                            if result["status"] == "ok":
                                success_count += 1
                            else:
                                error_count += 1

                            percent = round((completed / total) * 100, 1) if total else 100.0
                            job.push_event(
                                "progress",
                                {
                                    "index": completed,
                                    "total": total,
                                    "percent": percent,
                                    "status": result["status"],
                                    "src_name": result["src_name"],
                                    "out_name": result["out_name"],
                                    "ms": result["ms"],
                                    "error": result.get("error", ""),
                                    "success_count": success_count,
                                    "error_count": error_count,
                                },
                            )

                            try:
                                next_task = next(task_iter)
                                in_flight.add(executor.submit(worker, next_task))
                            except StopIteration:
                                pass

        if temp_dir and os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)

        total_ms = int(round((time.perf_counter() - start_all) * 1000))
        zip_size = os.path.getsize(job.zip_path) if os.path.exists(job.zip_path) else 0
        job.push_event(
            "complete",
            {
                "job_id": job.job_id,
                "total": total,
                "success_count": success_count,
                "error_count": error_count,
                "total_ms": total_ms,
                "zip_path": job.zip_path if not job.auto_cleanup_zip else "",
                "saved_on_server": not job.auto_cleanup_zip,
                "zip_filename": job.zip_filename,
                "zip_size": zip_size,
                "download_url": f"/api/download/{job.job_id}",
            },
            finished=True,
        )
    except Exception as exc:
        _safe_remove_file(job.zip_path)
        job.push_event(
            "fatal_error",
            {"error": f"Lỗi nghiêm trọng khi tạo file ZIP: {exc}"},
            finished=True,
        )
    finally:
        if temp_dir and os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)


def extract_processing_options(data: Dict[str, Any]) -> Dict[str, Any]:
    remove_bg = parse_bool(data.get("remove_bg"), default=False)

    bg_mode = str(data.get("bg_mode", "ai")).strip().lower()
    if bg_mode not in ("global", "ai"):
        bg_mode = "ai" if get_ai_bg_status()["available"] else "global"

    sharpen = str(data.get("sharpen", "none")).strip().lower()
    if sharpen not in ("none", "light", "medium", "strong"):
        sharpen = "none"

    png_compression = str(data.get("png_compression", "balanced")).strip().lower()
    if png_compression not in ("original", "balanced", "web", "compact"):
        png_compression = "balanced"

    raw_resize_mode = str(data.get("resize_mode", "")).strip().lower()
    if raw_resize_mode in ("contain", "cover", "stretch"):
        resize_mode = raw_resize_mode
    else:
        resize_mode = "contain" if parse_bool(data.get("keep_aspect"), default=True) else "stretch"
    keep_aspect = resize_mode != "stretch"
    req_width = parse_positive_int(data.get("width"))
    req_height = parse_positive_int(data.get("height"))

    return {
        "width": req_width,
        "height": req_height,
        "resize_mode": resize_mode,
        "max_dimension": parse_positive_int(data.get("max_dimension")),
        "keep_aspect": keep_aspect,
        "output_format": "PNG",
        "png_compression": png_compression,
        "keep_jpg_format": parse_bool(data.get("keep_jpg_format"), default=True),
        "sharpen": sharpen,
        "auto_enhance": parse_bool(data.get("auto_enhance"), default=False),
        "remove_bg": remove_bg,
        "bg_mode": bg_mode,
        "ai_model": validate_ai_model(data.get("ai_model")),
        "tolerance": parse_int_clamped(data.get("tolerance"), default=25, min_val=0, max_val=100),
        "smooth_edges": parse_bool(data.get("smooth_edges"), default=True),
        "smooth_radius": parse_float(data.get("smooth_radius"), default=1.0, min_val=0.0, max_val=3.0),
    }


def format_to_ext(output_format: str) -> str:
    return "png"


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.route("/health", methods=["GET"])
def health():
    ai_status = get_ai_bg_status()
    return jsonify(
        {
            "status": "ok",
            "workers": MAX_WORKERS,
            "server_browse_enabled": ENABLE_SERVER_BROWSE,
            "ai_bg_available": ai_status["available"],
            "ai_bg_status": ai_status["status"],
        }
    )


@app.route("/api/ai-status", methods=["GET"])
def api_ai_status():
    """Return readiness of the optional offline ONNX AI background removal hook."""
    return jsonify(get_ai_bg_status())


@app.route("/api/ai-warmup", methods=["POST"])
def api_ai_warmup():
    """Pre-load (or download once) the selected rembg ONNX model before streaming per-image requests."""
    t0 = time.perf_counter()
    payload = request.get_json(silent=True) or {}
    model_id = validate_ai_model(payload.get("ai_model"))
    try:
        ensure_ai_session_ready(model_id)
        elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
        return jsonify({"status": "ok", "ai_model": model_id, "ms": elapsed_ms})
    except AIBackgroundNotReadyError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"Không thể nạp model AI '{model_id}': {exc}"}), 500


@app.route("/api/process/one", methods=["POST"])
def api_process_one():
    """
    Stateless single-image processor (zero server disk I/O, zero SSE):
    Accepts 1 uploaded image, runs the full high-fidelity `process_pil_image` pipeline in RAM,
    and streams back lossless PNG bytes directly to the browser for live viewing & client-side ZIP.
    """
    t0 = time.perf_counter()
    file_storage = request.files.get("file")
    if not file_storage or not file_storage.filename:
        return jsonify({"error": "Không có file ảnh đầu vào."}), 400

    raw_bytes = file_storage.read()
    if not raw_bytes:
        return jsonify({"error": "File ảnh bị rỗng."}), 400
    orig_size = len(raw_bytes)

    options = extract_processing_options(request.form)
    if options["remove_bg"] and options["bg_mode"] == "ai":
        ai_status = get_ai_bg_status()
        if not ai_status["available"]:
            return jsonify({"error": ai_status["message"]}), 400

    try:
        src_ext = os.path.splitext(file_storage.filename)[1].lower()
        out_fmt = resolve_output_format(src_ext, options)
        out_ext = "jpg" if out_fmt == "JPEG" else "png"
        out_mime = "image/jpeg" if out_fmt == "JPEG" else "image/png"

        with Image.open(io.BytesIO(raw_bytes)) as opened:
            exif_orientation = opened.getexif().get(274, 1)
            icc_profile = opened.info.get("icc_profile")
            dpi = opened.info.get("dpi")
            orig_img = ImageOps.exif_transpose(opened)
            orig_img.load()

        if _can_passthrough_raw(orig_size, src_ext, out_fmt, options, exif_orientation):
            out_w, out_h = orig_img.size
            has_transparency, transparent_percent = compute_transparency_stats(orig_img)
            encoded_bytes = raw_bytes
            del orig_img
        else:
            del raw_bytes
            with IMAGE_OP_SEMAPHORE:
                processed_img, encoded_bytes = process_pil_image(
                    orig_img,
                    options,
                    icc_profile=icc_profile,
                    dpi=dpi,
                    src_ext=src_ext,
                    orig_size=orig_size,
                )
            out_w, out_h = processed_img.size
            has_transparency, transparent_percent = compute_transparency_stats(processed_img)
            del processed_img

        elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
        return Response(
            encoded_bytes,
            mimetype=out_mime,
            headers={
                "Cache-Control": "no-store",
                "X-Orig-Size": str(orig_size),
                "X-Out-Format": out_fmt,
                "X-Out-Ext": out_ext,
                "X-Out-Width": str(out_w),
                "X-Out-Height": str(out_h),
                "X-Process-Ms": str(elapsed_ms),
                "X-Has-Transparency": "1" if has_transparency else "0",
                "X-Transparent-Percent": str(transparent_percent),
            },
        )
    except AIBackgroundNotReadyError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"Không thể xử lý ảnh: {exc}"}), 400


@app.route("/")
def index():
    os.makedirs(DEFAULT_OUTPUT_DIR, exist_ok=True)
    ai_status = get_ai_bg_status()
    return render_template(
        "index.html",
        default_output_dir=SERVER_BROWSE_ROOT or DEFAULT_OUTPUT_DIR,
        max_workers=MAX_WORKERS,
        enable_server_browse=ENABLE_SERVER_BROWSE,
        zip_ttl_minutes=round(ZIP_TTL_SECONDS / 60) if ZIP_TTL_SECONDS > 0 else 0,
        ai_bg_status=ai_status,
    )


@app.route("/api/browse", methods=["GET"])
def api_browse():
    """Directory browser API (only active when ENABLE_SERVER_BROWSE=true)."""
    if not ENABLE_SERVER_BROWSE:
        return jsonify({"error": "Chế độ duyệt thư mục máy chủ đang tắt để bảo mật."}), 403

    req_path = request.args.get("path", "").strip()
    is_windows = os.name == "nt"
    shortcuts = get_quick_shortcuts()

    # If SERVER_BROWSE_ROOT is set, clamp browsing strictly inside it
    if SERVER_BROWSE_ROOT:
        if not req_path or req_path == "__DRIVES__":
            req_path = SERVER_BROWSE_ROOT
    elif is_windows and (req_path == "" or req_path == "__DRIVES__"):
        return jsonify(
            {
                "is_windows": True,
                "at_drives_root": True,
                "current_path": "",
                "parent_path": None,
                "directories": get_windows_drives(),
                "image_count": 0,
                "shortcuts": shortcuts,
            }
        )

    if not req_path:
        req_path = "/"
    elif is_windows and len(req_path) == 2 and req_path[1] == ":":
        req_path = req_path + "\\"

    target = os.path.abspath(req_path)
    if not is_path_within_browse_root(target):
        return jsonify({"error": "Đường dẫn nằm ngoài thư mục cho phép trên máy chủ."}), 403
    if not os.path.exists(target) or not os.path.isdir(target):
        return jsonify({"error": f"Thư mục không tồn tại: {target}"}), 400

    directories: List[Dict[str, str]] = []
    image_count = 0
    try:
        entries = list(os.scandir(target))
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    directories.append({"name": entry.name, "path": entry.path})
                elif entry.is_file(follow_symlinks=False):
                    if os.path.splitext(entry.name)[1].lower() in SUPPORTED_EXTENSIONS:
                        image_count += 1
            except OSError:
                continue
        directories.sort(key=lambda d: d["name"].lower())
    except PermissionError:
        return jsonify({"error": f"Không có quyền truy cập thư mục: {target}"}), 403
    except OSError as exc:
        return jsonify({"error": f"Không thể đọc thư mục: {exc}"}), 400

    parent = os.path.dirname(target)
    if SERVER_BROWSE_ROOT:
        if os.path.realpath(target) == SERVER_BROWSE_ROOT or not is_path_within_browse_root(parent):
            parent_path: Optional[str] = None
        else:
            parent_path = parent
    elif is_windows and parent == target:
        parent_path = "__DRIVES__"
    elif parent == target:
        parent_path = None
    else:
        parent_path = parent

    return jsonify(
        {
            "is_windows": is_windows and not bool(SERVER_BROWSE_ROOT),
            "at_drives_root": False,
            "current_path": target,
            "parent_path": parent_path,
            "directories": directories,
            "image_count": image_count,
            "shortcuts": shortcuts,
        }
    )


@app.route("/api/mkdir", methods=["POST"])
def api_mkdir():
    """Create a new subfolder inside an existing directory (only when ENABLE_SERVER_BROWSE=true)."""
    if not ENABLE_SERVER_BROWSE:
        return jsonify({"error": "Chế độ duyệt thư mục máy chủ đang tắt để bảo mật."}), 403

    payload = request.get_json(silent=True) or {}
    parent_path = str(payload.get("parent_path", "")).strip()
    folder_name = sanitize_filename(str(payload.get("folder_name", "")).strip(), fallback="")

    if not parent_path or not os.path.isdir(parent_path):
        return jsonify({"error": "Thư mục cha không hợp lệ."}), 400
    if not is_path_within_browse_root(parent_path):
        return jsonify({"error": "Thư mục nằm ngoài vùng cho phép."}), 403
    if not folder_name:
        return jsonify({"error": "Tên thư mục mới không hợp lệ."}), 400

    new_path = os.path.join(os.path.abspath(parent_path), folder_name)
    if not is_path_within_browse_root(new_path):
        return jsonify({"error": "Thư mục nằm ngoài vùng cho phép."}), 403
    try:
        os.makedirs(new_path, exist_ok=True)
    except OSError as exc:
        return jsonify({"error": f"Không thể tạo thư mục: {exc}"}), 400

    return jsonify({"path": new_path, "name": folder_name})


@app.route("/api/scan-folder", methods=["POST"])
def api_scan_folder():
    """Scan a shared server directory for images (only when ENABLE_SERVER_BROWSE=true)."""
    if not ENABLE_SERVER_BROWSE:
        return jsonify({"error": "Chế độ duyệt thư mục máy chủ đang tắt để bảo mật."}), 403

    payload = request.get_json(silent=True) or {}
    folder_path = str(payload.get("folder_path", "")).strip()
    include_subfolders = parse_bool(payload.get("include_subfolders"), default=False)

    if not folder_path or not os.path.isdir(folder_path):
        return jsonify({"error": "Thư mục nguồn không tồn tại trên máy chủ."}), 400
    if not is_path_within_browse_root(folder_path):
        return jsonify({"error": "Thư mục nằm ngoài vùng cho phép."}), 403

    found = scan_image_files(folder_path, include_subfolders=include_subfolders)
    total_size = sum(item[2] for item in found)
    sample_files = [item[1] for item in found[:10]]
    sample_items = [{"name": item[1], "path": item[0]} for item in found[:50]]

    return jsonify(
        {
            "folder_path": os.path.abspath(folder_path),
            "total_files": len(found),
            "total_size": total_size,
            "sample_files": sample_files,
            "sample_items": sample_items,
        }
    )


@app.route("/api/preview", methods=["POST"])
def api_preview():
    """
    Preview processing result (including background removal & edge smoothing) on a single sample image
    without touching disk, returning both original and processed image data URLs + transparency stats.
    """
    t0 = time.perf_counter()
    try:
        if request.content_type and "multipart/form-data" in request.content_type:
            file_storage = request.files.get("file")
            if not file_storage or not file_storage.filename:
                return jsonify({"error": "Không có file ảnh mẫu để xem trước."}), 400
            raw_bytes = file_storage.read()
            if not raw_bytes:
                return jsonify({"error": "File ảnh mẫu bị rỗng."}), 400
            orig_size = len(raw_bytes)
            options = extract_processing_options(request.form)
            src_name = os.path.basename(file_storage.filename)
            with Image.open(io.BytesIO(raw_bytes)) as opened:
                exif_orientation = opened.getexif().get(274, 1)
                icc_profile = opened.info.get("icc_profile")
                dpi = opened.info.get("dpi")
                orig_img = ImageOps.exif_transpose(opened)
                orig_img.load()
        else:
            if not ENABLE_SERVER_BROWSE:
                return jsonify({"error": "Chế độ đọc file từ máy chủ đang tắt."}), 403
            payload = request.get_json(silent=True) or {}
            source_file = str(payload.get("source_file", "")).strip()
            if not source_file or not os.path.isfile(source_file):
                return jsonify({"error": "Không tìm thấy file ảnh mẫu trên máy chủ."}), 400
            if not is_path_within_browse_root(source_file):
                return jsonify({"error": "File nằm ngoài thư mục cho phép."}), 403
            ext = os.path.splitext(source_file)[1].lower()
            if ext not in SUPPORTED_EXTENSIONS:
                return jsonify({"error": "Định dạng file mẫu không được hỗ trợ."}), 400
            with open(source_file, "rb") as raw_fp:
                raw_bytes = raw_fp.read()
            orig_size = len(raw_bytes)
            options = extract_processing_options(payload)
            src_name = os.path.basename(source_file)
            with Image.open(io.BytesIO(raw_bytes)) as opened:
                exif_orientation = opened.getexif().get(274, 1)
                icc_profile = opened.info.get("icc_profile")
                dpi = opened.info.get("dpi")
                orig_img = ImageOps.exif_transpose(opened)
                orig_img.load()

        orig_w, orig_h = orig_img.size
        orig_data_url = encode_original_for_preview(orig_img)
        src_ext = os.path.splitext(src_name)[1].lower()
        fmt = resolve_output_format(src_ext, options)
        mime = "image/jpeg" if fmt == "JPEG" else "image/png"

        if _can_passthrough_raw(orig_size, src_ext, fmt, options, exif_orientation):
            processed_img = orig_img
            encoded_bytes = raw_bytes
        else:
            processed_img, encoded_bytes = process_pil_image(
                orig_img.copy(),
                options,
                icc_profile=icc_profile,
                dpi=dpi,
                src_ext=src_ext,
                orig_size=orig_size,
            )
        out_w, out_h = processed_img.size
        has_transparency, transparent_percent = compute_transparency_stats(processed_img)

        # Keep exact encoded preview payload when already compact (so user sees true compressed quality),
        # only thumbnail huge uncompressed PNGs (> 1.5 MB and > 1400 px) to keep preview snappy.
        preview_display_bytes = encoded_bytes
        if max(out_w, out_h) > 1400 and len(encoded_bytes) > 1_500_000:
            disp_img = processed_img.copy()
            disp_img.thumbnail((1400, 1400), Image.Resampling.LANCZOS)
            disp_buf = io.BytesIO()
            if fmt == "JPEG":
                disp_img.convert("RGB").save(disp_buf, format="JPEG", quality=85)
            else:
                disp_img.save(disp_buf, format="PNG", compress_level=1)
            preview_display_bytes = disp_buf.getvalue()
            disp_buf.close()

        preview_b64 = base64.b64encode(preview_display_bytes).decode("ascii")
        elapsed_ms = int(round((time.perf_counter() - t0) * 1000))

        return jsonify(
            {
                "src_name": src_name,
                "orig_width": orig_w,
                "orig_height": orig_h,
                "orig_size": orig_size,
                "out_width": out_w,
                "out_height": out_h,
                "output_format": fmt,
                "output_size": len(encoded_bytes),
                "has_transparency": has_transparency,
                "transparent_percent": transparent_percent,
                "ms": elapsed_ms,
                "orig_data_url": orig_data_url,
                "preview_data_url": f"data:{mime};base64,{preview_b64}",
            }
        )
    except AIBackgroundNotReadyError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"Không thể tạo ảnh xem trước: {exc}"}), 400


@app.route("/api/process/upload", methods=["POST"])
def api_process_upload():
    """Accept uploaded images/folder from the user's browser, save to tempfile.mkdtemp(), and process."""
    uploaded_files = request.files.getlist("files")
    valid_uploads = [f for f in uploaded_files if f and f.filename]
    if not valid_uploads:
        return jsonify({"error": "Vui lòng chọn ít nhất 1 file ảnh để tải lên."}), 400

    requested_output_dir = request.form.get("output_dir", "").strip()
    save_to_server = ENABLE_SERVER_BROWSE and bool(requested_output_dir)
    if save_to_server and not is_path_within_browse_root(requested_output_dir):
        return jsonify({"error": "Thư mục lưu nằm ngoài vùng cho phép trên máy chủ."}), 403

    output_dir = requested_output_dir if save_to_server else DEFAULT_OUTPUT_DIR
    zip_name_raw = request.form.get("zip_name", "").strip()
    options = extract_processing_options(request.form)

    if options["remove_bg"] and options["bg_mode"] == "ai":
        ai_status = get_ai_bg_status()
        if not ai_status["available"]:
            return jsonify({"error": ai_status["message"]}), 400

    job_id = uuid.uuid4().hex
    temp_dir = tempfile.mkdtemp(prefix="imgbatch_")
    try:
        zip_path, zip_filename = build_zip_output_path(
            output_dir,
            zip_name_raw,
            job_id=job_id,
            isolated_temp=not save_to_server,
        )
        saved_items: List[Tuple[str, str]] = []

        for idx, file_storage in enumerate(valid_uploads):
            orig_name = os.path.basename(file_storage.filename)
            ext = os.path.splitext(orig_name)[1].lower()
            temp_file_path = os.path.join(temp_dir, f"{idx:06d}{ext}")
            file_storage.save(temp_file_path)
            saved_items.append((temp_file_path, orig_name))

        out_ext = format_to_ext(options["output_format"])
        keep_jpg = (not options["remove_bg"]) and bool(options.get("keep_jpg_format", True))
        tasks = allocate_unique_output_names(saved_items, out_ext, keep_jpg_format=keep_jpg)

        job = ProcessingJob(
            job_id=job_id,
            total=len(tasks),
            zip_path=zip_path,
            zip_filename=zip_filename,
            auto_cleanup_zip=not save_to_server,
        )
        register_job(job)

        thread = threading.Thread(
            target=run_batch_job,
            args=(job, tasks, options, temp_dir),
            daemon=True,
        )
        thread.start()

        return jsonify(
            {
                "job_id": job_id,
                "total": len(tasks),
                "zip_path": zip_path if save_to_server else "",
                "zip_filename": zip_filename,
            }
        )
    except Exception as exc:
        shutil.rmtree(temp_dir, ignore_errors=True)
        return jsonify({"error": f"Không thể khởi tạo tiến trình: {exc}"}), 500


@app.route("/api/process/folder", methods=["POST"])
def api_process_folder():
    """Optional Admin mode: Process images directly from a mounted shared folder on the server."""
    if not ENABLE_SERVER_BROWSE:
        return jsonify({"error": "Chế độ xử lý trực tiếp thư mục máy chủ đang tắt để bảo mật."}), 403

    payload = request.get_json(silent=True) or {}
    source_dir = str(payload.get("source_dir", "")).strip()
    include_subfolders = parse_bool(payload.get("include_subfolders"), default=False)
    requested_output_dir = str(payload.get("output_dir", "")).strip()
    save_to_server = bool(requested_output_dir)
    output_dir = requested_output_dir if save_to_server else DEFAULT_OUTPUT_DIR
    zip_name_raw = str(payload.get("zip_name", "")).strip()

    if not source_dir or not os.path.isdir(source_dir):
        return jsonify({"error": "Thư mục nguồn không tồn tại trên máy chủ."}), 400
    if not is_path_within_browse_root(source_dir):
        return jsonify({"error": "Thư mục nguồn nằm ngoài vùng cho phép."}), 403
    if save_to_server and not is_path_within_browse_root(output_dir):
        return jsonify({"error": "Thư mục lưu nằm ngoài vùng cho phép."}), 403

    found = scan_image_files(source_dir, include_subfolders=include_subfolders)
    if not found:
        return jsonify(
            {"error": "Không tìm thấy ảnh hợp lệ (.jpg, .jpeg, .png, .webp, .bmp) trong thư mục nguồn."}
        ), 400

    options = extract_processing_options(payload)
    if options["remove_bg"] and options["bg_mode"] == "ai":
        ai_status = get_ai_bg_status()
        if not ai_status["available"]:
            return jsonify({"error": ai_status["message"]}), 400
    job_id = uuid.uuid4().hex
    try:
        zip_path, zip_filename = build_zip_output_path(
            output_dir,
            zip_name_raw,
            job_id=job_id,
            isolated_temp=not save_to_server,
        )
    except Exception as exc:
        return jsonify({"error": f"Không thể truy cập/tạo thư mục lưu ZIP: {exc}"}), 400

    out_ext = format_to_ext(options["output_format"])
    keep_jpg = (not options["remove_bg"]) and bool(options.get("keep_jpg_format", True))
    tasks = allocate_unique_output_names([(p, disp) for p, disp, _ in found], out_ext, keep_jpg_format=keep_jpg)

    job = ProcessingJob(
        job_id=job_id,
        total=len(tasks),
        zip_path=zip_path,
        zip_filename=zip_filename,
        auto_cleanup_zip=not save_to_server,
    )
    register_job(job)

    thread = threading.Thread(
        target=run_batch_job,
        args=(job, tasks, options, None),
        daemon=True,
    )
    thread.start()

    return jsonify(
        {
            "job_id": job_id,
            "total": len(tasks),
            "zip_path": zip_path if save_to_server else "",
            "zip_filename": zip_filename,
        }
    )


@app.route("/api/progress/<job_id>", methods=["GET"])
def api_progress(job_id: str):
    """Server-Sent Events endpoint streaming real-time progress and logs."""
    job = get_job(job_id)
    if not job:
        return jsonify({"error": "Không tìm thấy tiến trình."}), 404

    def event_stream():
        cursor = 0
        while True:
            with job.condition:
                while cursor >= len(job.events) and not job.finished:
                    notified = job.condition.wait(timeout=15.0)
                    if not notified and cursor >= len(job.events) and not job.finished:
                        # Send SSE comment heartbeat to keep LAN/mobile connections alive
                        break

                batch = job.events[cursor:]
                cursor += len(batch)
                is_done = job.finished and cursor >= len(job.events)

            if not batch:
                if is_done:
                    break
                yield ": keepalive\n\n"
                continue

            for item in batch:
                event_name = item["event"]
                data_json = json.dumps(item["data"], ensure_ascii=False)
                yield f"event: {event_name}\ndata: {data_json}\n\n"

            if is_done:
                break

    return Response(
        event_stream(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@app.route("/api/download/<job_id>", methods=["GET"])
def api_download(job_id: str):
    """Download the generated ZIP file to any client device on the LAN."""
    job = get_job(job_id)
    if not job:
        return jsonify({"error": "File ZIP không tồn tại hoặc đã bị xóa."}), 404
    if not job.finished:
        return jsonify({"error": "Tiến trình đang xử lý, file ZIP chưa sẵn sàng."}), 409
    if not os.path.isfile(job.zip_path):
        return jsonify({"error": "File ZIP không tồn tại hoặc đã bị xóa."}), 404

    return send_file(
        job.zip_path,
        as_attachment=True,
        download_name=job.zip_filename,
        mimetype="application/zip",
    )


@app.route("/api/job/<job_id>/files", methods=["GET"])
def api_job_files(job_id: str):
    """List processed image entries inside the generated ZIP file (paginated) for visual inspection."""
    job = get_job(job_id)
    if not job:
        return jsonify({"error": "File ZIP không tồn tại hoặc đã bị xóa."}), 404
    if not job.finished:
        return jsonify({"error": "Tiến trình đang xử lý, vui lòng đợi hoàn tất."}), 409
    if not os.path.isfile(job.zip_path):
        return jsonify({"error": "File ZIP không tồn tại hoặc đã bị xóa."}), 404

    page = max(1, parse_int_clamped(request.args.get("page"), default=1, min_val=1, max_val=100000))
    per_page = parse_int_clamped(request.args.get("per_page"), default=24, min_val=6, max_val=60)

    try:
        with zipfile.ZipFile(job.zip_path, "r") as zf:
            infos = [info for info in zf.infolist() if not info.is_dir()]
    except Exception as exc:
        return jsonify({"error": f"Không thể đọc danh sách ảnh trong ZIP: {exc}"}), 500

    total = len(infos)
    total_pages = max(1, math.ceil(total / per_page))
    page = min(page, total_pages)
    start = (page - 1) * per_page
    slice_infos = infos[start : start + per_page]

    files = [
        {
            "name": info.filename,
            "size": info.file_size,
            "url": f"/api/job/{job_id}/image/{quote(info.filename)}",
        }
        for info in slice_infos
    ]

    return jsonify(
        {
            "job_id": job_id,
            "zip_filename": job.zip_filename,
            "total": total,
            "page": page,
            "per_page": per_page,
            "total_pages": total_pages,
            "files": files,
        }
    )


@app.route("/api/job/<job_id>/image/<path:filename>", methods=["GET"])
def api_job_image(job_id: str, filename: str):
    """Stream one processed image directly from the generated ZIP archive for inspection."""
    job = get_job(job_id)
    if not job:
        return jsonify({"error": "File ZIP không tồn tại."}), 404
    if not job.finished:
        return jsonify({"error": "Tiến trình đang xử lý, vui lòng đợi hoàn tất."}), 409
    if not os.path.isfile(job.zip_path):
        return jsonify({"error": "File ZIP không tồn tại."}), 404

    ext = os.path.splitext(filename)[1].lower()
    mime_map = {
        ".png": "image/png",
        ".webp": "image/webp",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
    }
    mimetype = mime_map.get(ext, "application/octet-stream")

    try:
        with zipfile.ZipFile(job.zip_path, "r") as zf:
            try:
                data = zf.read(filename)
            except KeyError:
                return jsonify({"error": "Không tìm thấy ảnh trong ZIP."}), 404
    except Exception as exc:
        return jsonify({"error": f"Không thể đọc ảnh từ ZIP: {exc}"}), 500

    return Response(
        data,
        mimetype=mimetype,
        headers={"Cache-Control": "private, max-age=300"},
    )


# ---------------------------------------------------------------------------
# Entry Point
# ---------------------------------------------------------------------------


def print_startup_banner(port: int = 8686) -> None:
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    lan_ips = get_lan_ips()
    sep = "=" * 62
    print(f"\n{sep}")
    print("  BATCH IMAGE STUDIO — Xử lý ảnh hàng loạt tốc độ cao (LAN)")
    print(f"{sep}")
    print(f"  * Localhost : http://127.0.0.1:{port}")
    if lan_ips:
        for ip in lan_ips:
            print(f"  * Mạng LAN  : http://{ip}:{port}")
    else:
        print(f"  * Mạng LAN  : (Không phát hiện IP LAN, đang bind 0.0.0.0:{port})")
    ai_status = get_ai_bg_status()
    print(f"  * Luồng CPU : {MAX_WORKERS} workers (AI rembg: {AI_MAX_WORKERS} workers)")
    print(f"  * AI rembg  : {ai_status['message']}")
    print(f"  * Duyệt SV  : {'BẬT' if ENABLE_SERVER_BROWSE else 'TẮT (Chuẩn bảo mật Web/Docker)'}")
    print(f"  * Lưu tạm   : {DEFAULT_OUTPUT_DIR} (tự dọn sau {ZIP_TTL_SECONDS}s)")
    print(f"{sep}\n")


if __name__ == "__main__":
    os.makedirs(DEFAULT_OUTPUT_DIR, exist_ok=True)
    port = int(os.environ.get("PORT", "8686"))
    print_startup_banner(port=port)
    app.run(host="0.0.0.0", port=port, threaded=True, debug=False)
