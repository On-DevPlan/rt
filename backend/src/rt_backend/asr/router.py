"""ASR HTTP/WS 端点（前缀 /api/asr）。"""
from typing import Callable

from fastapi import APIRouter, Depends, Request, WebSocket

from .engine import DEFAULT_SAMPLE_RATE, StreamingAsrEngine
from .schemas import AsrStatusResponse
from .service import run_session


def build_router(
    engine_provider: Callable[[Request], StreamingAsrEngine | None],
    settings,
) -> APIRouter:
    """`engine_provider` 返回 app.state 上的引擎（未启用时为 None）。"""
    router = APIRouter(prefix="/api/asr", tags=["asr"])
    active = 0  # 单事件循环内自增自减之间无 await，无需锁

    def _engine(request: Request) -> StreamingAsrEngine | None:
        return engine_provider(request)

    @router.get("/status", response_model=AsrStatusResponse)
    async def status(engine: StreamingAsrEngine | None = Depends(_engine)):
        return AsrStatusResponse(
            enabled=engine is not None,
            model=engine.name if engine else None,
            sample_rate=engine.sample_rate if engine else DEFAULT_SAMPLE_RATE,
            active_sessions=active,
            max_sessions=settings.asr_max_sessions,
        )

    @router.websocket("/ws")
    async def asr_ws(
        ws: WebSocket,
        engine: StreamingAsrEngine | None = Depends(_engine),
    ):
        nonlocal active
        if engine is None:
            await ws.accept()
            await ws.send_json(
                {
                    "type": "error",
                    "message": "ASR 未启用（模型未部署或 ASR_ENABLED=0），见 GET /api/asr/status",
                }
            )
            await ws.close(1011)
            return
        if active >= settings.asr_max_sessions:
            await ws.accept()
            await ws.send_json(
                {
                    "type": "error",
                    "message": f"并发会话已满（{settings.asr_max_sessions}），稍后重试",
                }
            )
            await ws.close(1013)
            return

        active += 1
        try:
            await run_session(
                ws,
                engine,
                idle_timeout_sec=settings.asr_idle_timeout_sec,
                max_frame_bytes=settings.asr_max_frame_bytes,
            )
        finally:
            active -= 1

    return router
