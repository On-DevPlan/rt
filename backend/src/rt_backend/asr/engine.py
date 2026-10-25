"""ASR 引擎抽象 + sherpa-onnx 流式实现 + 测试用 Fake。

引擎层是同步 API（CPU 解码），service 层负责包进 asyncio.to_thread。
选型（2026-10）：sherpa-onnx streaming zipformer bilingual zh-en（int8）——
真·块级流式（~100ms 粒度出 partial）、中英混合、CPU 单线程 RTF<0.3，
模型 ~95MB / 内存 ~350MB，是 2C2G 容器里唯一现实的实时方案。

会话句柄协议：
- feed(pcm_s16le) -> str   喂 16kHz 单声道 PCM16，即时解码，返回当前累积文本
- is_endpoint() -> bool    端点检测（尾静音判定一句话说完）
- finalize() -> str        定稿当前发言并复位，返回定稿文本；之后可继续 feed
- finish() -> str          会话收尾：flush 残余音频，返回自上次 finalize 后的文本
- close()                  释放
"""
import logging
from pathlib import Path
from typing import Protocol

logger = logging.getLogger(__name__)

DEFAULT_SAMPLE_RATE = 16000


def pick_onnx(directory: Path, prefix: str) -> Path:
    """在模型目录里挑一个 onnx 文件；优先 int8 量化版（质量损失可忽略，体积/内存减半）。"""
    int8 = sorted(directory.glob(f"{prefix}*-int8.onnx"))
    plain = sorted(directory.glob(f"{prefix}*.onnx"))
    files = int8 or plain
    if not files:
        raise FileNotFoundError(f"ASR 模型目录缺少 {prefix}*.onnx: {directory}")
    return files[0]


def model_dir_ready(directory: Path) -> bool:
    """模型目录是否包含 tokens.txt 和三件套（粗检，不加载 onnx）。"""
    if not directory.is_dir():
        return False
    if not (directory / "tokens.txt").is_file():
        return False
    return all(pick_ok(directory, p) for p in ("encoder", "decoder", "joiner"))


def pick_ok(directory: Path, prefix: str) -> bool:
    return bool(sorted(directory.glob(f"{prefix}*-int8.onnx"))) or bool(
        sorted(directory.glob(f"{prefix}*.onnx"))
    )


class StreamingAsrSession(Protocol):
    def feed(self, pcm_s16le: bytes) -> str: ...
    def is_endpoint(self) -> bool: ...
    def finalize(self) -> str: ...
    def finish(self) -> str: ...
    def close(self) -> None: ...


class StreamingAsrEngine(Protocol):
    name: str
    sample_rate: int

    def create_session(self) -> StreamingAsrSession: ...
    def close(self) -> None: ...


class SherpaOnnxEngine:
    """sherpa-onnx 流式 zipformer（transducer, greedy）。一个 recognizer 共享模型，
    每条会话一个 stream，识别状态互相独立。"""

    sample_rate = DEFAULT_SAMPLE_RATE

    def __init__(self, model_dir: str | Path, num_threads: int = 1):
        import sherpa_onnx  # 延迟导入：模型缺失时本模块仍可加载（测试/降级路径）

        model_dir = Path(model_dir)
        self.name = model_dir.name
        self._recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(
            tokens=str(model_dir / "tokens.txt"),
            encoder=str(pick_onnx(model_dir, "encoder")),
            decoder=str(pick_onnx(model_dir, "decoder")),
            joiner=str(pick_onnx(model_dir, "joiner")),
            num_threads=num_threads,
            sample_rate=self.sample_rate,
            feature_dim=80,
            decoding_method="greedy_search",
            provider="cpu",
        )
        logger.info("asr: 模型已加载 %s（threads=%d）", self.name, num_threads)

    def create_session(self) -> "SherpaSession":
        return SherpaSession(self._recognizer, self.sample_rate)

    def close(self) -> None:
        self._recognizer = None


class SherpaSession:
    def __init__(self, recognizer, sample_rate: int):
        self._recognizer = recognizer
        self._stream = recognizer.create_stream()
        self._sample_rate = sample_rate

    def _drain(self) -> None:
        while self._recognizer.is_ready(self._stream):
            self._recognizer.decode_stream(self._stream)

    def feed(self, pcm_s16le: bytes) -> str:
        import numpy as np

        if len(pcm_s16le) % 2:  # s16le 必须偶数字节，容忍半字节截断
            pcm_s16le = pcm_s16le[:-1]
        if not pcm_s16le:
            return self._recognizer.get_result(self._stream)
        samples = np.frombuffer(pcm_s16le, dtype="<i2").astype(np.float32) / 32768.0
        self._stream.accept_waveform(self._sample_rate, samples)
        self._drain()
        return self._recognizer.get_result(self._stream)

    def is_endpoint(self) -> bool:
        return self._recognizer.is_endpoint(self._stream)

    def finalize(self) -> str:
        text = self._recognizer.get_result(self._stream)
        self._recognizer.reset(self._stream)
        return text

    def finish(self) -> str:
        self._stream.input_finished()
        self._drain()
        return self._recognizer.get_result(self._stream)

    def close(self) -> None:
        self._stream = None


class FakeAsrEngine:
    """确定性假引擎：每 3200B（100ms@16k/s16）出 1 个字，累计 3s 触发端点。
    只用于测试 WS 协议编排，不装 sherpa-onnx 也能跑。"""

    sample_rate = DEFAULT_SAMPLE_RATE
    name = "fake-zh-en"

    BYTES_PER_CHAR = 3200
    ENDPOINT_AFTER_BYTES = 48_000

    def __init__(self) -> None:
        self.closed = False

    def create_session(self) -> "FakeSession":
        return FakeSession(self)

    def close(self) -> None:
        self.closed = True


class FakeSession:
    def __init__(self, engine: FakeAsrEngine):
        self._engine = engine
        self._since_reset = 0

    def feed(self, pcm_s16le: bytes) -> str:
        self._since_reset += len(pcm_s16le)
        return self._text()

    def _text(self) -> str:
        n = self._since_reset // self._engine.BYTES_PER_CHAR
        return "测" * n

    def is_endpoint(self) -> bool:
        return self._since_reset >= self._engine.ENDPOINT_AFTER_BYTES

    def finalize(self) -> str:
        text = self._text()
        self._since_reset = 0
        return text

    def finish(self) -> str:
        return ""  # 假引擎没有残余缓冲

    def close(self) -> None:
        pass


def build_engine(
    model_dir: str, *, enabled: bool = True, num_threads: int = 1
) -> StreamingAsrEngine | None:
    """按配置构建生产引擎；模型缺失/加载失败时降级 None（不阻塞应用启动）。"""
    if not enabled:
        logger.info("asr: ASR_ENABLED=0，未启用")
        return None
    path = Path(model_dir)
    if not model_dir_ready(path):
        logger.warning("asr: 模型目录不可用，ASR 禁用: %s", path)
        return None
    try:
        return SherpaOnnxEngine(path, num_threads=num_threads)
    except Exception as e:  # noqa: BLE001 — 降级路径，任何加载失败都不该打死应用
        logger.warning("asr: 模型加载失败，ASR 禁用: %s", e)
        return None
