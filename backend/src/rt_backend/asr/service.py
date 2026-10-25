"""WS 会话驱动：音频二进制帧进 → 引擎解码 → JSON 文字帧出。

入站（客户端 → 服务端）：
- 首个 text 帧：{"type":"start","sample_rate":16000}（必须首发）
- 之后 binary 帧：16kHz / 单声道 / s16le 原始 PCM（无 wav 头），单帧 ≤ asr_max_frame_bytes
- text 帧：{"type":"flush"} 手动把当前发言定稿；{"type":"stop"} 结束会话

出站（服务端 → 客户端，均为 JSON text 帧）：
- {"type":"ready","model":str,"sample_rate":int}   握手成功
- {"type":"partial","text":str}                    增量识别（非空且变化才发）
- {"type":"final","text":str}                      一句话定稿（端点/flush/stop 触发；非空才发）
- {"type":"stopped"}                               stop 的确认
- {"type":"error","message":str}                   协议错误/未启用，随后服务端关闭连接
"""
import asyncio
import json
import logging

from starlette.websockets import WebSocket

from .engine import StreamingAsrEngine
from .schemas import AsrStartMessage

logger = logging.getLogger(__name__)

START_HANDSHAKE_TIMEOUT_SEC = 10.0


def _parse_json(raw: str) -> dict | None:
    try:
        obj = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return obj if isinstance(obj, dict) else None


async def run_session(
    ws: WebSocket,
    engine: StreamingAsrEngine,
    *,
    idle_timeout_sec: int,
    max_frame_bytes: int,
) -> None:
    """单条 WS 连接的完整生命周期；协议错误以 error+close 收场，不向调用方抛异常。"""

    async def fail(message: str, code: int = 1008) -> None:
        try:
            await ws.send_json({"type": "error", "message": message})
            await ws.close(code)
        except Exception:  # noqa: BLE001 — 对端可能已断开
            pass

    await ws.accept()

    # --- 握手：首帧必须是 start ---
    try:
        msg = await asyncio.wait_for(ws.receive(), timeout=START_HANDSHAKE_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        await fail("start 握手超时")
        return
    if msg["type"] == "websocket.disconnect":
        return
    raw = msg.get("text")
    if not raw:
        await fail("首帧必须是 {type:'start'} 文本帧")
        return
    obj = _parse_json(raw)
    try:
        req = AsrStartMessage.model_validate(obj) if obj else None
    except Exception:  # noqa: BLE001 — pydantic ValidationError
        req = None
    if req is None:
        await fail("start 消息格式不合法")
        return
    if req.sample_rate != engine.sample_rate:
        await fail(
            f"仅支持 {engine.sample_rate}Hz 采样率（客户端请用 AudioContext({engine.sample_rate}) 采集重采样）"
        )
        return
    await ws.send_json(
        {"type": "ready", "model": engine.name, "sample_rate": engine.sample_rate}
    )

    # --- 音频循环 ---
    session = engine.create_session()
    last_partial = ""
    try:
        while True:
            try:
                msg = await asyncio.wait_for(ws.receive(), timeout=idle_timeout_sec)
            except asyncio.TimeoutError:
                await ws.send_json(
                    {"type": "error", "message": f"{idle_timeout_sec}s 无消息，会话超时关闭"}
                )
                await ws.close(1000)
                return
            if msg["type"] == "websocket.disconnect":
                return

            audio = msg.get("bytes")
            if audio is not None:
                if len(audio) > max_frame_bytes:
                    await fail(f"单帧音频超限（>{max_frame_bytes}B），请缩小分片")
                    return
                text = await asyncio.to_thread(session.feed, audio)
                if text and text != last_partial:
                    last_partial = text
                    await ws.send_json({"type": "partial", "text": text})
                if await asyncio.to_thread(session.is_endpoint):
                    final = await asyncio.to_thread(session.finalize)
                    last_partial = ""
                    if final:
                        await ws.send_json({"type": "final", "text": final})
                continue

            raw = msg.get("text")
            if not raw:
                continue
            obj = _parse_json(raw)
            kind = obj.get("type") if obj else None
            if kind == "flush":
                final = await asyncio.to_thread(session.finalize)
                last_partial = ""
                if final:
                    await ws.send_json({"type": "final", "text": final})
            elif kind == "stop":
                final = await asyncio.to_thread(session.finalize)
                tail = await asyncio.to_thread(session.finish)
                full = final + tail
                if full:
                    await ws.send_json({"type": "final", "text": full})
                await ws.send_json({"type": "stopped"})
                await ws.close(1000)
                return
            else:
                await fail("未知消息类型（支持 flush / stop）")
                return
    finally:
        try:
            await asyncio.to_thread(session.close)
        except Exception:  # noqa: BLE001 — 清理路径
            pass
