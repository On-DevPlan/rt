"""doc_crop 接口的响应模型（Pydantic，仅用于接口文档与 JSON 字段约定）。"""
from __future__ import annotations

from pydantic import BaseModel, Field


class RectifyImages(BaseModel):
    color: str | None = Field(default=None, description="彩色透视矫正图（JPEG data URL）")
    enhanced: str | None = Field(default=None, description="增强扫描件（JPEG data URL；enhance=false 时为 null）")
    overlay: str | None = Field(default=None, description="检测叠加预览（JPEG data URL，长边 ≤ 1600）")


class DetectInfo(BaseModel):
    model: str = Field(description="胜出的 DocAligner 变体名")
    canvas: int | None = Field(default=None, description="letterbox 画布边长")
    margin: float | None = Field(default=None, description="letterbox 留边比例")
    peaks: list[float] = Field(default_factory=list, description="四角热图峰值（TL,TR,BR,BL）")
    min_peak: float | None = None
    edge_support: float | None = Field(default=None, description="四边的图像梯度支撑度 0~1")
    score: float | None = None


class RectifyResponse(BaseModel):
    ok: bool
    status: str = Field(description="ok=已矫正；ok_clipped=纸张有边被画幅裁切；failed=未检出完整主体")
    message: str
    page_requested: str = Field(description="请求的版式：auto / a4 / idcard")
    page: str | None = Field(default=None, description="实际采用的版式：idcard / a4 / doc")
    page_label: str | None = None
    model: str | None = Field(default=None, description="胜出的 DocAligner 变体")
    elapsed_seconds: float | None = None
    dpi: int | None = None
    width: int | None = None
    height: int | None = None
    aspect: float | None = Field(default=None, description="矫正后实测宽高比 W/H")
    expected_aspect: float | None = Field(default=None, description="该版式的标准宽高比")
    output_normalized: bool | None = Field(default=None, description="是否按标准物理尺寸归一化（如身份证 85.6×54mm）")
    corners: list[list[float]] | None = Field(default=None, description="精修后四角（原图像素坐标 TL,TR,BR,BL）")
    skew_after_deg: float | None = Field(default=None, description="矫正后残余倾斜角（度，绝对值越小越正）")
    warnings: list[str] = Field(default_factory=list)
    detect: DetectInfo | None = None
    images: RectifyImages = Field(default_factory=RectifyImages)


class DocCropInfo(BaseModel):
    ready: bool = Field(description="至少有一个模型权重可用")
    engine_loaded: bool = Field(description="ONNX 会话是否已加载到内存")
    models: list[str] = Field(description="配置启用的变体")
    available: list[str] = Field(description="本地权重就绪的变体")
    missing: list[str] = Field(description="本地缺失的变体（auto_download 开启时会在首次请求/预热时拉取）")
    models_dir: str
    last_error: str | None = None