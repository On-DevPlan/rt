"""Application settings loaded from environment via pydantic-settings."""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_host: str = "0.0.0.0"
    app_port: int = 8080
    log_level: str = "INFO"

    sicau_default_semester: str = "2025-2026-2"
    sicau_request_timeout_sec: int = 30

    # --- SICAU timetable v2 (WebVPN + Playwright) ---
    # ⚠️ 资产卷里只装了 chromium **headless shell**（比完整 chromium 省 ~80MB）：
    #    设成 False（有头模式）会找不到可执行文件。真要有头模式，去掉
    #    Dockerfile.assets 里 `playwright install --only-shell chromium` 的 --only-shell
    #    重建资产镜像。
    sicau_v2_headless: bool = True
    sicau_v2_browser_timeout_ms: int = 60_000
    sicau_v2_total_timeout_sec: int = 90
    sicau_v2_captcha_max_retries: int = 3
    # 智谱 BigModel API key — GLM-4.6V-Flash 用于验证码识别（ddddocr 对该校验证码不准）
    sicau_v2_glm_api_key: str = ""

    # --- Anime season (yuc.wiki + bangumi fallback) ---
    anime_cache_ttl_sec: int = 21600  # 6h，契约 §3.5
    anime_upstream_timeout_sec: int = 15

    tts_cache_db_path: str = "./tts_cache.db"

    # --- ASR（实时语音转文字：WS 音频入 / JSON 文字出，sherpa-onnx 流式 zipformer）---
    # 模型缺目录 / 加载失败自动降级为禁用（WS 报错提示），不阻塞应用启动。
    # 模型由 rt-assets 资产镜像提供：构建期下载 + SHA-256 校验，物化到宿主机卷后
    # 只读挂到 /app/assets —— 运行期不再下载。本地开发用 ASR_MODEL_DIR 指到自己的
    # 模型目录，或直接 `python deploy/assets/fetch_asr_model.py <dir>` 下载。
    asr_enabled: bool = True
    asr_model_dir: str = "/app/assets/models/sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20"
    asr_num_threads: int = 1  # 2C2G：单线程解码，并发容量靠 asr_max_sessions 限
    asr_max_sessions: int = 2  # 并发识别会话上限，超限 WS 以 1013 拒绝
    asr_idle_timeout_sec: int = 120  # 会话无消息多久后服务端主动关闭
    asr_max_frame_bytes: int = 65536  # 单个音频二进制帧上限（≈2s@16k/s16）

    # --- Proxy sidecar（mihomo 边车：订阅 URL → 白名单模块出站代理）---
    proxy_data_dir: str = ""  # 空 = 系统临时目录 / rt_proxy；生产挂 /data
    mihomo_api_base: str = "http://127.0.0.1:9090"  # external-controller（仅容器内回环）
    mihomo_mixed_port: int = 7890  # mixed-port（仅容器内回环）
    proxy_subscription_timeout_sec: int = 20
    proxy_restore_wait_sec: float = 5.0  # 启动时等 mihomo 就绪的最长秒数

    # --- Island cut (临时持久化，TTL 后清扫) ---
    island_cut_dir: str = ""  # 空 = 系统临时目录 / rt_island_cut
    island_cut_ttl_min: int = 60

    # --- Island cut video (MP4 → GIF) ---
    video_island_dir: str = ""  # 空 = 系统临时目录 / rt_island_cut_video
    video_island_ttl_min: int = 60

    # --- Reversing（F12 逆向挑战，无状态）---
    # PoW 前导零比特数。20 位在纯 JS 下约 1–3 秒。
    # 注意：主盐不在这里——它在 reversing/data/shards.json，与碎片同源，
    # 由 .tool/reversing-gen/gen.mjs 生成。改盐必须重跑生成器。
    reversing_pow_bits: int = 20

    # --- Doc crop（证件/文档主体裁剪：DocAligner ONNX + OpenCV，无状态不存储）---
    # 模型目录：权重（~101MB）不进 git、也不烤进主镜像——由 rt-assets 资产镜像提供
    # （构建期下载 + SHA-256 校验），部署侧物化到宿主机卷后只读挂到 /app/assets。
    # 本地开发用 DOC_CROP_MODEL_DIR 指到自己的权重目录；权重缺失时启动预热 /
    # 首次请求会自动下载并校验 SHA-256（资产卷没挂上时的兜底路径）。
    doc_crop_model_dir: str = "/app/assets/models/docaligner"
    doc_crop_models: str = "fastvit_sa24,lcnet100,fastvit_t8"  # 逗号分隔的 DocAligner 变体
    doc_crop_auto_download: bool = True  # 权重缺失时：启动预热 / 首次请求自动从 docsaid.org 下载并校验 SHA-256
    doc_crop_max_upload_mb: int = 25  # 上传上限（nginx client_max_body_size=50m 留余量给 multipart 开销）
    doc_crop_threads: int = 0  # onnxruntime intra-op 线程数，0=自动


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()