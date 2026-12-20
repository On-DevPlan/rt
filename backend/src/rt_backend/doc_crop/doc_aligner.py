"""DocAligner ONNX 文档四角检测（纯 onnxruntime + OpenCV，无需 PyTorch）。

模型：DocAligner 1.1.1（Apache-2.0, DocsaidLab）
      https://docsaid.org/en/models/docaligner
输出：4 张 128×128 角点热图（顺序 TL, TR, BR, BL，图像坐标系 y 向下）。

关键经验（本图实测）：
  当纸张铺满整幅画面时，模型直接推理几乎不出响应（热图峰值 < 0.05）。
  把图片 letterbox 到方形画布、四周留深色边框（让文档占画布 ~60–90%）后，
  同一模型的四个角点峰值能到 0.9 左右。因此这里对 画布尺寸 × 留边比例
  做一个小网格搜索，再结合“边的图像梯度支撑度”做候选筛选。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Sequence

import cv2
import numpy as np
import onnxruntime as ort

# 三个官方发布的 ONNX 变体：体积 / 速度 / 精度不同，热图输出尺寸一致
MODEL_FILES = {
    "lcnet100": "lcnet100_h_e_bifpn_256_fp32.onnx",          # 4.8 MB
    "fastvit_t8": "fastvit_t8_h_e_bifpn_256_fp32.onnx",      # 13.2 MB
    "fastvit_sa24": "fastvit_sa24_h_e_bifpn_256_fp32.onnx",  # 83.1 MB
}
# 各模型文件 SHA-256（与官方 catalog/SHA256SUMS.txt 一致）
MODEL_SHA256 = {
    "lcnet100": "f4117b786e3a18470f3865c93f3c2bd69d9b998edd60f385574a5c665e79594e",
    "fastvit_t8": "950070fd4a46e25d46db7c35d0ed77612d9063f70d4543c7c504f0da6a943a89",
    "fastvit_sa24": "7f9f5a8935b2eb22b3ee0245d34996063f54562df390d34714af2d76928695bc",
}

# 搜索网格：画布大小 × 留边比例（留边 = 每侧占画布的比例）
CANVAS_GRID = (1024, 1600)
MARGIN_GRID = (0.04, 0.08, 0.12, 0.20)
PAD_BG = (40, 40, 40)  # 深灰：与白纸反差大，模型在“纸上有背景”的分布内


@dataclass
class Detection:
    model: str
    canvas: int
    margin: float
    corners: np.ndarray          # (4,2) float32，原图像素坐标，顺序 TL,TR,BR,BL
    peaks: np.ndarray            # (4,) 各角热图峰值 = 置信度
    quad_area_ratio: float       # 四边形面积 / 图像面积
    edge_support: float          # 四条边沿线的梯度支撑度（0~1，越高越像真实纸边）
    score: float                 # 综合得分
    meta: dict = field(default_factory=dict)

    @property
    def min_peak(self) -> float:
        return float(self.peaks.min())


def _letterbox(img: np.ndarray, canvas: int, margin: float, bg=PAD_BG):
    """把任意长宽比图片等比缩放进方形画布中央，四周填充深色背景。"""
    h, w = img.shape[:2]
    s = min(canvas * (1 - 2 * margin) / w, canvas * (1 - 2 * margin) / h)
    sw, sh = max(1, round(w * s)), max(1, round(h * s))
    resized = cv2.resize(img, (sw, sh), interpolation=cv2.INTER_AREA)
    out = np.full((canvas, canvas, 3), bg, np.uint8)
    x0, y0 = (canvas - sw) // 2, (canvas - sh) // 2
    out[y0:y0 + sh, x0:x0 + sw] = resized
    return out, s, x0, y0


def _grad_map(img_bgr: np.ndarray):
    """平滑后的灰度梯度（用于给候选四边形的边打分 / 边缘精修）。"""
    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
    g = cv2.GaussianBlur(gray, (0, 0), 2.0).astype(np.float32)
    gx = cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)
    return g, gx, gy


def _sample_grad(gx, gy, x, y, nx, ny):
    """双线性采样 (x,y) 处沿法线 (nx,ny) 的方向导数。"""
    h, w = gx.shape
    if not (0 <= x < w - 1 and 0 <= y < h - 1):
        return 0.0
    x0, y0 = int(x), int(y)
    fx, fy = x - x0, y - y0
    def bil(a):
        return (a[y0, x0] * (1 - fx) * (1 - fy) + a[y0, x0 + 1] * fx * (1 - fy)
                + a[y0 + 1, x0] * (1 - fx) * fy + a[y0 + 1, x0 + 1] * fx * fy)
    return bil(gx) * nx + bil(gy) * ny


def edge_support_of_quad(quad: np.ndarray, gx, gy, W, H, band: float = 0.012, samples: int = 60):
    """四边形四条边的“图像梯度支撑度”。

    对每条边均匀取 samples 个点，在垂直于边的 ±band*diag 范围内找最大方向导数，
    统计有多少采样点的响应超过全局强边缘阈值（取所有采样峰值的 35%）。
    返回 (support, 每条边的 support)。
    """
    diag = float(np.hypot(W, H))
    rad = max(4.0, band * diag)
    per_side = []
    all_peaks = []
    for i in range(4):
        p, q = quad[i], quad[(i + 1) % 4]
        d = q - p
        L = float(np.hypot(*d))
        if L < 1e-3:
            per_side.append(0.0); continue
        nx, ny = -d[1] / L, d[0] / L      # 法线方向
        peaks = []
        for t in np.linspace(0.04, 0.96, samples):
            bx, by = p[0] + d[0] * t, p[1] + d[1] * t
            best = 0.0
            for off in np.arange(-rad, rad + 1e-6, 2.0):
                v = abs(_sample_grad(gx, gy, bx + nx * off, by + ny * off, nx, ny))
                if v > best:
                    best = v
            peaks.append(best)
        all_peaks.extend(peaks)
        per_side.append(np.asarray(peaks, np.float32))
    if not all_peaks:
        return 0.0, [0.0] * 4
    thr = 0.35 * float(np.percentile(all_peaks, 90))
    support = [float((pk > thr).mean()) if isinstance(pk, np.ndarray) else 0.0 for pk in per_side]
    # 权重：可见边越强越好；被画幅裁掉的边梯度为 0 属正常，不算错
    return float(np.mean(support)), support


class DocAlignerONNX:
    def __init__(self, model_path: str, threads: int = 0):
        so = ort.SessionOptions()
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        if threads > 0:
            so.intra_op_num_threads = threads
            so.inter_op_num_threads = 1
        self.sess = ort.InferenceSession(str(model_path), sess_options=so,
                                         providers=["CPUExecutionProvider"])
        self.input_name = self.sess.get_inputs()[0].name
        self.output_name = self.sess.get_outputs()[0].name
        ishape = self.sess.get_inputs()[0].shape
        self.input_hw = (int(ishape[2]), int(ishape[3])) if isinstance(ishape[2], int) else (256, 256)

    # ---------- 单次推理 ----------
    def _heatmaps(self, canvas_bgr: np.ndarray) -> np.ndarray:
        inp = cv2.resize(canvas_bgr, (self.input_hw[1], self.input_hw[0]), interpolation=cv2.INTER_LINEAR)
        x = np.ascontiguousarray(inp.transpose(2, 0, 1)[None], dtype=np.float32) / 255.0
        out = self.sess.run([self.output_name], {self.input_name: x})[0]
        hm = np.squeeze(out)
        if hm.ndim == 3 and hm.shape[0] != 4:   # 兼容 [H,W,4]
            hm = hm.transpose(2, 0, 1)
        return hm[:4].astype(np.float32)

    def detect(self, img_bgr: np.ndarray, canvas: int | None = None, margin: float | None = None):
        """单配置检测 → (corners(4,2) in 原图坐标, peaks(4,), meta)。"""
        H, W = img_bgr.shape[:2]
        canvas = canvas or 1600
        margin = 0.12 if margin is None else margin
        c, s, x0, y0 = _letterbox(img_bgr, canvas, margin)
        hm = self._heatmaps(c)
        hs, ws = hm.shape[1:]
        corners, peaks = [], []
        for ch in range(4):
            p = hm[ch]
            iy, ix = np.unravel_index(int(p.argmax()), p.shape)
            peaks.append(float(p[iy, ix]))
            # 3×3 邻域加权质心 → 亚像素（热图分辨率）
            y1, y2 = max(0, iy - 1), min(hs, iy + 2)
            x1, x2 = max(0, ix - 1), min(ws, ix + 2)
            ww = p[y1:y2, x1:x2]
            yy, xx = np.mgrid[y1:y2, x1:x2]
            cx = float((xx * ww).sum() / (ww.sum() + 1e-9))
            cy = float((yy * ww).sum() / (ww.sum() + 1e-9))
            # 热图像素 → 画布坐标 → 原图坐标
            px = (cx + 0.5) * canvas / ws
            py = (cy + 0.5) * canvas / hs
            corners.append(((px - x0) / s, (py - y0) / s))
        return np.asarray(corners, np.float32), np.asarray(peaks, np.float32), {
            "canvas": canvas, "margin": margin, "scale": s, "x0": x0, "y0": y0}


def quad_is_sane(quad: np.ndarray, W: int, H: int) -> bool:
    """基础几何校验：有限值、凸、面积占比合理、边长不太小。"""
    if quad is None or not np.isfinite(quad).all():
        return False
    if not cv2.isContourConvex(quad.reshape(-1, 1, 2).astype(np.float32)):
        return False
    area = abs(cv2.contourArea(quad.astype(np.float32)))
    if area < 0.02 * W * H or area > 1.5 * W * H:
        return False
    for i in range(4):
        if np.hypot(*(quad[(i + 1) % 4] - quad[i])) < 0.03 * max(W, H):
            return False
    return True


def detect_best(img_bgr: np.ndarray, models: dict[str, DocAlignerONNX],
                canvas_grid: Sequence[int] = CANVAS_GRID,
                margin_grid: Sequence[float] = MARGIN_GRID,
                min_peak: float = 0.45) -> tuple[Detection | None, list[Detection]]:
    """多模型 × 多配置网格搜索，返回最佳 Detection 与全部候选用作诊断。

    评分 = min(四角峰值) × (0.5 + 0.5×边缘支撑度) × 几何有效性
      - min(peaks) 要求四个角都有响应；
      - 边缘支撑度用图像梯度验证：纸边必须真的有边，防止模型把背景边界当纸边
        （实测 lcnet100 置信度 0.93 但把右侧棕垫当成纸，支撑度只有 ~0.1）。
    """
    H, W = img_bgr.shape[:2]
    g, gx, gy = _grad_map(img_bgr)
    candidates: list[Detection] = []
    for name, model in models.items():
        for canvas in canvas_grid:
            for margin in margin_grid:
                corners, peaks, meta = model.detect(img_bgr, canvas, margin)
                if not quad_is_sane(corners, W, H):
                    continue
                sup, per_side = edge_support_of_quad(corners, gx, gy, W, H)
                # 至少 2 条边的支撑度要像样（本图有两条边被画幅裁掉，只有 2 条可见）
                visible_ok = sum(1 for v in per_side if v >= 0.5)
                score = float(peaks.min()) * (0.45 + 0.55 * sup)
                if visible_ok < 2:
                    score *= 0.3
                candidates.append(Detection(
                    model=name, canvas=canvas, margin=margin, corners=corners, peaks=peaks,
                    quad_area_ratio=float(abs(cv2.contourArea(corners)) / (W * H)),
                    edge_support=sup, score=score,
                    meta={**meta, "per_side_support": per_side},
                ))
    candidates.sort(key=lambda d: d.score, reverse=True)
    best = candidates[0] if candidates and candidates[0].min_peak >= min_peak else None
    return best, candidates