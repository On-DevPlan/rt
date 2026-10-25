"""ASR 请求/响应模型（HTTP 层；WS 消息见 service.py 模块注释与 docs/asr-service.md）。"""
from typing import Literal

from pydantic import BaseModel, Field

from .engine import DEFAULT_SAMPLE_RATE


class AsrStartMessage(BaseModel):
    """WS 首帧（客户端 → 服务端）。"""

    type: Literal["start"]
    sample_rate: int = DEFAULT_SAMPLE_RATE


class AsrStatusResponse(BaseModel):
    enabled: bool
    model: str | None = None
    sample_rate: int = DEFAULT_SAMPLE_RATE
    active_sessions: int = 0
    max_sessions: int = Field(0, description="并发上限（超限时 WS 以 1013 拒绝）")
