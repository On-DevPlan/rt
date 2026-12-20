"""doc_crop 路由测试：注入假引擎（不加载 ONNX、不联网），覆盖 json / image / debug / 错误映射。"""
import base64
import io

import numpy as np
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from rt_backend.doc_crop.pipeline import RectifyResult
from rt_backend.doc_crop.router import build_router
from rt_backend.doc_crop.service import DocCropService


class _FakeEngine:
    """替代 DocumentRectifier：记录入参，返回固定的 ndarray 结果。"""

    model_names = ["fake-model"]

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.calls: list[dict] = []

    def process(self, img, dpi=300, deskew=True, rotate="auto", enhance=True, page="auto"):
        self.calls.append({"shape": tuple(img.shape), "dpi": dpi, "deskew": deskew,
                           "rotate": rotate, "enhance": enhance, "page": page})
        if self.fail:
            return RectifyResult(False, "failed", "未检测到完整纸张（四角置信度不足）",
                                 meta={"page_requested": page, "elapsed_seconds": 0.01})
        color = np.full((120, 180, 3), 210, np.uint8)
        enh = np.full((120, 180), 240, np.uint8) if enhance else None
        overlay = np.full((60, 90, 3), 128, np.uint8)
        meta = {
            "image": {"width": 320, "height": 240}, "models": self.model_names[1:] or ["fake"],
            "dpi": dpi, "page_requested": page, "page": "idcard", "page_label": "身份证",
            "elapsed_seconds": 0.42,
            "detect": {"chosen": {"model": "fake-model", "canvas": 1024, "margin": 0.12,
                                  "peaks": [0.9, 0.85, 0.88, 0.8], "min_peak": 0.8,
                                  "edge_support": 0.9, "score": 0.77}},
            "refine": {"quad": [[1, 2], [300, 1], [299, 238], [2, 239]]},
            "rectify": {"output_normalized": page == "idcard", "out_width": 180, "out_height": 120,
                        "aspect_w_over_h": 1.75, "expected_w_over_h": 1.58517},
            "quality": {"skew_after_deg": 0.0, "clipped_sides": []},
            "warnings": ["示例警告"],
        }
        return RectifyResult(True, "ok", "已矫正", meta=meta, rectified_color=color,
                             rectified_enhanced=enh, overlay=overlay)


def _make_client(tmp_path, *, fail=False, inject_engine=True, max_upload_bytes=25 * 1024 * 1024):
    svc = DocCropService(tmp_path / "models", models=["lcnet100"], auto_download=False,
                         max_upload_bytes=max_upload_bytes)
    engine = _FakeEngine(fail=fail)
    if inject_engine:
        svc._engine = engine  # 绕过 ONNX 加载，直接注入假引擎
    app = FastAPI()
    app.include_router(build_router(lambda request: svc))
    return TestClient(app), engine, svc


def _image_bytes(size=(320, 240), fmt="JPEG") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, "white").save(buf, fmt)
    return buf.getvalue()


def _post(client, path="/api/doc-crop/rectify", data=None, name="src.jpg", mime="image/jpeg"):
    return client.post(path, files={"file": (name, data if data is not None else _image_bytes(), mime)})


# ---------------------------------------------------------------------------
def test_health_reports_model_status(tmp_path):
    client, _, _ = _make_client(tmp_path)
    r = client.get("/api/doc-crop/health")
    assert r.status_code == 200
    body = r.json()
    assert body["ready"] is False and body["missing"] == ["lcnet100"]
    assert body["engine_loaded"] is True  # 假引擎已注入


def test_json_mode_returns_payload_and_data_urls(tmp_path):
    client, engine, _ = _make_client(tmp_path)
    r = _post(client, "/api/doc-crop/rectify?mode=json&page=idcard&dpi=200")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["status"] == "ok" and body["message"] == "已矫正"
    assert body["page_requested"] == "idcard" and body["page"] == "idcard"
    assert body["model"] == "fake-model"
    assert body["width"] == 180 and body["height"] == 120 and body["dpi"] == 200
    assert body["output_normalized"] is True
    assert len(body["corners"]) == 4
    assert body["detect"]["min_peak"] == 0.8
    for key in ("color", "enhanced", "overlay"):
        assert body["images"][key].startswith("data:image/jpeg;base64,")
    raw = base64.b64decode(body["images"]["enhanced"].split(",", 1)[1])
    assert raw[:2] == b"\xff\xd8"
    call = engine.calls[-1]
    assert call["page"] == "idcard" and call["dpi"] == 200 and call["shape"] == (240, 320, 3)


def test_image_mode_returns_jpeg_with_headers(tmp_path):
    client, _, _ = _make_client(tmp_path)
    r = _post(client, "/api/doc-crop/rectify?mode=image&output=enhanced&page=a4")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"
    assert r.headers["x-doc-status"] == "ok"
    assert r.headers["x-doc-page"] == "idcard"
    assert r.headers["x-doc-model"] == "fake-model"
    assert r.headers["x-doc-out-size"] == "180x120"
    assert r.headers["x-doc-elapsed"]
    assert r.content[:2] == b"\xff\xd8"


def test_debug_mode_returns_overlay(tmp_path):
    client, _, _ = _make_client(tmp_path)
    r = _post(client, "/api/doc-crop/rectify?mode=debug")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert r.content[:2] == b"\xff\xd8"


def test_enhance_false_returns_null_enhanced(tmp_path):
    client, engine, _ = _make_client(tmp_path)
    r = _post(client, "/api/doc-crop/rectify?mode=json&enhance=false")
    assert r.status_code == 200
    body = r.json()
    assert body["images"]["enhanced"] is None
    assert body["images"]["color"].startswith("data:image/jpeg;base64,")
    assert engine.calls[-1]["enhance"] is False


def test_failed_detection_json_returns_422_with_ok_false(tmp_path):
    client, _, _ = _make_client(tmp_path, fail=True)
    r = _post(client, "/api/doc-crop/rectify?mode=json")
    assert r.status_code == 422
    body = r.json()
    assert body["ok"] is False and body["status"] == "failed"
    assert "未检测到" in body["message"]
    assert body["images"] == {"color": None, "enhanced": None, "overlay": None}


def test_failed_detection_image_returns_422_detail(tmp_path):
    client, _, _ = _make_client(tmp_path, fail=True)
    r = _post(client, "/api/doc-crop/rectify?mode=image")
    assert r.status_code == 422
    assert r.json()["status"] == "failed" and "未检测到" in r.json()["detail"]


def test_invalid_image_returns_400(tmp_path):
    client, _, _ = _make_client(tmp_path)
    r = _post(client, data=b"not an image")
    assert r.status_code == 400
    assert "无法解码" in r.json()["detail"]


def test_too_small_image_returns_400(tmp_path):
    client, _, _ = _make_client(tmp_path)
    r = _post(client, data=_image_bytes((100, 100), "PNG"), mime="image/png")
    assert r.status_code == 400 and "分辨率过低" in r.json()["detail"]


def test_empty_file_returns_400(tmp_path):
    client, _, _ = _make_client(tmp_path)
    r = _post(client, data=b"")
    assert r.status_code == 400


def test_oversize_returns_413(tmp_path):
    client, _, _ = _make_client(tmp_path, max_upload_bytes=512)
    r = _post(client, data=_image_bytes())
    assert r.status_code == 413


def test_bad_enum_params_rejected_with_422(tmp_path):
    client, _, _ = _make_client(tmp_path)
    for qs in ("page=nope", "mode=crop", "output=gray", "rotate=45", "dpi=9999"):
        r = _post(client, f"/api/doc-crop/rectify?{qs}")
        assert r.status_code == 422, qs
        assert isinstance(r.json()["detail"], list)


def test_missing_models_returns_503(tmp_path):
    client, _, _ = _make_client(tmp_path, inject_engine=False)
    r = _post(client, "/api/doc-crop/rectify?mode=json")
    assert r.status_code == 503
    assert "裁剪模型不可用" in r.json()["detail"]