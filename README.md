# RT

一个偏框架形态的 React 示例项目，目标不是堆页面，而是把“发现、注册、路由、元数据、隔离”收拢成一套稳定约定。
后端是 FastAPI，两者在同一个 monorepo 里，最后打成**一个容器**对外服务。

## 目录结构（monorepo）

```text
backend/     FastAPI 后端（uv 管理，src layout）
frontend/    React 前端（pnpm + Vite）
deploy/      镜像与运行期配置
  Dockerfile            主镜像（多阶段：node 构建前端 → python 运行）
  Dockerfile.assets     资产镜像（权重 / 浏览器，纯数据 FROM scratch）
  nginx.conf            → /etc/nginx/nginx.conf
  supervisord.conf      → /etc/supervisord.conf
  assets/               prepare_assets.sh / fetch_asr_model.py / fingerprint.sh
docs/        设计文档
.github/     workflows（deploy.yml / assets.yml）
```

所有镜像的构建上下文都是**仓库根**：`docker build -f deploy/Dockerfile .`

## 核心思路（前端）

- `frontend/src/modules/**/module.meta.js` 负责集中定义模块、页面、组件元数据。
- 发现阶段只 `eager` 导入元数据文件，不在启动时逐个异步探测页面组件。
- 页面和组件通过 `import.meta.glob` 延迟加载，减少首屏扫描和初始执行成本。
- 每个模块自带 `pages/`、`widgets/`，天然隔离，注册时自动进入统一 registry。

## 开发

所有前端命令都在 `frontend/` 下跑（包管理器 `pnpm`，锁文件 `frontend/pnpm-lock.yaml`）：

```bash
cd frontend
pnpm install
pnpm dev            # vite 开发服务器，端口 81
pnpm dev:all        # 前端 + 后端一起起（后端在 8080）
pnpm backend        # 只起后端
pnpm parse:algos    # TOML → JSON（算法可视化数据）
```

后端单独跑：

```bash
cd backend
PYTHONPATH=src uv run uvicorn rt_backend.main:app --reload --port 8080
```

## 部署

- 主镜像 `rt`：多阶段构建（node:20-alpine 构建前端 → python:3.12-slim-bookworm 运行），
  容器内 nginx（80）+ supervisord（mihomo 边车、uvicorn 8080），宿主映射端口 `81`。
- 大资产（DocAligner / ASR 权重、Chromium 浏览器）走独立的 `rt-assets` 纯数据镜像：
  构建期下载校验，物化到宿主机卷后只读挂进主容器，主镜像不再重复下载。
  详见 [docs/assets-image.md](docs/assets-image.md)。
- GitHub Actions：`deploy.yml` 构建并流式推送主镜像；`assets.yml` **仅手动触发**，
  负责刷新资产卷。日常 push 不碰任何大文件。
