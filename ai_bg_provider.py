"""
AI Offline Background Removal Provider powered by `rembg` (ONNX Runtime CPU).

- Lưu toàn bộ model `.onnx` trong `U2NET_HOME` (mặc định `<BASE_DIR>/models`, trong Docker là `/app/models`).
- Khi `AI_ALLOW_DOWNLOAD=true` (mặc định): tự tải model 1 lần ở lần đầu sử dụng, các lần sau chạy 100% offline.
- Khi `AI_ALLOW_DOWNLOAD=false`: chế độ offline tuyệt đối cho server công ty không Internet (chỉ dùng model `.onnx` có sẵn trong `models/`).
- Chỉ lấy soft alpha mask (`only_mask=True`) từ `rembg` để kết hợp với bộ Color Guided Filter + Foreground Color Decontamination
  trong `app.py` (viền mịn, hết lem trắng/đen và nhanh hơn `alpha_matting` mặc định của rembg trên CPU).
"""

import importlib.util
import os
import threading
from collections import OrderedDict
from typing import Any, Dict, List, Optional

import numpy as np
from PIL import Image

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_AI_MODEL_DIR = os.path.abspath(
    os.environ.get("U2NET_HOME", "").strip()
    or os.environ.get("AI_MODEL_DIR", "").strip()
    or os.path.join(BASE_DIR, "models")
)

# Đảm bảo rembg luôn đọc/lưu model vào đúng thư mục models/ của dự án
os.environ.setdefault("U2NET_HOME", DEFAULT_AI_MODEL_DIR)

AI_ALLOW_DOWNLOAD = os.environ.get("AI_ALLOW_DOWNLOAD", "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)

SUPPORTED_AI_MODELS: List[Dict[str, Any]] = [
    {
        "id": "isnet-general-use",
        "label": "IS-Net General (Khuyên dùng)",
        "desc": "Cân bằng tốt nhất cho ảnh sản phẩm & vật thể màu trắng trên nền trắng (~176 MB).",
        "size_mb": 176,
        "filenames": ("isnet-general-use.onnx",),
    },
    {
        "id": "birefnet-general-lite",
        "label": "BiRefNet Lite (Đẹp nhất)",
        "desc": "Tách chuẩn studio, giữ tốt chi tiết mảnh/tóc/kính nhưng chạy chậm hơn (~214 MB).",
        "size_mb": 214,
        "filenames": (
            "birefnet-general-lite.onnx",
            "BiRefNet-general-bb_swin_v1_tiny-epoch_232.onnx",
        ),
    },
    {
        "id": "silueta",
        "label": "Silueta (Nhanh)",
        "desc": "Nhẹ & nhanh cho lô hàng trăm ảnh, độ chính xác tốt (~43 MB).",
        "size_mb": 43,
        "filenames": ("silueta.onnx",),
    },
    {
        "id": "u2netp",
        "label": "U2Net-P (Siêu nhẹ)",
        "desc": "Model nhỏ nhất (~5 MB), chạy CPU cực nhanh cho lô lớn.",
        "size_mb": 5,
        "filenames": ("u2netp.onnx",),
    },
]

SUPPORTED_AI_MODEL_MAP: Dict[str, Dict[str, Any]] = {m["id"]: m for m in SUPPORTED_AI_MODELS}

_env_default_model = os.environ.get("REMBG_MODEL", "isnet-general-use").strip().lower()
DEFAULT_AI_MODEL = (
    _env_default_model if _env_default_model in SUPPORTED_AI_MODEL_MAP else "isnet-general-use"
)

_MAX_CACHED_SESSIONS = 2
_SESSION_LOCK = threading.Lock()
_SESSION_CACHE: "OrderedDict[str, Any]" = OrderedDict()

try:
    _env_ai_conc = int(os.environ.get("AI_MAX_WORKERS", "1"))
except ValueError:
    _env_ai_conc = 1
_AI_INFERENCE_SEMAPHORE = threading.Semaphore(max(1, _env_ai_conc))


class AIBackgroundNotReadyError(RuntimeError):
    """Raised when bg_mode='ai' is requested while rembg or model files are unavailable."""


def validate_ai_model(model_name: Optional[str]) -> str:
    """Normalize and validate requested rembg model ID."""
    candidate = (model_name or "").strip().lower()
    if candidate in SUPPORTED_AI_MODEL_MAP:
        return candidate
    return DEFAULT_AI_MODEL


def _find_cached_model_file(model_id: str) -> str:
    """Check whether the .onnx weights for model_id already exist in DEFAULT_AI_MODEL_DIR."""
    if not os.path.isdir(DEFAULT_AI_MODEL_DIR):
        return ""
    meta = SUPPORTED_AI_MODEL_MAP.get(model_id)
    expected_names = meta["filenames"] if meta else (f"{model_id}.onnx",)
    expected_lower = {name.lower() for name in expected_names}
    try:
        for entry in os.scandir(DEFAULT_AI_MODEL_DIR):
            if entry.is_file() and entry.name.lower() in expected_lower:
                return entry.path
    except OSError:
        pass
    return ""


def get_ai_bg_status() -> Dict[str, Any]:
    """Return live readiness status of rembg AI background removal and local model cache."""
    rembg_installed = importlib.util.find_spec("rembg") is not None
    onnxruntime_installed = importlib.util.find_spec("onnxruntime") is not None
    runtime_ready = rembg_installed and onnxruntime_installed

    models_info: List[Dict[str, Any]] = []
    cached_count = 0
    for m in SUPPORTED_AI_MODELS:
        cached_path = _find_cached_model_file(m["id"])
        is_cached = bool(cached_path)
        if is_cached:
            cached_count += 1
        models_info.append(
            {
                "id": m["id"],
                "label": m["label"],
                "desc": m["desc"],
                "size_mb": m["size_mb"],
                "cached": is_cached,
            }
        )

    available = bool(runtime_ready and (AI_ALLOW_DOWNLOAD or cached_count > 0))

    if available:
        status = "ready"
        if cached_count > 0:
            message = f"AI rembg sẵn sàng ({cached_count} model đã lưu offline tại {DEFAULT_AI_MODEL_DIR})."
        else:
            message = "AI rembg sẵn sàng (model sẽ tự tải 1 lần vào thư mục models/ ở lượt đầu tiên)."
    elif not rembg_installed or not onnxruntime_installed:
        status = "missing_runtime"
        message = (
            "Chưa cài thư viện rembg[cpu] / onnxruntime. "
            "Hãy chạy lại `docker compose up -d --build` hoặc `pip install -r requirements.txt`."
        )
    else:
        status = "missing_model"
        message = (
            f"Đang tắt tải mạng (AI_ALLOW_DOWNLOAD=false) và chưa có file .onnx trong {DEFAULT_AI_MODEL_DIR}."
        )

    return {
        "available": available,
        "status": status,
        "provider": "rembg",
        "rembg_installed": rembg_installed,
        "onnxruntime_installed": onnxruntime_installed,
        "allow_download": AI_ALLOW_DOWNLOAD,
        "default_model": DEFAULT_AI_MODEL,
        "model_dir": DEFAULT_AI_MODEL_DIR,
        "cached_count": cached_count,
        "models": models_info,
        "message": message,
    }


def is_ai_bg_available() -> bool:
    return bool(get_ai_bg_status()["available"])


def ensure_ai_session_ready(model_name: Optional[str] = None) -> Any:
    """
    Load (or retrieve from LRU cache) a rembg ONNX InferenceSession for `model_name`.
    Thread-safe: only one thread initializes/downloads a model at a time.
    """
    model_id = validate_ai_model(model_name)

    with _SESSION_LOCK:
        if model_id in _SESSION_CACHE:
            _SESSION_CACHE.move_to_end(model_id)
            return _SESSION_CACHE[model_id]

        if importlib.util.find_spec("rembg") is None or importlib.util.find_spec("onnxruntime") is None:
            raise AIBackgroundNotReadyError(get_ai_bg_status()["message"])

        cached_path = _find_cached_model_file(model_id)
        if not cached_path and not AI_ALLOW_DOWNLOAD:
            raise AIBackgroundNotReadyError(
                f"Không tìm thấy model '{model_id}' trong {DEFAULT_AI_MODEL_DIR} "
                f"(AI_ALLOW_DOWNLOAD=false). Hãy chép file .onnx vào thư mục models/ hoặc bật AI_ALLOW_DOWNLOAD=true."
            )

        os.makedirs(DEFAULT_AI_MODEL_DIR, exist_ok=True)
        os.environ["U2NET_HOME"] = DEFAULT_AI_MODEL_DIR

        import onnxruntime as ort
        from rembg import new_session

        sess_opts = ort.SessionOptions()
        cpu_count = os.cpu_count() or 4
        try:
            env_intra = int(os.environ.get("AI_INTRA_THREADS", "0"))
        except ValueError:
            env_intra = 0
        sess_opts.intra_op_num_threads = env_intra if env_intra > 0 else max(1, min(cpu_count, 4))
        sess_opts.inter_op_num_threads = 1

        try:
            session = new_session(
                model_name=model_id,
                providers=["CPUExecutionProvider"],
                sess_opts=sess_opts,
            )
        except Exception as exc:
            raise AIBackgroundNotReadyError(
                f"Không thể khởi tạo/tải model AI '{model_id}': {exc}"
            ) from exc

        _SESSION_CACHE[model_id] = session
        while len(_SESSION_CACHE) > _MAX_CACHED_SESSIONS:
            _SESSION_CACHE.popitem(last=False)

        return session


def predict_ai_alpha(img: Image.Image, model_name: Optional[str] = None) -> np.ndarray:
    """
    Predict soft foreground alpha mask (float32 in [0.0, 1.0], shape (H, W)) using rembg.
    Returns only the soft mask so `app.py` can apply fast Color Guided Filter + Color Decontamination.
    Protected by _AI_INFERENCE_SEMAPHORE so concurrent LAN users never OOM Docker.
    """
    session = ensure_ai_session_ready(model_name)
    from rembg import remove as rembg_remove

    rgb_img = img.convert("RGB")
    with _AI_INFERENCE_SEMAPHORE:
        mask_img = rembg_remove(rgb_img, session=session, only_mask=True)
    if mask_img.mode != "L":
        mask_img = mask_img.convert("L")

    orig_w, orig_h = rgb_img.size
    if mask_img.size != (orig_w, orig_h):
        mask_img = mask_img.resize((orig_w, orig_h), Image.Resampling.BILINEAR)

    alpha = np.asarray(mask_img, dtype=np.float32) / 255.0
    return np.clip(alpha, 0.0, 1.0)
