"""证件/文档主体裁剪 HTTP 端点（/api/doc-crop/*）。

端点全部为同步 def：ONNX 推理 + OpenCV 是 CPU 密集，FastAPI 会把它们丢进线程池，不阻塞事件循环。
无状态：上传的图片只在内存里处理（BytesIO / ndarray），不写临时文件、不保存任何内容。
"""
from __future__ import annotations

import json
import logging
import time
from typing import Callable

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse

from .schemas import DocCropInfo, RectifyResponse
from .service import (
    DocCropService, DocCropUnavailable, InvalidImageError,
    build_payload, encode_jpeg,
)

log = logging.getLogger(__name__)

IMAGE_JPEG_QUALITY = 93


def build_router(service_provider: Callable[[Request], DocCropService]) -> APIRouter:
    router = APIRouter(prefix="/api/doc-crop", tags=["doc-crop"])

    def _svc(request: Request) -> DocCropService:
        return service_provider(request)

    @router.get("/health", response_model=DocCropInfo, summary="模型权重/引擎就绪状态")
    def health(svc: DocCropService = Depends(_svc)):
        return svc.info()

    @router.post(
        "/rectify",
        summary="上传身份证/文档照片 → 检测主体四边 → 透视拉正 → 返回裁剪图（或 JSON）",
        response_model=RectifyResponse,
        responses={
            200: {"content": {"image/jpeg": {}}, "description": "image/debug 模式返回图片字节；json 模式返回 RectifyResponse"},
            422: {"model": RectifyResponse, "description": "未检测到完整主体（json 模式）或失败原因（image 模式 detail）"},
            503: {"description": "模型权重不可用"},
        },
    )
    def rectify(
        file: bytes = File(..., description="图片文件（JPG / PNG / WebP 等）"),
        mode: str = Query("image", pattern="^(image|json|debug)$",
                          description="image=直接回 JPEG；json=元数据 + base64 图；debug=只回检测叠加图"),
        output: str = Query("enhanced", pattern="^(color|enhanced)$",
                            description="image 模式回彩色矫正图（color）还是增强扫描件（enhanced）"),
        dpi: int = Query(300, ge=72, le=600, description="输出分辨率（A4 高 297mm、身份证高 54mm 换算像素）"),
        deskew: bool = Query(True, description="用印刷直线做残余倾斜/剪切微调"),
        enhance: bool = Query(True, description="是否生成增强扫描件"),
        rotate: str = Query("auto", pattern="^(auto|0|90|180|270)$",
                            description="auto=自动判正立；或显式指定顺时针旋转角度"),
        page: str = Query("auto", pattern="^(auto|a4|idcard)$",
                          description="auto=按内容自动判定；a4=竖版 A4 文档；idcard=横版身份证/卡证"),
        svc: DocCropService = Depends(_svc),
    ):
        if not file:
            raise HTTPException(status_code=400, detail="空文件")
        if len(file) > svc.max_upload_bytes:
            raise HTTPException(status_code=413,
                                detail=f"文件过大（>{svc.max_upload_bytes // (1024 * 1024)}MB）")

        t0 = time.perf_counter()
        try:
            res = svc.process(file, page=page, dpi=dpi, deskew=deskew, enhance=enhance, rotate=rotate)
        except InvalidImageError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except DocCropUnavailable as exc:
            print(f"[doc_crop] 模型不可用: {exc}", flush=True)  # 打到容器 stderr 日志，便于部署排查
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        log.info("doc-crop page=%s->%s status=%s mode=%s %dx%d in %dms",
                 page, res.meta.get("page"), res.status, mode,
                 res.meta.get("rectify", {}).get("out_width", 0),
                 res.meta.get("rectify", {}).get("out_height", 0), elapsed_ms)

        if mode == "json":
            payload = build_payload(res, include_images=True)
            return JSONResponse(status_code=200 if res.ok else 422, content=payload)

        if not res.ok:
            return JSONResponse(status_code=422, content={"status": "failed", "detail": res.message})

        headers = {
            "X-Doc-Status": res.status,
            "X-Doc-Page": str(res.meta.get("page") or ""),
            "X-Doc-Model": str(res.meta["detect"]["chosen"]["model"]),
            "X-Doc-Out-Size": f'{res.meta["rectify"]["out_width"]}x{res.meta["rectify"]["out_height"]}',
            "X-Doc-Corners": json.dumps(res.meta["refine"]["quad"]),
            "X-Doc-Elapsed": f"{res.meta.get('elapsed_seconds', time.perf_counter() - t0):.2f}",
        }
        if mode == "debug":
            arr = res.overlay
        elif output == "enhanced" and res.rectified_enhanced is not None:
            arr = res.rectified_enhanced
        else:
            arr = res.rectified_color
        raw = encode_jpeg(arr, IMAGE_JPEG_QUALITY)
        if raw is None:
            raise HTTPException(status_code=500, detail="JPEG 编码失败")
        return Response(content=raw, media_type="image/jpeg", headers=headers)

    return router