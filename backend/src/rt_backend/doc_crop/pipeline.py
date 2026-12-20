"""端到端流水线：文档小模型检测 → 校验/精修 → 姿态 → 透视矫正 → 内容对齐 → 增强。

对外只有一个类 DocumentRectifier：
    rect = DocumentRectifier(models_dir)
    res  = rect.process(img_bgr)          # 普通 OpenCV BGR ndarray
    res.status / res.rectified_color / res.rectified_enhanced / res.overlay / res.meta
全程内存操作，不写临时文件（router 复用同一入口，无状态服务）。

page 参数：
    "auto"   默认：4 向 OSD 找正立朝向，再按正立后的实测宽高比判定版式
             （1.30~1.95 → 身份证/横版卡证 85.6×54mm；否则竖版文档按 A4 高 297mm 输出）
    "a4"     竖版 A4 文档（长边转竖直，仅 ccw90/cw90 或 0/180 两个候选）
    "idcard" 横版身份证/卡证（长边保持水平，仅 0/180 两个候选，输出按国标比例归一化）
"""
from __future__ import annotations

import io
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np

from .doc_aligner import (
    CANVAS_GRID, MARGIN_GRID, MODEL_FILES, DocAlignerONNX, detect_best,
)
from .rectifier import (
    content_deskew, enhance_scan, estimate_skew_deg, metric_aspect,
    order_points, orientation_candidates, refine_quad, rotate_quad,
)

A4_RATIO = 210.0 / 297.0  # 0.7071
IDCARD_RATIO = 85.6 / 54.0  # 1.5852，二代身份证国标尺寸 85.6×54mm
# auto 模式下，正立后宽高比落在该区间 → 视为横版卡证（身份证尺寸归一化）
AUTO_CARD_ASPECT_RANGE = (1.30, 1.95)

# 页面类型：竖版 A4 文档 / 横版身份证（横版卡证长边保持水平，只在 0°/180° 之间判朝向）
PAGE_SPECS = {
    "a4": {"landscape": False, "page_h_mm": 297.0, "fixed_aspect": None,
           "expect_ratio": A4_RATIO, "label": "A4", "erode": 6},
    "idcard": {"landscape": True, "page_h_mm": 54.0, "fixed_aspect": IDCARD_RATIO,
               "expect_ratio": IDCARD_RATIO, "label": "身份证", "erode": 4},
}


def _resolve_auto_page(aspect: float) -> tuple[str, dict, str | None]:
    """auto 模式按“正立后”的实测宽高比判定版式，返回 (page_id, spec, 备注)。"""
    lo, hi = AUTO_CARD_ASPECT_RANGE
    if lo <= aspect <= hi:
        return "idcard", PAGE_SPECS["idcard"], None
    if aspect <= 1.02:
        # 竖版文档：按 A4 高度 297mm、实测宽高比输出；比例偏离 A4 时在 warnings 里提示
        return "a4", PAGE_SPECS["a4"], None
    # 其余（接近方形 / 超宽横向文档）不强制比例：长边按 297mm，宽度按实测比例
    spec = {
        "landscape": True, "page_h_mm": 297.0 / aspect, "fixed_aspect": None,
        "expect_ratio": aspect, "label": "横向文档", "erode": 6,
    }
    note = f"未匹配 A4(0.707) 或身份证(1.585) 标准比例，按实测宽高比 {aspect:.3f} 输出"
    return "doc", spec, note


# --------------------------------------------------------------------------- #
@dataclass
class RectifyResult:
    ok: bool
    status: str                       # ok | ok_clipped | failed
    message: str
    meta: dict = field(default_factory=dict)
    quad_model: np.ndarray | None = None       # 模型原始四角 (原图坐标 TL,TR,BR,BL)
    quad_refined: np.ndarray | None = None     # 精修后四角
    quad_upright: np.ndarray | None = None     # 选定朝向后送进单应的四角
    rectified_color: np.ndarray | None = None  # 矫正后彩色图
    rectified_enhanced: np.ndarray | None = None  # 增强灰度“扫描件”
    overlay: np.ndarray | None = None          # 原图 + 检测叠加（用于排查）


# --------------------------------------------------------------------------- #
def load_image(path: str | Path) -> np.ndarray:
    """读取图片文件（处理 EXIF 方向）。"""
    with open(str(path), "rb") as f:
        return load_image_bytes(f.read())


def load_image_bytes(data: bytes) -> np.ndarray:
    """图片字节 → BGR ndarray（处理 EXIF 方向；全程内存，不落盘）。"""
    try:
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(data)) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            return np.ascontiguousarray(np.asarray(im)[:, :, ::-1])
    except Exception:
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            raise ValueError("无法解码图片")
        return img


def _osd_rotation_deg(bgr: np.ndarray) -> tuple[int, float] | None:
    """tesseract OSD 判断还需要顺时针旋转多少度才是正向。
    通过 stdin 传 PNG，不落盘。失败（未装 tesseract / 文本太少）返回 None。"""
    try:
        ok, buf = cv2.imencode(".png", bgr)
        if not ok:
            return None
        p = subprocess.run(["tesseract", "-", "-", "--psm", "0"], input=buf.tobytes(),
                           capture_output=True, timeout=30)
        txt = p.stdout.decode("utf-8", "ignore")
        m = re.search(r"Rotate:\s*(\d+)", txt)
        c = re.search(r"Orientation confidence:\s*([\d.]+)", txt)
        if not m:
            return None
        return int(m.group(1)), (float(c.group(1)) if c else 0.0)
    except Exception:
        return None


def _quad_area_ratio(q: np.ndarray, W: int, H: int) -> float:
    return float(abs(cv2.contourArea(np.float32(q).reshape(-1, 1, 2))) / (W * H))


# --------------------------------------------------------------------------- #
class DocumentRectifier:
    def __init__(self, models_dir: str | Path,
                 models: tuple[str, ...] = ("fastvit_sa24", "lcnet100", "fastvit_t8"),
                 threads: int = 0):
        models_dir = Path(models_dir)
        self.models: dict[str, DocAlignerONNX] = {}
        for name in models:
            if name not in MODEL_FILES:
                raise ValueError(f"未知模型变体 {name!r}，可选: {list(MODEL_FILES)}")
            f = models_dir / MODEL_FILES[name]
            if f.is_file():
                self.models[name] = DocAlignerONNX(str(f), threads=threads)
        if not self.models:
            raise FileNotFoundError(f"{models_dir} 下没有可用的 DocAligner ONNX 模型")
        self.model_names = list(self.models)

    # ---------------- 主入口 ----------------
    def process(self, img_bgr: np.ndarray, dpi: int = 300, deskew: bool = True,
                rotate: str = "auto", enhance: bool = True, page: str = "auto") -> RectifyResult:
        if page != "auto" and page not in PAGE_SPECS:
            raise ValueError(f"page 必须是 auto / {list(PAGE_SPECS)} 之一")
        t0 = time.time()
        img = np.ascontiguousarray(img_bgr)
        H, W = img.shape[:2]
        meta: dict = {"image": {"width": int(W), "height": int(H)},
                      "models": self.model_names, "dpi": int(dpi),
                      "page_requested": page}

        # ---- 1) 检测：多模型 × 多配置网格，按置信度 × 边缘支撑度 选最优 ----
        t = time.time()
        best, cands = detect_best(img, self.models, CANVAS_GRID, MARGIN_GRID)
        meta["detect"] = {
            "seconds": round(time.time() - t, 3),
            "n_candidates": len(cands),
            "top": [{
                "model": c.model, "canvas": c.canvas, "margin": c.margin,
                "peaks": [round(float(x), 3) for x in c.peaks],
                "min_peak": round(c.min_peak, 3),
                "edge_support": round(c.edge_support, 3),
                "per_side_support": [round(float(x), 2) for x in c.meta["per_side_support"]],
                "score": round(c.score, 3),
                "quad": [[round(float(x), 1), round(float(y), 1)] for x, y in c.corners],
            } for c in cands[:8]],
        }
        if best is None:
            meta["elapsed_seconds"] = round(time.time() - t0, 3)
            return RectifyResult(False, "failed", "未检测到完整纸张（四角置信度不足）", meta=meta)

        quad_model = order_points(best.corners)
        meta["detect"]["chosen"] = {
            "model": best.model, "canvas": best.canvas, "margin": best.margin,
            "peaks": [round(float(x), 3) for x in best.peaks],
            "min_peak": round(best.min_peak, 3), "edge_support": round(best.edge_support, 3),
            "score": round(best.score, 3),
            "quad": [[round(float(x), 1), round(float(y), 1)] for x, y in quad_model],
        }

        # ---- 2) 裁边判定 + 可见边梯度精修 ----
        t = time.time()
        quad_ref, ref_info = refine_quad(img, quad_model)
        clipped_sides = [s["name"] + ":" + str(s["border"]) for s in ref_info["sides"] if s["clipped"]]
        meta["refine"] = {"seconds": round(time.time() - t, 3), **ref_info,
                          "quad": [[round(float(x), 1), round(float(y), 1)] for x, y in quad_ref]}
        warnings: list[str] = []
        if clipped_sides:
            warnings.append(f"纸张有 {len(clipped_sides)} 条边被画幅裁切（{', '.join(clipped_sides)}），"
                            f"只能矫正画面内可见部分，缺失的纸边无法恢复")

        # ---- 3) 朝向 + 版式 ----
        # auto：4 个互为 90° 的候选一起问 OSD，谁报 Rotate:0 谁正立；再按正立后的实测宽高比定版式
        # a4/idcard：版式先验只留 2 个互为 180° 的候选
        orient_name: str
        orient_method: str
        if rotate != "auto":
            deg = int(rotate) % 360
            upright = rotate_quad(quad_ref, deg)
            orient_name, orient_method = f"rotate{deg}", "explicit"
        elif page == "auto":
            cands_o = {str(deg): rotate_quad(quad_ref, deg) for deg in (0, 90, 180, 270)}
            orient_name, orient_method, osd_info = self._choose_upright_auto(img, cands_o)
            upright = cands_o[orient_name]
            meta["orientation_osd"] = osd_info
        else:
            cands_o = orientation_candidates(quad_ref, landscape=PAGE_SPECS[page]["landscape"])
            orient_name, orient_method, osd_info = self._choose_upright(img, cands_o)
            upright = cands_o[orient_name]
            meta["orientation_osd"] = osd_info

        aspect = metric_aspect(upright)
        if page == "auto":
            resolved_page, spec, page_note = _resolve_auto_page(aspect)
            if page_note:
                warnings.append(page_note)
        else:
            resolved_page, spec = page, PAGE_SPECS[page]
        warnings_orient = [] if orient_method in ("osd", "osd_vote", "explicit") else [
            "OSD 未能判定朝向，按默认候选输出，可用 rotate 参数覆盖"]
        meta["orientation"] = {"chosen": orient_name, "method": orient_method}
        meta["page"] = resolved_page
        meta["page_label"] = spec["label"]

        # ---- 4) 度量长宽比 + 透视矫正 + 内容对齐 + 增强 ----
        t = time.time()
        expected = spec["expect_ratio"]
        dk = content_deskew(img, upright, aspect, dpi=dpi, max_iter=3 if deskew else 0,
                            erode_px=spec["erode"], page_h_mm=spec["page_h_mm"],
                            fixed_aspect=spec["fixed_aspect"])
        rect_color = dk["image"]
        rect_enh = (enhance_scan(rect_color, mask=dk["mask"],
                                 white_point=0.85 if resolved_page == "idcard" else None) if enhance else None)
        meta["rectify"] = {
            "seconds": round(time.time() - t, 3),
            "aspect_w_over_h": round(aspect, 4),
            "expected_w_over_h": round(expected, 4),
            "output_normalized": spec["fixed_aspect"] is not None,
            "out_width": dk["width"], "out_height": dk["height"],
            "deskew_angles": [{"h_deg": None if a["h_deg"] is None else round(a["h_deg"], 3),
                               "v_deg": None if a["v_deg"] is None else round(a["v_deg"], 3),
                               "n_h": a["n_h"], "n_v": a["n_v"]} for a in dk["angles"]],
        }

        # ---- 5) 质量校验 / 状态 ----
        area_ratio = _quad_area_ratio(quad_ref, W, H)
        aspect_dev = (aspect - expected) / expected
        meta["quality"] = {
            "quad_area_ratio": round(area_ratio, 4),
            "clipped_sides": clipped_sides,
            "aspect_matches_page": bool(abs(aspect - expected) < 0.06),
            "aspect_is_a4": bool(resolved_page == "a4" and abs(aspect - A4_RATIO) < 0.06),
            "skew_after_deg": None,
        }
        if rect_enh is not None:
            meta["quality"]["skew_after_deg"] = round(estimate_skew_deg(rect_enh), 2)
        else:
            meta["quality"]["skew_after_deg"] = round(
                estimate_skew_deg(cv2.cvtColor(rect_color, cv2.COLOR_BGR2GRAY)), 2)

        if clipped_sides:
            status, msg = "ok_clipped", "已矫正；但纸张有边被画幅裁切，输出仅覆盖可见区域"
        else:
            status, msg = "ok", "已矫正"
            if abs(aspect - expected) > 0.06:
                if resolved_page == "idcard":
                    warnings.append(
                        f"实测宽高比 {aspect:.3f} 与身份证国标 {expected:.3f} 偏差 {aspect_dev * 100:+.1f}%"
                        f"（原照片可能被非等比拉伸），输出已按 85.6×54mm 标准比例归一化")
                elif resolved_page == "a4":
                    warnings.append(f"检测到的宽高比 {aspect:.3f} 与 A4(0.707) 偏差较大，请确认是否整页纸张")
        meta["warnings"] = warnings + warnings_orient
        meta["elapsed_seconds"] = round(time.time() - t0, 3)

        overlay = self._draw_overlay(img, quad_model, quad_ref, best, ref_info)
        res = RectifyResult(True, status, msg, meta=meta, quad_model=quad_model,
                            quad_refined=quad_ref, quad_upright=upright,
                            rectified_color=rect_color, rectified_enhanced=rect_enh,
                            overlay=overlay)
        return res

    # ---------------- 朝向判定 ----------------
    @staticmethod
    def _preview(img: np.ndarray, quad: np.ndarray, width: int) -> np.ndarray:
        aspect = metric_aspect(quad)
        h = max(1, int(round(width / aspect)))
        dst = np.float32([[0, 0], [width, 0], [width, h], [0, h]])
        return cv2.warpPerspective(img, cv2.getPerspectiveTransform(np.float32(quad), dst), (width, h),
                                   flags=cv2.INTER_AREA, borderValue=(255, 255, 255))

    @staticmethod
    def _osd_scores(info: dict, keys: list[str]) -> dict[str, float]:
        scores = {}
        for k in keys:
            s = 0.0
            for width in info:
                v = info[width].get(k)
                if v is None:
                    continue
                if v["rotate"] == 0:
                    s += v["confidence"]
                elif v["rotate"] == 180:
                    s -= v["confidence"]
                else:  # 90/270：该候选在 OSD 看来是躺倒的
                    s -= 0.25 * v["confidence"]
            scores[k] = s
        return scores

    def _choose_upright(self, img: np.ndarray, cands: dict[str, np.ndarray]):
        """在互为 180° 的两个候选里挑正立的那个。

        对每个候选生成预览图，用 tesseract OSD 问“这张图还需要转多少度才是正向”：
        正立的候选应返回 Rotate: 0，倒置的候选返回 Rotate: 180，两者一致才采信。
        实测 560px 小预览上 OSD 经常误判（同一张表单一会让两个候选都报 0 或都报 180），
        1000px 以上才稳定，所以先用 1000，不一致再试 1400；仍不一致则按置信度投票。
        """
        keys = list(cands)
        info: dict = {}
        for width in (1000, 1400):
            votes = {k: _osd_rotation_deg(self._preview(img, cands[k], width)) for k in keys}
            info[str(width)] = {k: (None if v is None else {"rotate": v[0], "confidence": round(v[1], 2)})
                                for k, v in votes.items()}
            up = [k for k in keys if votes[k] is not None and votes[k][0] == 0]
            down = [k for k in keys if votes[k] is not None and votes[k][0] == 180]
            if len(up) == 1 and len(down) == 1 and up[0] != down[0]:
                return up[0], "osd", info
        scores = self._osd_scores(info, keys)
        best = max(keys, key=lambda k: scores[k])
        return (best, "osd_vote", info) if scores[best] > 0 else (keys[0], "assumed", info)

    def _choose_upright_auto(self, img: np.ndarray, cands: dict[str, np.ndarray]):
        """auto 模式：0/90/180/270 四个候选一起问 OSD，选报 Rotate:0 的那个。

        四个预览图的 OSD 互不依赖，用线程池并发跑 tesseract（子进程，不占 GIL）。
        一致情形：正立候选报 0、其 180° 对手报 180、另两个侧躺候选报 90/270。
        第一轮 1000px 没得到唯一 Rotate:0 → 升到 1400px 再试一次 → 仍不行按得分投票。
        """
        keys = list(cands)
        info: dict = {}
        for width in (1000, 1400):
            previews = {k: self._preview(img, cands[k], width) for k in keys}
            with ThreadPoolExecutor(max_workers=len(keys)) as pool:
                futs = {k: pool.submit(_osd_rotation_deg, previews[k]) for k in keys}
                votes = {k: futs[k].result() for k in keys}
            info[str(width)] = {k: (None if v is None else {"rotate": v[0], "confidence": round(v[1], 2)})
                                for k, v in votes.items()}
            up = [k for k in keys if votes[k] is not None and votes[k][0] == 0]
            if len(up) == 1:
                return up[0], "osd", info
        scores = self._osd_scores(info, keys)
        best = max(keys, key=lambda k: scores[k])
        return (best, "osd_vote", info) if scores[best] > 0 else ("0", "assumed", info)

    # ---------------- 可视化 ----------------
    @staticmethod
    def _draw_overlay(img, quad_model, quad_ref, best, ref_info):
        H, W = img.shape[:2]
        vis = img.copy()
        sc = max(W, H) / 1600.0
        th = max(2, int(round(3 * sc)))
        qm = np.rint(quad_model).astype(np.int32)
        cv2.polylines(vis, [qm], True, (0, 215, 255), max(1, th // 2), cv2.LINE_AA)   # 模型原始四角：黄
        qr = np.rint(quad_ref).astype(np.int32)
        cv2.polylines(vis, [qr], True, (0, 200, 0), th, cv2.LINE_AA)                  # 精修后：绿
        for i, (x, y) in enumerate(quad_ref):
            x, y = int(round(x)), int(round(y))
            cv2.circle(vis, (x, y), int(round(8 * sc)), (0, 0, 255), -1, cv2.LINE_AA)
            label = f"{i} {best.peaks[i]:.2f}"
            cv2.putText(vis, label, (x + int(10 * sc), y - int(10 * sc)), cv2.FONT_HERSHEY_SIMPLEX,
                        0.9 * sc, (0, 0, 255), max(1, int(2 * sc)), cv2.LINE_AA)
        # 被裁切的边用红色标出
        for i, s in enumerate(ref_info["sides"]):
            if s["clipped"]:
                p, q = qr[i], qr[(i + 1) % 4]
                cv2.line(vis, tuple(p), tuple(q), (0, 0, 255), max(1, th // 2), cv2.LINE_AA)
        info = f"model={best.model} canvas={best.canvas} margin={best.margin} min_peak={best.min_peak:.2f} edge_sup={best.edge_support:.2f}"
        cv2.putText(vis, info, (int(20 * sc), int(40 * sc)), cv2.FONT_HERSHEY_SIMPLEX,
                    1.0 * sc, (0, 0, 0), max(2, int(4 * sc)), cv2.LINE_AA)
        cv2.putText(vis, info, (int(20 * sc), int(40 * sc)), cv2.FONT_HERSHEY_SIMPLEX,
                    1.0 * sc, (0, 255, 0), max(1, int(2 * sc)), cv2.LINE_AA)
        return vis