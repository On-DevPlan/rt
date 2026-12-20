"""doc_crop 业务层：模型懒加载 + 权重自动下载 + 串行推理（全程内存，不存储上传内容）。"""
from __future__ import annotations

import base64
import logging
import threading
from pathlib import Path

import cv2
import numpy as np

from . import weights
from .pipeline import DocumentRectifier, RectifyResult, load_image_bytes

logger = logging.getLogger(__name__)

OVERLAY_PREVIEW_MAX_SIDE = 1600
JSON_JPEG_QUALITY = 90
DOWNLOAD_TIMEOUT_SEC = 90.0
MIN_IMAGE_SIDE = 160  # 短边下限（像素）：更小的图（缩略图/图标）不适合做纸边检测


class DocCropUnavailable(RuntimeError):
    """模型权重缺失 / 加载失败，裁剪模块暂不可用。"""


class InvalidImageError(ValueError):
    """上传内容为空、超限或不是可解码的图片。"""


def encode_jpeg(arr: np.ndarray, quality: int = 92) -> bytes | None:
    """BGR / 灰度 ndarray → JPEG 字节。"""
    ok, buf = cv2.imencode(".jpg", arr, [cv2.IMWRITE_JPEG_QUALITY, int(quality)])
    return buf.tobytes() if ok else None


def encode_data_url(arr: np.ndarray | None, quality: int = JSON_JPEG_QUALITY,
                    max_side: int | None = None) -> str | None:
    """ndarray → `data:image/jpeg;base64,...`（可选先等比缩到长边 ≤ max_side）。"""
    if arr is None:
        return None
    a = arr
    if max_side:
        h, w = a.shape[:2]
        s = max_side / float(max(h, w))
        if s < 1.0:
            a = cv2.resize(a, (max(1, round(w * s)), max(1, round(h * s))), interpolation=cv2.INTER_AREA)
    raw = encode_jpeg(a, quality)
    if raw is None:
        return None
    return "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")


def build_payload(res: RectifyResult, *, include_images: bool = True,
                  quality: int = JSON_JPEG_QUALITY) -> dict:
    """RectifyResult → 前端 / API 使用的扁平 JSON（见 schemas.RectifyResponse）。"""
    m = res.meta
    payload: dict = {
        "ok": bool(res.ok),
        "status": res.status,
        "message": res.message,
        "page_requested": m.get("page_requested"),
        "page": m.get("page"),
        "page_label": m.get("page_label"),
        "model": None,
        "elapsed_seconds": m.get("elapsed_seconds"),
        "dpi": m.get("dpi"),
        "width": None,
        "height": None,
        "aspect": None,
        "expected_aspect": None,
        "output_normalized": None,
        "corners": None,
        "skew_after_deg": None,
        "warnings": list(m.get("warnings") or []),
        "detect": None,
        "images": {"color": None, "enhanced": None, "overlay": None},
    }
    if not res.ok:
        return payload

    chosen = m["detect"]["chosen"]
    payload.update(
        model=chosen["model"],
        width=m["rectify"]["out_width"],
        height=m["rectify"]["out_height"],
        aspect=m["rectify"]["aspect_w_over_h"],
        expected_aspect=m["rectify"]["expected_w_over_h"],
        output_normalized=m["rectify"]["output_normalized"],
        corners=m["refine"]["quad"],
        skew_after_deg=m["quality"].get("skew_after_deg"),
        detect={
            "model": chosen["model"],
            "canvas": chosen["canvas"],
            "margin": chosen["margin"],
            "peaks": chosen["peaks"],
            "min_peak": chosen["min_peak"],
            "edge_support": chosen["edge_support"],
            "score": chosen["score"],
        },
    )
    if include_images:
        payload["images"] = {
            "color": encode_data_url(res.rectified_color, quality),
            "enhanced": encode_data_url(res.rectified_enhanced, quality),
            "overlay": encode_data_url(res.overlay, 85, max_side=OVERLAY_PREVIEW_MAX_SIDE),
        }
    return payload


class DocCropService:
    """无状态裁剪服务：只持有模型会话与推理锁，不保存任何上传图片 / 结果。"""

    def __init__(
        self,
        models_dir: str | Path,
        models: tuple[str, ...] | list[str] = weights.DEFAULT_MODELS,
        *,
        threads: int = 0,
        auto_download: bool = True,
        max_upload_bytes: int = 25 * 1024 * 1024,
        download_timeout: float = DOWNLOAD_TIMEOUT_SEC,
    ):
        self.models_dir = Path(models_dir)
        self.models = tuple(models)
        self.threads = int(threads)
        self.auto_download = bool(auto_download)
        self.max_upload_bytes = int(max_upload_bytes)
        self.download_timeout = float(download_timeout)

        self._engine: DocumentRectifier | None = None
        self._load_error: str | None = None
        self._lock = threading.Lock()

    # ---------------- 状态 ----------------
    def info(self) -> dict:
        available = [n for n in self.models if weights.is_present(self.models_dir, n)]
        missing = [n for n in self.models if n not in available]
        return {
            "ready": bool(available),
            "engine_loaded": self._engine is not None,
            "models": list(self.models),
            "available": available,
            "missing": missing,
            "models_dir": str(self.models_dir),
            "last_error": self._load_error,
        }

    # ---------------- 模型加载 ----------------
    def _ensure_engine(self) -> DocumentRectifier:
        if self._engine is not None:
            return self._engine
        with self._lock:
            if self._engine is not None:
                return self._engine
            missing = [n for n in self.models if n not in weights.MODEL_SPECS or not weights.is_present(self.models_dir, n)]
            if missing and self.auto_download:
                try:
                    self.models_dir.mkdir(parents=True, exist_ok=True)
                    report = weights.ensure_models(
                        self.models_dir, missing, timeout=self.download_timeout, retries=3,
                        log=lambda msg: logger.warning("%s", msg),
                    )
                    if not weights.ok_values(report):
                        self._load_error = f"模型下载失败: {report}"
                except Exception as exc:  # noqa: BLE001 — 目录不可写等环境问题
                    self._load_error = f"模型下载异常: {exc}"
                    logger.exception("doc_crop 权重下载异常")
            try:
                engine = DocumentRectifier(self.models_dir, self.models, threads=self.threads)
            except Exception as exc:  # noqa: BLE001 — 缺文件 / onnxruntime 加载失败
                self._load_error = str(exc)
                raise DocCropUnavailable(f"裁剪模型不可用：{exc}") from exc
            self._engine = engine
            self._load_error = None
            return engine

    def warmup(self) -> None:
        """后台预热：提前加载模型（必要时下载权重）。失败只记日志，不影响其他模块。"""
        try:
            engine = self._ensure_engine()
            logger.info("doc_crop 模型已就绪: %s -> %s", self.models_dir, engine.model_names)
        except Exception as exc:  # noqa: BLE001
            logger.warning("doc_crop 预热失败（首次请求时会重试）: %s", exc)

    # ---------------- 主流程 ----------------
    def process(self, data: bytes, *, page: str = "auto", dpi: int = 300,
                deskew: bool = True, enhance: bool = True, rotate: str = "auto") -> RectifyResult:
        """上传字节 → 检测/拉正/增强。全程内存处理，不落盘。"""
        """上传字节 → 检测/拉正/增强。全程内存处理，不落盘。"""
        if not data:
            raise InvalidImageError("空文件")
        if len(data) > self.max_upload_bytes:
            raise InvalidImageError(f"文件过大（>{self.max_upload_bytes // (1024 * 1024)}MB）")
        try:
            img = load_image_bytes(data)
        except ValueError as exc:
            raise InvalidImageError(str(exc)) from exc
        if min(img.shape[:2]) < MIN_IMAGE_SIDE:
            raise InvalidImageError(f"图片分辨率过低（短边至少 {MIN_IMAGE_SIDE}px）")
        engine = self._ensure_engine()
        # CPU 密集：2C 小机器上一张图串行跑（onnxruntime 内部已多线程），避免并发把内存/CPU 打满
        with self._lock:
            return engine.process(img, dpi=dpi, deskew=deskew, rotate=rotate,
                                  enhance=enhance, page=page)