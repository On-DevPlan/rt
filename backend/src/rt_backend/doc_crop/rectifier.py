"""文档纸张检测后的几何处理：排序 → 裁边判定 → 边缘精修 → 姿态估计 → 度量矫正 → 增强。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import cv2
import numpy as np

from .doc_aligner import _sample_grad


# --------------------------------------------------------------------------- #
# 基础几何
# --------------------------------------------------------------------------- #
def order_points(pts: np.ndarray) -> np.ndarray:
    """把 4 个点排成 TL, TR, BR, BL（图像坐标系）。"""
    pts = np.asarray(pts, np.float32).reshape(4, 2)
    c = pts.mean(0)
    ang = np.arctan2(pts[:, 1] - c[1], pts[:, 0] - c[0])          # -π..π
    idx = np.argsort(ang)                                           # 顺时针：TL(-3π/4) TR(-π/4) BR(π/4) BL(3π/4)
    out = pts[idx]
    # 旋转起点：让最左上（x+y 最小）的点排在第一位，保证 TL,TR,BR,BL
    s = out.sum(1)
    k = int(np.argmin(s))
    return np.roll(out, -k, axis=0)


def _line_through(p, q):
    """过两点的一般式直线 (a,b,c): ax+by+c=0，归一化。"""
    a, b = float(p[1] - q[1]), float(q[0] - p[0])
    c = -(a * p[0] + b * p[1])
    n = np.hypot(a, b) or 1.0
    return np.array([a / n, b / n, c / n], np.float64)


def _intersect(l1, l2):
    x = np.cross(l1, l2)
    if abs(x[2]) < 1e-9:
        return None
    return np.array([x[0] / x[2], x[1] / x[2]], np.float32)


def _tls_line(pts: np.ndarray):
    """总体最小二乘拟合直线 → (点, 方向, 法向)。"""
    c = pts.mean(0)
    _, _, vt = np.linalg.svd(pts - c, full_matrices=False)
    d = vt[0]
    n = np.array([-d[1], d[0]])
    return c, d, n


# --------------------------------------------------------------------------- #
# 裁边判定 + 可见边梯度精修
# --------------------------------------------------------------------------- #
@dataclass
class RefinedSide:
    kind: str                 # 'top' | 'right' | 'bottom' | 'left'
    clipped: bool             # 该边是否被画幅裁掉（贴着画面边界）
    border: Optional[str]     # 若裁掉：贴的是哪条画面边界
    line: np.ndarray          # (a,b,c) 直线
    stats: dict               # 精修统计（采样数、内点率、残差、梯度）


def _side_border(p, q, W, H, tol):
    """若一条边的两个端点都贴着同一条画面边界/在画面外，返回边界名，否则 None。"""
    for name, cond in (
        ("top", lambda pt: pt[1] <= tol),
        ("bottom", lambda pt: pt[1] >= H - tol),
        ("left", lambda pt: pt[0] <= tol),
        ("right", lambda pt: pt[0] >= W - tol),
    ):
        if cond(p) and cond(q):
            return name
    return None


def refine_side(gx, gy, p, q, corridor=44.0, step=2.0, min_strength=10.0):
    """在模型给出的边附近，用方向梯度极值 + 鲁棒直线拟合，把边“吸附”到真实纸边。

    p, q 为该边两端点（模型预测）。返回 (line(a,b,c), stats) 或 (None, stats)。
    """
    p = np.asarray(p, np.float64); q = np.asarray(q, np.float64)
    d = q - p
    L = float(np.hypot(*d))
    if L < 10:
        return None, {"n": 0}
    td = d / L
    n = np.array([-td[1], td[0]])
    n_samp = int(np.clip(L / 7, 40, 320))
    pts, strengths = [], []
    for t in np.linspace(0.02, 0.98, n_samp):
        bx, by = p + d * t
        offs = np.arange(-corridor, corridor + 1e-6, step)
        vals = np.array([
            abs(_sample_grad(gx, gy, bx + n[0] * o, by + n[1] * o, n[0], n[1])) for o in offs
        ], np.float32)
        k = int(vals.argmax())
        if vals[k] < min_strength:
            continue
        # 抛物线亚像素
        delta = 0.0
        if 0 < k < len(offs) - 1:
            v0, v1, v2 = float(vals[k - 1]), float(vals[k]), float(vals[k + 1])
            den = v0 - 2 * v1 + v2
            if abs(den) > 1e-6:
                delta = float(np.clip(0.5 * (v0 - v2) / den, -1, 1))
        off = offs[k] + delta * step
        pts.append([bx + n[0] * off, by + n[1] * off])
        strengths.append(float(vals[k]))
    if len(pts) < 12:
        return None, {"n": len(pts), "ok": False}

    pts = np.asarray(pts, np.float64)
    strengths = np.asarray(strengths, np.float64)
    keep = np.ones(len(pts), bool)
    min_inliers = max(12, int(0.25 * len(pts)))
    failed = None
    for _ in range(5):
        c, dv, nv = _tls_line(pts[keep])
        resid = np.abs((pts - c) @ nv)
        new_keep = resid <= 2.0
        if new_keep.sum() < min_inliers:
            failed = "too_few_inliers"
            break
        if (new_keep == keep).all():
            break
        keep = new_keep
    if failed is None:
        c, dv, nv = _tls_line(pts[keep])
        resid = np.abs((pts - c) @ nv)[keep]
        inlier_ratio = float(keep.mean())
        mean_resid = float(resid.mean())
        if mean_resid > 2.5 or inlier_ratio < 0.3:
            failed = "bad_line_fit"
        stats = {"n": int(len(pts)), "inliers": int(keep.sum()), "inlier_ratio": inlier_ratio,
                 "mean_abs_resid_px": mean_resid, "mean_strength": float(strengths[keep].mean())}
        if failed is None:
            stats["ok"] = True
            return _line_through(c, c + dv), stats
    # 失败：低对比度场景（白卡/浅色桌面）梯度噪声大，拟合出的直线不可信 → 交给调用方回退
    return None, {"n": int(len(pts)), "ok": False, "reason": failed}


def refine_quad(img_bgr: np.ndarray, quad: np.ndarray, corridor: float = 44.0):
    """对模型四角做“裁边判定 + 可见边精修”，返回 (new_quad, info)。

    - 被画幅裁掉的边（两端点都贴着同一条画面边界）：吸附到画面边界线；
    - 可见边：在模型边附近做梯度吸附 + TLS 鲁棒拟合；
    - 用 4 条直线重新求交得到新四角。
    """
    H, W = img_bgr.shape[:2]
    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
    g = cv2.GaussianBlur(gray, (0, 0), 2.0).astype(np.float32)
    gx = cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)

    q = order_points(quad).astype(np.float64)
    names = ["top", "right", "bottom", "left"]
    tol = max(8.0, 0.012 * max(W, H))
    border_lines = {
        "top": np.array([0.0, 1.0, 0.0]), "bottom": np.array([0.0, 1.0, -float(H)]),
        "left": np.array([1.0, 0.0, 0.0]), "right": np.array([1.0, 0.0, -float(W)]),
    }
    sides: list[RefinedSide] = []
    for i, nm in enumerate(names):
        p, qq = q[i], q[(i + 1) % 4]
        b = _side_border(p, qq, W, H, tol)
        if b is not None:
            sides.append(RefinedSide(nm, True, b, border_lines[b], {"snapped_to": b}))
            continue
        line, st = refine_side(gx, gy, p, qq, corridor=corridor)
        if line is not None:      # 精修线离模型边太远也不可信（可能吸到桌面纹理/内部线条上）
            di, dq = abs(line[0] * p[0] + line[1] * p[1] + line[2]), abs(line[0] * qq[0] + line[1] * qq[1] + line[2])
            if max(di, dq) > corridor * 0.6:
                line, st = None, {**st, "ok": False, "reason": "shift_too_large",
                                  "shift_px": round(float(max(di, dq)), 1)}
        if line is None:
            line = _line_through(p, qq)
            st = {**st, "fallback": "model_line"}
        sides.append(RefinedSide(nm, False, None, line, st))

    # 4 条直线求交：TL = left ∩ top, TR = top ∩ right, BR = right ∩ bottom, BL = bottom ∩ left
    top, right, bottom, left = (s.line for s in sides)
    new = np.array([
        _intersect(left, top), _intersect(top, right),
        _intersect(right, bottom), _intersect(bottom, left),
    ], np.float32)
    ok = all(p is not None for p in new) and np.isfinite(new).all()
    if ok:
        ok = cv2.isContourConvex(new.reshape(-1, 1, 2).astype(np.float32))
    info = {
        "applied": bool(ok),
        "sides": [{"name": s.kind, "clipped": s.clipped, "border": s.border, **s.stats} for s in sides],
    }
    if not ok:
        info["fallback"] = "keep_raw_model_quad"
        return order_points(q).astype(np.float32), info
    return order_points(new), info


# --------------------------------------------------------------------------- #
# 姿态（upright 方向）与度量比例
# --------------------------------------------------------------------------- #
def orientation_candidates(quad: np.ndarray, landscape: bool = False) -> dict[str, np.ndarray]:
    """给出两个互为 180° 的正立候选。

    landscape=False（A4 等竖版文档）：长边在图像里是横向 → 页面躺倒，需转 90°；
    landscape=True （身份证等横版卡片）：长边应保持水平，只在 0° / 180° 之间选。
    """
    q = order_points(quad).astype(np.float32)
    if landscape:
        return {"0": q, "180": np.array([q[2], q[3], q[0], q[1]], np.float32)}
    horiz = 0.5 * (np.linalg.norm(q[1] - q[0]) + np.linalg.norm(q[2] - q[3]))
    vert = 0.5 * (np.linalg.norm(q[3] - q[0]) + np.linalg.norm(q[2] - q[1]))
    if horiz >= vert:   # 纸张长边在图像里是横向 → 页面在照片里躺倒（转了 90°）
        ccw = np.array([q[1], q[2], q[3], q[0]], np.float32)   # 逆时针 90° 扶正
        cw = np.array([q[3], q[0], q[1], q[2]], np.float32)
        return {"ccw90": ccw, "cw90": cw}
    return {"0": q, "180": np.array([q[2], q[3], q[0], q[1]], np.float32)}


def metric_aspect(quad_upright: np.ndarray) -> float:
    """给定“正立”的四边形（假设是矩形文档的投影），估计真实宽高比 W/H。

    做法：把四边形映射到 [0,a]×[0,1] 的矩形，求使画面中心处
    “水平/垂直 两方向局部尺度相等（保角）”的 a — 即局部各向同性的度量矫正。
    纯透视/仿射下都与真实长宽比一致（不需要相机内参）。
    """
    q = np.asarray(quad_upright, np.float32).reshape(4, 2)   # 已按正立顺序排列，不能再按图像坐标重排

    def scale_vec(a):
        dst = np.float32([[0, 0], [a, 0], [a, 1], [0, 1]])
        G = cv2.getPerspectiveTransform(dst, q)           # 目标矩形 → 原图
        eps = 1e-4 * max(a, 1.0)
        pts = np.float32([[a / 2 - eps, 0.5], [a / 2 + eps, 0.5],
                          [a / 2, 0.5 - eps], [a / 2, 0.5 + eps]])
        m = cv2.perspectiveTransform(pts.reshape(-1, 1, 2), G).reshape(4, 2)
        dx = (m[1] - m[0]) / (2 * eps)
        dy = (m[3] - m[2]) / (2 * eps)
        return float(np.hypot(*dx)), float(np.hypot(*dy))

    def f(a):
        sx, sy = scale_vec(a)
        return sx - sy

    # 在 log 空间扫描找符号变化，再二分
    grid = np.exp(np.linspace(np.log(0.15), np.log(1.5), 60))
    vals = [f(a) for a in grid]
    a = None
    for i in range(len(grid) - 1):
        if vals[i] == 0 or vals[i] * vals[i + 1] < 0:
            lo, hi = grid[i], grid[i + 1]
            for _ in range(40):
                mid = 0.5 * (lo + hi)
                if f(lo) * f(mid) <= 0:
                    hi = mid
                else:
                    lo = mid
            a = 0.5 * (lo + hi)
            break
    if a is None:  # 退化：退回边长平均
        a = metric_aspect_fallback(q)
    return float(a)


def metric_aspect_fallback(q):
    horiz = 0.5 * (np.linalg.norm(q[1] - q[0]) + np.linalg.norm(q[2] - q[3]))
    vert = 0.5 * (np.linalg.norm(q[3] - q[0]) + np.linalg.norm(q[2] - q[1]))
    return float(horiz / max(vert, 1e-6))


def warp_quad(img_bgr: np.ndarray, quad_upright: np.ndarray, out_w: int, out_h: int) -> np.ndarray:
    dst = np.float32([[0, 0], [out_w, 0], [out_w, out_h], [0, out_h]])
    M = cv2.getPerspectiveTransform(np.asarray(quad_upright, np.float32).reshape(4, 2), dst)
    return cv2.warpPerspective(img_bgr, M, (out_w, out_h), flags=cv2.INTER_CUBIC,
                               borderMode=cv2.BORDER_CONSTANT, borderValue=(255, 255, 255))


# --------------------------------------------------------------------------- #
# 可选增强 + 效果度量
# --------------------------------------------------------------------------- #
def enhance_scan(bgr: np.ndarray, mask: np.ndarray | None = None,
                 white_point: float | None = None) -> np.ndarray:
    """阴影消除 + 亮度均衡 + 轻度锐化，输出灰度“扫描件”风格图。

    mask: 可选，纸内像素=255；纸外先用纸边中值灰填充再估计背景，最后统一刷白，
    避免白色填充拉高背景估计、在纸边附近留下暗边。
    """
    gray_u8 = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    gray = gray_u8.astype(np.float32)
    h, w = gray.shape
    work = gray
    if mask is not None and (mask == 0).any():
        work = gray.copy()
        work[mask == 0] = float(np.median(gray[mask > 0])) if (mask > 0).any() else 255.0
    # 背景光照：降采样后用大核闭运算 + 高斯模糊，再插值回原尺寸（提速 ~4x）
    ds = 0.5 if min(h, w) >= 1400 else 1.0
    small = cv2.resize(work, (max(1, int(w * ds)), max(1, int(h * ds))), interpolation=cv2.INTER_AREA) if ds < 1 else work
    k = max(15, int(min(small.shape) * 0.045) | 1)
    bg = cv2.morphologyEx(small, cv2.MORPH_CLOSE,
                          cv2.getStructuringElement(cv2.MORPH_RECT, (k, k)))
    bg = cv2.GaussianBlur(bg, (0, 0), k * 0.6)
    if ds < 1:
        bg = cv2.resize(bg, (w, h), interpolation=cv2.INTER_LINEAR)
    norm = np.clip(work / (bg + 1e-3) * 235.0, 0, 255).astype(np.uint8)
    if white_point is not None:
        # 卡证模式：只做“白场拉伸”（背景推到纯白），不做 CLAHE/锐化，
        # 避免把证件底纹（团花）和照片噪点放大。
        out = np.clip(norm.astype(np.float32) / float(white_point), 0, 255).astype(np.uint8)
        if mask is not None:
            out[mask == 0] = 255
        return out
    clahe = cv2.createCLAHE(clipLimit=1.6, tileGridSize=(16, 16))
    out = clahe.apply(norm)
    blur = cv2.GaussianBlur(out, (0, 0), 1.2)
    out = cv2.addWeighted(out, 1.25, blur, -0.25, 0)
    if mask is not None:
        out[mask == 0] = 255
    return out


def estimate_skew_deg(gray: np.ndarray, max_angle: float = 3.0, step: float = 0.1) -> float:
    """用水平投影方差估计文本行残余倾斜角（度）；0 表示已对齐。"""
    h, w = gray.shape
    s = 900.0 / max(w, 1)
    small = cv2.resize(gray, (900, max(1, int(h * s))), interpolation=cv2.INTER_AREA)
    _, ink = cv2.threshold(small, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    ink = (ink > 0).astype(np.float32)
    hh, ww = ink.shape
    best, best_a = -1.0, 0.0
    for a in np.arange(-max_angle, max_angle + 1e-6, step):
        M = cv2.getRotationMatrix2D((ww / 2, hh / 2), a, 1.0)
        rot = cv2.warpAffine(ink, M, (ww, hh), flags=cv2.INTER_LINEAR, borderValue=0)
        prof = rot.sum(1)
        v = float(np.var(prof))
        if v > best:
            best, best_a = v, float(a)
    return best_a

# --------------------------------------------------------------------------- #
# 内容（印刷直线）对齐：残余倾斜/剪切微调
# --------------------------------------------------------------------------- #
def rotate_quad(quad: np.ndarray, deg_clockwise: int) -> np.ndarray:
    """把图像坐标系中的四边形按顺时针 deg 旋转后重新按 upright 顺序返回（仅换序）。"""
    q = np.asarray(quad, np.float32).reshape(4, 2)   # TL,TR,BR,BL
    deg_clockwise %= 360
    if deg_clockwise == 0:
        return q
    if deg_clockwise == 90:      # 图像顺时针转 90° 后：旧 BL 在左上
        return np.array([q[3], q[0], q[1], q[2]], np.float32)
    if deg_clockwise == 180:
        return np.array([q[2], q[3], q[0], q[1]], np.float32)
    if deg_clockwise == 270:     # 逆时针 90°
        return np.array([q[1], q[2], q[3], q[0]], np.float32)
    raise ValueError("deg_clockwise must be 0/90/180/270")


def measure_line_angles(gray: np.ndarray, min_len: float = 150.0, angle_range: float = 12.0,
                        max_side: int = 1200) -> dict:
    """用 LSD 长线段统计：近水平线平均倾角 h_deg（+ 表示向右下倾）与
    近竖直线相对 90° 的平均偏差 v_deg。理想矫正后两者都应接近 0。"""
    hh, ww = gray.shape[:2]
    s = min(1.0, max_side / max(hh, ww))
    if s < 1.0:   # 降采样提速；阈值按比例缩放
        gray = cv2.resize(gray, (int(round(ww * s)), int(round(hh * s))), interpolation=cv2.INTER_AREA)
        min_len = max(20.0, min_len * s)
    lsd = cv2.createLineSegmentDetector(cv2.LSD_REFINE_STD)
    found = lsd.detect(gray)[0]
    if found is None:
        return {"h_deg": None, "v_deg": None, "n_h": 0, "n_v": 0}
    lines = found.reshape(-1, 4)
    L = np.hypot(lines[:, 2] - lines[:, 0], lines[:, 3] - lines[:, 1])
    ang = np.degrees(np.arctan2(lines[:, 3] - lines[:, 1], lines[:, 2] - lines[:, 0]))
    ang = (ang + 90) % 180 - 90
    mh = (L > min_len) & (np.abs(ang) < angle_range)
    mv = (L > min_len) & (np.abs(ang) > 90 - angle_range)
    h = float(np.average(ang[mh], weights=L[mh])) if mh.any() else None
    if mv.any():
        dev = np.where(ang[mv] > 0, ang[mv] - 90.0, ang[mv] + 90.0)
        v = float(np.average(dev, weights=L[mv]))
    else:
        v = None
    return {"h_deg": h, "v_deg": v, "n_h": int(mh.sum()), "n_v": int(mv.sum())}


def content_deskew(img_bgr: np.ndarray, quad_upright: np.ndarray, aspect: float,
                   dpi: int = 300, max_iter: int = 3,
                   thr_h: float = 0.08, thr_v: float = 0.25, erode_px: int = 6,
                   page_h_mm: float = 297.0, fixed_aspect: float | None = None) -> dict:
    """四角透视矫正 → 用印刷直线做仿射微调（迭代），把文字/表格线对齐到水平/竖直。

    为什么需要：纸张边被画幅裁掉时，四边形的那两条边只能用画面边界代替，
    不是真实纸边 → 纯四点透视后内容还有 ~1°~2° 的残余倾斜/剪切。
    这里在矫正图里量出水平/竖直长线的平均倾角，构造小仿射 A 并合并进单应矩阵，
    从原图一次性重采样，避免二次插值损失。

    page_h_mm / fixed_aspect：输出物理尺寸。A4 用实测 aspect 定宽；
    身份证等有国标尺寸的卡证可传 fixed_aspect=85.6/54 直接归一化到标准比例。

    返回 dict: image, mask, M, width, height, aspect, angles（每轮测量值）
    """
    H = int(round(page_h_mm / 25.4 * dpi))
    W = int(round((fixed_aspect if fixed_aspect else aspect) * H))
    q = np.asarray(quad_upright, np.float32).reshape(4, 2)
    M = cv2.getPerspectiveTransform(q, np.float32([[0, 0], [W, 0], [W, H], [0, H]])).astype(np.float64)

    def _warp(mm, ww, hh):
        return cv2.warpPerspective(img_bgr, mm, (ww, hh), flags=cv2.INTER_CUBIC,
                                   borderMode=cv2.BORDER_CONSTANT, borderValue=(255, 255, 255))

    cw, ch = W, H
    out = _warp(M, cw, ch)
    angles = [measure_line_angles(cv2.cvtColor(out, cv2.COLOR_BGR2GRAY))]
    for _ in range(max_iter):
        r = angles[-1]
        if r["h_deg"] is None or r["v_deg"] is None:
            break
        if abs(r["h_deg"]) < thr_h and abs(r["v_deg"]) < thr_v:
            break
        a12 = float(np.tan(np.radians(r["v_deg"])))     # 竖线偏差 → 剪切
        a21 = float(-np.tan(np.radians(r["h_deg"])))    # 横线偏差 → 旋转/剪切
        A = np.array([[1, a12, 0], [a21, 1, 0], [0, 0, 1.0]])
        M2 = A @ M
        corners = np.float32([[0, 0], [cw, 0], [cw, ch], [0, ch]]).reshape(-1, 1, 2)
        c2 = cv2.perspectiveTransform(corners, A).reshape(-1, 2)
        x0, y0 = np.floor(c2.min(0)).astype(int)
        x1, y1 = np.ceil(c2.max(0)).astype(int)
        T = np.array([[1, 0, -x0], [0, 1, -y0], [0, 0, 1.0]])
        M = T @ M2
        cw, ch = int(x1 - x0), int(y1 - y0)
        out = _warp(M, cw, ch)
        angles.append(measure_line_angles(cv2.cvtColor(out, cv2.COLOR_BGR2GRAY)))

    # 纸外区域（旋转/剪切后画布四角带出的画面外内容）补白
    mask0 = np.zeros(img_bgr.shape[:2], np.uint8)
    cv2.fillPoly(mask0, [np.rint(q).astype(np.int32)], 255)
    mask = cv2.warpPerspective(mask0, M, (cw, ch), flags=cv2.INTER_NEAREST, borderValue=0)
    if erode_px > 0:   # 往里收几个像素，去掉纸边毛刺/反光缝里的背景细条
        k = 2 * int(erode_px) + 1
        mask = cv2.erode(mask, np.ones((k, k), np.uint8))
    out[mask == 0] = (255, 255, 255)
    return {"image": out, "mask": mask, "M": M, "width": cw, "height": ch,
            "aspect": aspect, "angles": angles}