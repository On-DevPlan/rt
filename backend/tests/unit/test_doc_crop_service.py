"""doc_crop service 纯函数 / 权重清单 / 错误路径测试（不加载 ONNX 模型、不联网）。"""
import hashlib
import io

import numpy as np
import pytest
from PIL import Image

from rt_backend.doc_crop import weights
from rt_backend.doc_crop.pipeline import (
    DocumentRectifier, RectifyResult, _resolve_auto_page,
)
from rt_backend.doc_crop.rectifier import (
    enhance_scan, metric_aspect, order_points, orientation_candidates, rotate_quad,
)
from rt_backend.doc_crop.service import (
    DocCropService, DocCropUnavailable, InvalidImageError, build_payload,
)


# ---------------------------------------------------------------------------
# 版式判定（auto 模式）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("aspect,page", [
    (1.585, "idcard"), (1.30, "idcard"), (1.75, "idcard"), (1.95, "idcard"),
    (0.707, "a4"), (0.596, "a4"), (1.02, "a4"),
])
def test_resolve_auto_page_standard(aspect, page):
    got, spec, note = _resolve_auto_page(aspect)
    assert got == page and note is None
    assert spec["expect_ratio"] > 0


@pytest.mark.parametrize("aspect", [1.15, 2.4, 3.0])
def test_resolve_auto_page_generic_landscape_doc(aspect):
    got, spec, note = _resolve_auto_page(aspect)
    assert got == "doc" and note and f"{aspect:.3f}" in note
    assert spec["fixed_aspect"] is None
    assert spec["page_h_mm"] == pytest.approx(297.0 / aspect)


# ---------------------------------------------------------------------------
# 几何纯函数
# ---------------------------------------------------------------------------
def test_metric_aspect_identity_rectangle():
    q = np.float32([[0, 0], [1585, 0], [1585, 1000], [0, 1000]])
    assert metric_aspect(q) == pytest.approx(1.585, rel=1e-2)


def test_rotate_quad_inverse_and_half_turn():
    q = np.float32([[10, 20], [110, 21], [111, 80], [9, 79]])
    assert np.allclose(rotate_quad(q, 0), q)
    assert np.allclose(rotate_quad(rotate_quad(q, 90), 270), q)
    assert np.allclose(rotate_quad(rotate_quad(q, 180), 180), q)
    r180 = rotate_quad(q, 180)
    assert np.allclose(r180, np.array([q[2], q[3], q[0], q[1]]))
    with pytest.raises(ValueError):
        rotate_quad(q, 45)


def test_order_points_clockwise_from_top_left():
    shuffled = np.float32([[111, 80], [9, 79], [10, 20], [110, 21]])
    q = order_points(shuffled)
    assert np.allclose(q, [[10, 20], [110, 21], [111, 80], [9, 79]], atol=1)


def test_orientation_candidates_landscape_card_only_half_turns():
    q = np.float32([[0, 0], [170, 0], [170, 100], [0, 100]])
    assert set(orientation_candidates(q, landscape=True)) == {"0", "180"}
    assert set(orientation_candidates(q, landscape=False)) == {"ccw90", "cw90"}


def test_enhance_scan_whitens_outside_mask():
    bgr = np.full((120, 160, 3), 90, np.uint8)
    mask = np.zeros((120, 160), np.uint8)
    mask[20:100, 30:130] = 255
    out = enhance_scan(bgr, mask=mask, white_point=0.85)
    assert out.shape == (120, 160)
    assert (out[mask == 0] == 255).all()


def test_osd_scores_prefers_rotate_zero_and_penalizes_sideways():
    info = {"1000": {
        "0": {"rotate": 180, "confidence": 1.5},
        "180": {"rotate": 0, "confidence": 1.4},
        "90": {"rotate": 90, "confidence": 3.0},
        "270": None,
    }}
    scores = DocumentRectifier._osd_scores(info, ["0", "90", "180", "270"])
    assert scores["180"] == pytest.approx(1.4)
    assert scores["0"] == pytest.approx(-1.5)
    assert scores["90"] == pytest.approx(-0.75)
    assert scores["270"] == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# 权重清单 / 下载器（纯本地，不联网）
# ---------------------------------------------------------------------------
def test_model_specs_manifest_consistency():
    assert set(weights.MODEL_SPECS) == set(weights.DEFAULT_MODELS)
    for spec in weights.MODEL_SPECS.values():
        assert len(spec["sha256"]) == 64
        assert spec["url"] == (
            f"https://docsaid.org/downloads/docaligner/{spec['sha256'][:16]}/{spec['filename']}"
        )
        assert spec["size"] > 0


def test_is_present_checks_size(tmp_path):
    spec = weights.MODEL_SPECS["lcnet100"]
    p = tmp_path / spec["filename"]
    assert weights.is_present(tmp_path, "lcnet100") is False
    p.write_bytes(b"0" * spec["size"])
    assert weights.is_present(tmp_path, "lcnet100") is True
    p.write_bytes(b"0")
    assert weights.is_present(tmp_path, "lcnet100") is False


def test_ensure_models_unknown_name_fails_without_network(tmp_path):
    report = weights.ensure_models(tmp_path, ["nope"], retries=1)
    assert report["nope"].startswith("failed:")
    assert weights.ok_values(report) is False


def test_sha256_file(tmp_path):
    p = tmp_path / "a.bin"
    p.write_bytes(b"abc")
    assert weights.sha256_file(p) == hashlib.sha256(b"abc").hexdigest()


# ---------------------------------------------------------------------------
# payload 序列化
# ---------------------------------------------------------------------------
def test_build_payload_failed_has_empty_images():
    res = RectifyResult(False, "failed", "未检测到完整纸张", meta={"page_requested": "auto", "elapsed_seconds": 0.1})
    payload = build_payload(res)
    assert payload["ok"] is False and payload["status"] == "failed"
    assert payload["images"] == {"color": None, "enhanced": None, "overlay": None}
    assert payload["model"] is None and payload["width"] is None


def test_build_payload_ok_encodes_data_urls():
    color = np.full((60, 80, 3), 200, np.uint8)
    gray = np.full((60, 80), 240, np.uint8)
    overlay = np.full((30, 40, 3), 120, np.uint8)
    meta = {
        "page_requested": "auto", "page": "idcard", "page_label": "身份证",
        "elapsed_seconds": 1.25, "dpi": 300, "warnings": ["w"],
        "detect": {"chosen": {"model": "fake", "canvas": 1024, "margin": 0.12,
                              "peaks": [0.9, 0.9, 0.9, 0.9], "min_peak": 0.9,
                              "edge_support": 0.8, "score": 0.8}},
        "refine": {"quad": [[0, 0], [10, 0], [10, 10], [0, 10]]},
        "rectify": {"output_normalized": True, "out_width": 80, "out_height": 60,
                    "aspect_w_over_h": 1.333, "expected_w_over_h": 1.585},
        "quality": {"skew_after_deg": 0.1},
    }
    res = RectifyResult(True, "ok", "已矫正", meta=meta, rectified_color=color,
                        rectified_enhanced=gray, overlay=overlay)
    p = build_payload(res)
    assert p["ok"] is True and p["model"] == "fake" and p["width"] == 80 and p["height"] == 60
    assert p["corners"] == meta["refine"]["quad"]
    assert p["detect"]["min_peak"] == 0.9
    for key in ("color", "enhanced", "overlay"):
        assert p["images"][key].startswith("data:image/jpeg;base64,/9j/")
    assert p["warnings"] == ["w"]

    p2 = build_payload(res, include_images=False)
    assert p2["images"] == {"color": None, "enhanced": None, "overlay": None}


# ---------------------------------------------------------------------------
# DocCropService 错误路径（无模型）
# ---------------------------------------------------------------------------
def _jpeg_bytes(size=(320, 240)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, "white").save(buf, "JPEG")
    return buf.getvalue()


def test_process_rejects_empty_oversize_and_garbage(tmp_path):
    svc = DocCropService(tmp_path / "models", models=["lcnet100"],
                         auto_download=False, max_upload_bytes=1024)
    with pytest.raises(InvalidImageError):
        svc.process(b"")
    with pytest.raises(InvalidImageError):
        svc.process(b"x" * 2048)
    with pytest.raises(InvalidImageError):
        svc.process(b"not an image")


def test_process_rejects_too_small_image(tmp_path):
    svc = DocCropService(tmp_path / "models", models=["lcnet100"], auto_download=False)
    buf = io.BytesIO()
    Image.new("RGB", (100, 100), "white").save(buf, "PNG")
    with pytest.raises(InvalidImageError, match="分辨率过低"):
        svc.process(buf.getvalue())


def test_missing_models_raise_unavailable(tmp_path):
    svc = DocCropService(tmp_path / "models", models=["lcnet100"], auto_download=False)
    info = svc.info()
    assert info["ready"] is False
    assert info["missing"] == ["lcnet100"]
    assert info["engine_loaded"] is False
    assert info["last_error"] is None
    with pytest.raises(DocCropUnavailable):
        svc.process(_jpeg_bytes())


def test_warmup_swallows_missing_models(tmp_path):
    svc = DocCropService(tmp_path / "models", models=["lcnet100"], auto_download=False)
    svc.warmup()  # 不抛异常，只记录 last_error
    info = svc.info()
    assert info["engine_loaded"] is False
    assert info["last_error"]