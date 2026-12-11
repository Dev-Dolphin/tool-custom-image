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
from PIL import Image, ImageDraw, ImageFilter, ImageOps

# ---------------------------------------------------------------------------
# App & Request Configuration
# ---------------------------------------------------------------------------

SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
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
    ZIP_TTL_SECONDS = max(0, int(os.environ.get("ZIP_TTL_SECONDS", "3600")))
except ValueError:
    ZIP_TTL_SECONDS = 3600

MAX_STORED_JOBS = 100


class LargeFormRequest(Request):
    """Custom Flask Request allowing large batches (200-500+ images/upload)."""

    max_form_parts = 10000


app = Flask(__name__)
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


def allocate_unique_output_names(items: List[Tuple[str, str]], out_ext: str) -> List[Tuple[str, str, str]]:
    """
    Pre-assign deterministic, collision-free output filenames with _1, _2 suffixes.
    Input items: [(src_path, original_display_name), ...]
    Output: [(src_path, original_display_name, unique_output_name), ...]
    """
    used_lower = set()
    allocated: List[Tuple[str, str, str]] = []
    ext = out_ext.lower().lstrip(".")

    for src_path, display_name in items:
        base_file = os.path.basename(display_name)
        stem = sanitize_filename(os.path.splitext(base_file)[0], fallback="image")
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


def compute_target_size(
    orig_w: int,
    orig_h: int,
    target_w: Optional[int],
    target_h: Optional[int],
    keep_aspect: bool,
) -> Tuple[int, int]:
    if target_w is None and target_h is None:
        return orig_w, orig_h

    if keep_aspect:
        if target_w is not None and target_h is not None:
            scale = min(target_w / orig_w, target_h / orig_h)
            return max(1, round(orig_w * scale)), max(1, round(orig_h * scale))
        if target_w is not None:
            scale = target_w / orig_w
            return target_w, max(1, round(orig_h * scale))
        scale = target_h / orig_h
        return max(1, round(orig_w * scale)), target_h

    return (target_w or orig_w), (target_h or orig_h)


def remove_white_background(
    img: Image.Image,
    mode: str = "global",
    tolerance: int = 25,
    smooth_edges: bool = True,
    smooth_radius: float = 1.0,
) -> Image.Image:
    """
    Remove white background to transparent without AI.
    - mode == 'global': Fast NumPy vectorized filtering of all near-white pixels.
    - mode == 'edge': ImageDraw.floodfill from corners and outer edges to keep inner white details.
    - smooth_edges: Anti-aliasing alpha feathering + white fringe decontamination along edges.
    """
    rgba = img.convert("RGBA")
    arr = np.array(rgba, dtype=np.uint8)
    h, w = arr.shape[:2]

    tol = max(0, min(100, tolerance))
    cutoff = 255 - tol
    rgb = arr[:, :, :3]
    c_min = rgb.min(axis=2)
    c_max = rgb.max(axis=2)
    # Protect bright pastel foreground colors (e.g. cream, light pink/yellow) via neutral chroma check
    max_chroma = max(18, int(round(tol * 0.65)))
    near_white = (c_min >= cutoff) & ((c_max - c_min) <= max_chroma)

    if mode == "edge":
        # Candidate mask: 255 for near-white or already transparent, 0 for foreground
        candidate = near_white | (arr[:, :, 3] == 0)
        mask_arr = np.where(candidate, 255, 0).astype(np.uint8)
        mask_img = Image.fromarray(mask_arr).copy()
        px = mask_img.load()

        # Seed corners first, then scan all four outer edges
        if w > 0 and h > 0:
            corners = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]
            for x, y in corners:
                if px[x, y] == 255:
                    ImageDraw.floodfill(mask_img, (x, y), 128, thresh=0)

            for x in range(w):
                if px[x, 0] == 255:
                    ImageDraw.floodfill(mask_img, (x, 0), 128, thresh=0)
                if px[x, h - 1] == 255:
                    ImageDraw.floodfill(mask_img, (x, h - 1), 128, thresh=0)

            for y in range(1, h - 1):
                if px[0, y] == 255:
                    ImageDraw.floodfill(mask_img, (0, y), 128, thresh=0)
                if px[w - 1, y] == 255:
                    ImageDraw.floodfill(mask_img, (w - 1, y), 128, thresh=0)

        bg_mask = np.asarray(mask_img) == 128
    else:
        bg_mask = near_white

    alpha = arr[:, :, 3].copy()
    alpha[bg_mask] = 0

    if smooth_edges and smooth_radius > 0:
        alpha_img = Image.fromarray(alpha)
        blurred_img = alpha_img.filter(ImageFilter.GaussianBlur(radius=smooth_radius))
        blurred = np.asarray(blurred_img, dtype=np.float32)

        alpha_f = alpha.astype(np.float32)
        # Keep removed background strictly 0 and deep foreground untouched; smooth only the edge band
        new_alpha_f = np.minimum(alpha_f, blurred)

        # Gentle white-halo decontamination on semi-transparent edge pixels
        edge_band = (new_alpha_f > 0) & (new_alpha_f < 245)
        if np.any(edge_band):
            a_norm = np.clip(new_alpha_f[edge_band] / 255.0, 0.30, 1.0)[:, None]
            rgb_edge = arr[:, :, :3][edge_band].astype(np.float32)
            # Recover foreground color un-blended from white (255), blended at 75% strength
            dehalo_rgb = np.clip((rgb_edge - (1.0 - a_norm) * 255.0) / a_norm, 0.0, 255.0)
            arr[:, :, :3][edge_band] = np.clip(
                rgb_edge * 0.25 + dehalo_rgb * 0.75, 0.0, 255.0
            ).astype(np.uint8)

        alpha = np.clip(np.rint(new_alpha_f), 0, 255).astype(np.uint8)

    arr[:, :, 3] = alpha
    # Zero RGB on fully transparent pixels for better PNG/WEBP compression
    arr[alpha == 0, :3] = 0
    return Image.fromarray(arr)


def flatten_to_white_rgb(img: Image.Image) -> Image.Image:
    """Flatten any image with transparency onto a white RGB background (for JPEG output)."""
    has_alpha = (
        img.mode in ("RGBA", "LA", "PA")
        or (img.mode == "P" and "transparency" in img.info)
    )
    if has_alpha:
        rgba = img.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    if img.mode != "RGB":
        return img.convert("RGB")
    return img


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


def process_pil_image(
    img: Image.Image,
    options: Dict[str, Any],
    icc_profile: Any = None,
    dpi: Any = None,
) -> Tuple[Image.Image, bytes]:
    """Run resize, background removal, quality enhancement, and high-fidelity encoding."""
    icc_bytes = _valid_icc(icc_profile if icc_profile is not None else img.info.get("icc_profile"))
    dpi_tuple = _valid_dpi(dpi if dpi is not None else img.info.get("dpi"))

    # 2. Resize with LANCZOS if width/height provided
    orig_w, orig_h = img.size
    new_w, new_h = compute_target_size(
        orig_w,
        orig_h,
        options["width"],
        options["height"],
        options["keep_aspect"],
    )
    if (new_w, new_h) != (orig_w, orig_h):
        # Convert paletted images before LANCZOS for clean antialiasing
        if img.mode == "P":
            img = img.convert("RGBA" if "transparency" in img.info else "RGB")
        img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

    # 3. Output format & white background removal
    fmt = options["output_format"]
    if fmt == "JPEG":
        # JPEG does not support transparency: always disable bg removal and fill white on alpha
        img = flatten_to_white_rgb(img)
    else:
        if options["remove_bg"]:
            img = remove_white_background(
                img,
                mode=options["bg_mode"],
                tolerance=options["tolerance"],
                smooth_edges=options["smooth_edges"],
                smooth_radius=options["smooth_radius"],
            )
        else:
            if img.mode == "CMYK":
                img = img.convert("RGB")
            elif img.mode == "P" and "transparency" in img.info:
                img = img.convert("RGBA")
            elif img.mode not in ("RGB", "RGBA", "L", "LA"):
                img = img.convert("RGBA" if "A" in img.getbands() else "RGB")

    # 4. Optional non-AI quality enhancement (foreground-aware auto-enhance + RGB UnsharpMask)
    img = enhance_image_quality(
        img,
        sharpen=options.get("sharpen", "none"),
        auto_enhance=options.get("auto_enhance", False),
    )

    # 5. High-fidelity encode preserving ICC color profile and DPI
    buf = io.BytesIO()
    if fmt == "PNG":
        save_kwargs: Dict[str, Any] = {"format": "PNG", "compress_level": 3}
        if icc_bytes:
            save_kwargs["icc_profile"] = icc_bytes
        if dpi_tuple:
            save_kwargs["dpi"] = dpi_tuple
        img.save(buf, **save_kwargs)
    elif fmt == "WEBP":
        if options.get("webp_lossless", False):
            save_kwargs = {"format": "WEBP", "lossless": True, "quality": 80, "method": 4}
        else:
            save_kwargs = {
                "format": "WEBP",
                "quality": options.get("quality", 95),
                "method": 4,
            }
        if icc_bytes:
            save_kwargs["icc_profile"] = icc_bytes
        img.save(buf, **save_kwargs)
    else:
        q = options.get("quality", 95)
        # Use 4:4:4 full chroma subsampling at high quality (>=90) to prevent color bleeding on text/edges
        save_kwargs = {
            "format": "JPEG",
            "quality": q,
            "subsampling": 0 if q >= 90 else 2,
        }
        if icc_bytes:
            save_kwargs["icc_profile"] = icc_bytes
        if dpi_tuple:
            save_kwargs["dpi"] = dpi_tuple
        img.save(buf, **save_kwargs)

    data = buf.getvalue()
    buf.close()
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
    with Image.open(src_path) as opened:
        icc_profile = opened.info.get("icc_profile")
        dpi = opened.info.get("dpi")
        # 1. Auto-orient based on EXIF
        img = ImageOps.exif_transpose(opened)
        img.load()

    _, data = process_pil_image(img, options, icc_profile=icc_profile, dpi=dpi)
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

            # Bounded submission window prevents high RAM usage on thousands of files
            max_in_flight = MAX_WORKERS * 4
            task_iter = iter(tasks)
            in_flight = set()

            with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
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
        job.push_event(
            "fatal_error",
            {"error": f"Lỗi nghiêm trọng khi tạo file ZIP: {exc}"},
            finished=True,
        )
    finally:
        if temp_dir and os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)


def extract_processing_options(data: Dict[str, Any]) -> Dict[str, Any]:
    fmt = str(data.get("output_format", "PNG")).strip().upper()
    if fmt == "JPG":
        fmt = "JPEG"
    if fmt not in ("PNG", "WEBP", "JPEG"):
        fmt = "PNG"

    remove_bg = parse_bool(data.get("remove_bg"), default=False)
    if fmt == "JPEG":
        remove_bg = False

    bg_mode = str(data.get("bg_mode", "global")).strip().lower()
    if bg_mode not in ("global", "edge"):
        bg_mode = "global"

    sharpen = str(data.get("sharpen", "none")).strip().lower()
    if sharpen not in ("none", "light", "medium", "strong"):
        sharpen = "none"

    return {
        "width": parse_positive_int(data.get("width")),
        "height": parse_positive_int(data.get("height")),
        "keep_aspect": parse_bool(data.get("keep_aspect"), default=True),
        "output_format": fmt,
        "quality": parse_int_clamped(data.get("quality"), default=95, min_val=60, max_val=100),
        "webp_lossless": parse_bool(data.get("webp_lossless"), default=False),
        "sharpen": sharpen,
        "auto_enhance": parse_bool(data.get("auto_enhance"), default=False),
        "remove_bg": remove_bg,
        "bg_mode": bg_mode,
        "tolerance": parse_int_clamped(data.get("tolerance"), default=25, min_val=0, max_val=100),
        "smooth_edges": parse_bool(data.get("smooth_edges"), default=True),
        "smooth_radius": parse_float(data.get("smooth_radius"), default=1.0, min_val=0.0, max_val=3.0),
    }


def format_to_ext(output_format: str) -> str:
    return {"PNG": "png", "WEBP": "webp", "JPEG": "jpg"}.get(output_format, "png")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.route("/health", methods=["GET"])
def health():
    return jsonify(
        {
            "status": "ok",
            "workers": MAX_WORKERS,
            "server_browse_enabled": ENABLE_SERVER_BROWSE,
        }
    )


@app.route("/")
def index():
    os.makedirs(DEFAULT_OUTPUT_DIR, exist_ok=True)
    return render_template(
        "index.html",
        default_output_dir=SERVER_BROWSE_ROOT or DEFAULT_OUTPUT_DIR,
        max_workers=MAX_WORKERS,
        enable_server_browse=ENABLE_SERVER_BROWSE,
        zip_ttl_minutes=round(ZIP_TTL_SECONDS / 60) if ZIP_TTL_SECONDS > 0 else 0,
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
            options = extract_processing_options(request.form)
            src_name = os.path.basename(file_storage.filename)
            with Image.open(io.BytesIO(raw_bytes)) as opened:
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
            options = extract_processing_options(payload)
            src_name = os.path.basename(source_file)
            with Image.open(source_file) as opened:
                icc_profile = opened.info.get("icc_profile")
                dpi = opened.info.get("dpi")
                orig_img = ImageOps.exif_transpose(opened)
                orig_img.load()

        orig_w, orig_h = orig_img.size
        orig_data_url = encode_original_for_preview(orig_img)

        processed_img, encoded_bytes = process_pil_image(
            orig_img.copy(), options, icc_profile=icc_profile, dpi=dpi
        )
        out_w, out_h = processed_img.size
        has_transparency, transparent_percent = compute_transparency_stats(processed_img)

        # For huge full-res images, cap preview display payload while preserving exact stats
        preview_display_bytes = encoded_bytes
        fmt = options["output_format"]
        mime = {"PNG": "image/png", "WEBP": "image/webp", "JPEG": "image/jpeg"}[fmt]
        if max(out_w, out_h) > 1400:
            disp_img = processed_img.copy()
            disp_img.thumbnail((1400, 1400), Image.Resampling.LANCZOS)
            disp_buf = io.BytesIO()
            if fmt == "PNG":
                disp_img.save(disp_buf, format="PNG", compress_level=1)
            elif fmt == "WEBP":
                disp_img.save(disp_buf, format="WEBP", quality=88, method=2)
            else:
                disp_img.save(disp_buf, format="JPEG", quality=88)
            preview_display_bytes = disp_buf.getvalue()
            disp_buf.close()

        preview_b64 = base64.b64encode(preview_display_bytes).decode("ascii")
        elapsed_ms = int(round((time.perf_counter() - t0) * 1000))

        return jsonify(
            {
                "src_name": src_name,
                "orig_width": orig_w,
                "orig_height": orig_h,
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
        tasks = allocate_unique_output_names(saved_items, out_ext)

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
    tasks = allocate_unique_output_names([(p, disp) for p, disp, _ in found], out_ext)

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
    if not job or not os.path.isfile(job.zip_path):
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
    if not job or not os.path.isfile(job.zip_path):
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
    if not job or not os.path.isfile(job.zip_path):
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
            if filename not in zf.namelist():
                return jsonify({"error": "Không tìm thấy ảnh trong ZIP."}), 404
            data = zf.read(filename)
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
    print(f"  * Luồng CPU : {MAX_WORKERS} workers (ThreadPoolExecutor)")
    print(f"  * Duyệt SV  : {'BẬT' if ENABLE_SERVER_BROWSE else 'TẮT (Chuẩn bảo mật Web/Docker)'}")
    print(f"  * Lưu tạm   : {DEFAULT_OUTPUT_DIR} (tự dọn sau {ZIP_TTL_SECONDS}s)")
    print(f"{sep}\n")


if __name__ == "__main__":
    os.makedirs(DEFAULT_OUTPUT_DIR, exist_ok=True)
    port = int(os.environ.get("PORT", "8686"))
    print_startup_banner(port=port)
    app.run(host="0.0.0.0", port=port, threaded=True, debug=False)
