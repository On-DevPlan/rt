"""FastAPI application factory."""
from contextlib import asynccontextmanager
from pathlib import Path
import tempfile
import threading

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .asr.engine import build_engine
from .core.config import get_settings
from .core.http import HttpClientHolder
from .core.logging import configure_logging, request_id_middleware
from .doc_crop.service import DocCropService
from .island_cut.store import IslandJobStore
from .island_cut.video_apng.store import IslandVideoApngJobStore
from .island_cut.video_island.store import IslandVideoJobStore
from .island_cut.video_sheet.store import IslandSheetJobStore
from .island_cut.video_webp.store import IslandVideoWebPJobStore
from .proxy.mihomo import MihomoClient
from .proxy.service import ProxyClientView, ProxyService
from .sicau_timetable_v2.browser import PlaywrightHolder
from .tts.cache import TTSCache


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging(settings.log_level)

    http_holder = HttpClientHolder(timeout=float(settings.sicau_request_timeout_sec))
    await http_holder.start()
    app.state.http = http_holder

    # mihomo 边车编排（订阅/开关状态恢复；mihomo 未就绪时降级直连，不阻塞启动）
    proxy_root = (
        Path(settings.proxy_data_dir)
        if settings.proxy_data_dir
        else Path(tempfile.gettempdir()) / "rt_proxy"
    )
    proxy_service = ProxyService(
        store_dir=proxy_root,
        mihomo=MihomoClient(settings.mihomo_api_base),
        settings=settings,
    )
    app.state.proxy = proxy_service
    await proxy_service.restore_on_startup(http_holder)

    v2_browser = PlaywrightHolder(headless=settings.sicau_v2_headless)
    await v2_browser.start()
    app.state.v2_browser = v2_browser

    tts_cache = TTSCache(settings.tts_cache_db_path)
    app.state.tts_cache = tts_cache

    # ASR 引擎（模型缺失/加载失败降级禁用，不阻塞启动）
    app.state.asr_engine = build_engine(
        settings.asr_model_dir,
        enabled=settings.asr_enabled,
        num_threads=settings.asr_num_threads,
    )

    island_root = (
        Path(settings.island_cut_dir)
        if settings.island_cut_dir
        else Path(tempfile.gettempdir()) / "rt_island_cut"
    )
    app.state.island_store = IslandJobStore(
        root=island_root, ttl_sec=settings.island_cut_ttl_min * 60
    )

    # Doc crop（证件/文档主体裁剪）：无状态不存储；模型懒加载，后台线程预热（缺权重时自动下载并校验）
    doc_crop_models = tuple(m.strip() for m in settings.doc_crop_models.split(",") if m.strip())
    app.state.doc_crop = DocCropService(
        settings.doc_crop_model_dir,
        doc_crop_models,
        threads=settings.doc_crop_threads,
        auto_download=settings.doc_crop_auto_download,
        max_upload_bytes=settings.doc_crop_max_upload_mb * 1024 * 1024,
    )
    threading.Thread(target=app.state.doc_crop.warmup, name="doc-crop-warmup", daemon=True).start()

    try:
        yield
    finally:
        asr_engine = getattr(app.state, "asr_engine", None)
        if asr_engine is not None:
            asr_engine.close()
        await proxy_service.close()
        await http_holder.close()
        await v2_browser.close()
        tts_cache.close()


def create_app() -> FastAPI:
    settings = get_settings()

    app = FastAPI(
        title="rt-backend",
        version="0.1.0",
        lifespan=lifespan,
    )

    # CORS (open, like the previous TTS server)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # request_id middleware
    @app.middleware("http")
    async def _rid(request, call_next):
        return await request_id_middleware(request, call_next)

    # video-sheet 整模块封锁（预览是其中 11MB/job 的浪费 + OOM 风险）
    # 取消封锁：删除此中间件 或 改 path 不以 /api/island-cut/video-sheet 开头
    @app.middleware("http")
    async def _lock_sheet_module(request, call_next):
        if request.url.path.startswith("/api/island-cut/video-sheet"):
            from fastapi.responses import JSONResponse
            return JSONResponse(
                {"detail": "video-sheet 模块维护中（预览机制暂禁用）", "locked": True},
                status_code=503,
            )
        return await call_next(request)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    # Routers mounted with dependency providers that read from app.state
    from fastapi import Request as _Req

    def _tts_cache_dep(request: _Req) -> TTSCache:
        return request.app.state.tts_cache

    def _http_dep(request: _Req) -> HttpClientHolder:
        return request.app.state.http

    def _proxy_dep(request: _Req) -> ProxyService:
        return request.app.state.proxy

    # 白名单代理：外部 httpx 模块的路由改用本 provider。路由拿到的是按模块名
    # 动态解析 client 的视图（enabled 且模块在白名单 → mihomo 代理，否则直连），
    # 开关/白名单改动即时生效。module 取值须与 /api/proxy/allowlist 里的名字一致。
    def _proxied_http_dep(module: str):
        def _dep(request: _Req) -> ProxyClientView:
            return ProxyClientView(request.app.state.http, request.app.state.proxy, module)

        return _dep

    from .tts.router import build_router as _build_tts
    app.include_router(_build_tts(_tts_cache_dep))

    from .sicau_timetable.router import build_router as _build_sicau_old
    app.include_router(_build_sicau_old(_proxied_http_dep("sicau_timetable"), settings))

    from .sicau_timetable_v2.router import build_router as _build_sicau_v2

    def _v2_browser_dep(request: _Req) -> PlaywrightHolder:
        return request.app.state.v2_browser

    app.include_router(_build_sicau_v2(_v2_browser_dep, settings))

    from .bilibili_history.router import build_router as _build_bili
    app.include_router(_build_bili(_proxied_http_dep("bilibili_history")))

    from .bilibili_crawler.router import build_router as _build_bili_crawler
    app.include_router(_build_bili_crawler(_proxied_http_dep("bilibili_crawler")))

    from .bilibili_tools.router import build_router as _build_bili_tools
    app.include_router(_build_bili_tools(_proxied_http_dep("bilibili_tools")))

    from .skill_seekers.router import build_router as _build_skill_seekers
    app.include_router(_build_skill_seekers(_proxied_http_dep("skill_seekers")))

    from .mediacrawler.router import build_router as _build_mediacrawler
    app.include_router(_build_mediacrawler(_proxied_http_dep("mediacrawler")))

    from .tetris_ai.router import build_router as _build_tetris
    app.include_router(_build_tetris())

    from .anime_season.router import build_router as _build_anime
    app.include_router(_build_anime(_proxied_http_dep("anime_season"), settings))

    from .proxy.router import build_router as _build_proxy
    app.include_router(_build_proxy(_http_dep, _proxy_dep))

    def _island_store_dep(request: _Req) -> IslandJobStore:
        return request.app.state.island_store

    from .island_cut.router import build_router as _build_island_cut
    app.include_router(_build_island_cut(_island_store_dep))

    video_root = (
        Path(settings.video_island_dir)
        if settings.video_island_dir
        else Path(tempfile.gettempdir()) / "rt_island_cut_video"
    )
    app.state.video_store = IslandVideoJobStore(
        root=video_root, ttl_sec=settings.video_island_ttl_min * 60
    )

    def _island_video_store_dep(request: _Req) -> IslandVideoJobStore:
        return request.app.state.video_store

    from .island_cut.video_island.router import build_video_router as _build_video_island
    app.include_router(_build_video_island(_island_video_store_dep))

    webp_root = (
        Path(settings.video_island_dir)
        if settings.video_island_dir
        else Path(tempfile.gettempdir()) / "rt_island_cut_video_webp"
    )
    app.state.video_webp_store = IslandVideoWebPJobStore(
        root=webp_root, ttl_sec=settings.video_island_ttl_min * 60
    )

    def _island_video_webp_store_dep(request: _Req) -> IslandVideoWebPJobStore:
        return request.app.state.video_webp_store

    from .island_cut.video_webp.router import build_webp_router as _build_video_webp
    app.include_router(_build_video_webp(_island_video_webp_store_dep))

    apng_root = (
        Path(settings.video_island_dir)
        if settings.video_island_dir
        else Path(tempfile.gettempdir()) / "rt_island_cut_video_apng"
    )
    app.state.video_apng_store = IslandVideoApngJobStore(
        root=apng_root, ttl_sec=settings.video_island_ttl_min * 60
    )

    def _island_video_apng_store_dep(request: _Req) -> IslandVideoApngJobStore:
        return request.app.state.video_apng_store

    from .island_cut.video_apng.router import build_apng_router as _build_video_apng
    app.include_router(_build_video_apng(_island_video_apng_store_dep))

    sheet_root = (
        Path(settings.video_island_dir)
        if settings.video_island_dir
        else Path(tempfile.gettempdir()) / "rt_island_cut_video_sheet"
    )
    app.state.sheet_store = IslandSheetJobStore(
        root=sheet_root, ttl_sec=settings.video_island_ttl_min * 60
    )

    def _island_sheet_store_dep(request: _Req) -> IslandSheetJobStore:
        return request.app.state.sheet_store

    from .island_cut.video_sheet.router import build_sheet_router as _build_video_sheet
    app.include_router(_build_video_sheet(_island_sheet_store_dep))

    from .reversing.router import build_router as _build_reversing
    app.include_router(_build_reversing(settings))

    from .asr.router import build_router as _build_asr

    def _asr_engine_dep(request: _Req):
        return getattr(request.app.state, "asr_engine", None)

    app.include_router(_build_asr(_asr_engine_dep, settings))

    from .doc_crop.router import build_router as _build_doc_crop

    def _doc_crop_dep(request: _Req) -> DocCropService:
        return request.app.state.doc_crop

    app.include_router(_build_doc_crop(_doc_crop_dep))

    return app


app = create_app()