# Stage 1: build the React frontend
# 构建上下文是**仓库根**（monorepo：backend/ + frontend/ + deploy/），
# 前端源在 frontend/，所以这里 COPY 的都是 frontend/ 下的路径。
FROM node:20-alpine AS frontend

WORKDIR /app
# NPM_REGISTRY：可选，构建机连不上 registry.npmjs.org 时传镜像源（本地构建用）。
# CI 不传 → 走默认 registry，行为不变。lockfile v9 只存 integrity 不存 URL，换源不用改锁文件。
# ⚠️ corepack 自己下载 pnpm 本体走的是 COREPACK_NPM_REGISTRY（不认 --registry），
#    两个都要给，否则会卡在 "Error when performing the request to registry.npmjs.org/pnpm"。
ARG NPM_REGISTRY=""
ENV COREPACK_NPM_REGISTRY=${NPM_REGISTRY}
RUN corepack enable

# 只拷依赖清单：未变动时 pnpm install 这一层直接命中缓存（改业务代码不会重装依赖）
COPY frontend/package.json frontend/pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile ${NPM_REGISTRY:+--registry="$NPM_REGISTRY"}

# 只拷前端源码（不拷 backend/ 与 deploy/，避免改后端时前端层缓存失效）
COPY frontend/ ./
RUN pnpm run build

# Stage 2: FastAPI backend
# ⚠️ 基础镜像与 Dockerfile.assets 的 builder 同款（python:3.12-slim-bookworm）：
#    资产镜像里不放系统二进制，所以这条约束现在主要影响 playwright 的 apt 依赖一致性。
FROM python:3.12-slim-bookworm

RUN pip install --no-cache-dir uv

COPY deploy/supervisord.conf /etc/supervisord.conf
COPY backend/ /app/backend/

# nginx/supervisor 是进程管理器；ffmpeg/tesseract 是后端直接 subprocess 调用的命令行
# 工具（island_cut 抽帧 / doc_crop 判方向）——体积小且与调用点强耦合，留在主镜像。
# 不搬到资产卷：搬过去就要 sysroot 重定位 + 全容器 LD_LIBRARY_PATH，风险远大于收益。
# APT_MIRROR：可选，构建机连不上 deb.debian.org 时传镜像源（本地构建用，
# 如 https://mirrors.tencent.com/debian）。CI 不传 → 走官方源，行为不变。
ARG APT_MIRROR=""
# ⚠️ 末尾的 `|| true` 必须用括号只包住最后那条 rm —— 否则 `A && B && C || true` 会让
#    整条链在 apt-get install 失败时也返回 0，产生一个「成功但没装上包」的层并被缓存
#    （本地踩过：缓存层里 curl/nginx 都缺失，下一步直接 /bin/sh: curl: not found）。
RUN set -eux; \
    if [ -n "$APT_MIRROR" ]; then \
      sed -i "s#http://deb.debian.org/debian-security#${APT_MIRROR}-security#; s#http://deb.debian.org/debian#${APT_MIRROR}#" \
        /etc/apt/sources.list.d/debian.sources; \
    fi; \
    apt-get update && apt-get install -y --no-install-recommends \
    nginx supervisor ca-certificates curl libatomic1 ffmpeg \
    tesseract-ocr tesseract-ocr-osd \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /var/log /var/run \
    && (rm -f /etc/nginx/sites-enabled/default /etc/nginx/sites-available/default 2>/dev/null || true)

# mihomo sidecar（Clash.Meta 内核）：订阅代理边车，仅容器内回环 7890/9090。
# amd64 默认 compatible 构建（老 CPU 安全，慢可忽略）；要极致性能可换 mihomo-linux-amd64-<ver>.gz
# MIHOMO_URL：可选，覆盖下载地址（本地构建连不上 github.com 时用，例如指向已下好的
# 二进制文件 file:///…）。CI 不传 → 走官方 release，行为不变。
ARG MIHOMO_VERSION=v1.19.32
ARG MIHOMO_URL=""
RUN set -eux; arch="$(uname -m)"; \
    case "$arch" in \
      x86_64) a=amd64-compatible ;; \
      aarch64) a=arm64 ;; \
      *) echo "unsupported arch: $arch" && exit 1 ;; \
    esac; \
    url="${MIHOMO_URL:-https://github.com/MetaCubeX/mihomo/releases/download/${MIHOMO_VERSION}/mihomo-linux-${a}-${MIHOMO_VERSION}.gz}"; \
    curl -fsSL -o /tmp/mihomo.gz "$url"; \
    gzip -d -c /tmp/mihomo.gz > /usr/local/bin/mihomo; \
    chmod +x /usr/local/bin/mihomo; rm -f /tmp/mihomo.gz; \
    /usr/local/bin/mihomo -v

COPY deploy/nginx.conf /etc/nginx/nginx.conf
COPY --from=frontend /app/dist /usr/share/nginx/html

WORKDIR /app/backend
ENV PYTHONPATH=/app/backend/src
RUN uv sync --no-dev --frozen

# ---- 资产卷（rt-assets 镜像）----
# 权重（DocAligner / ASR zipformer）和浏览器（Chromium headless shell）在**构建期**
# 就下载校验好，打进 rt-assets 纯数据镜像；部署侧物化到宿主机 $APP_DIR/data/assets，
# 容器里只读挂到 /app/assets。于是：
#   · 主镜像每次构建不再重复下载几百 MB（浏览器本体 + 两套权重）
#   · 资产跨镜像/跨版本复用，服务器侧按指纹比对，没变就整轮跳过
#   · 服务仍然是一个容器 + 一个数据卷
ENV PLAYWRIGHT_BROWSERS_PATH=/app/assets/ms-playwright
ENV RT_ASSETS_DIR=/app/assets

# Chromium 的**系统依赖**用 apt 装进主镜像；浏览器本体在资产卷里
# （PLAYWRIGHT_BROWSERS_PATH 指过去）。这里只装依赖、不下浏览器——
# 之前是 `playwright install --with-deps chromium`，浏览器本体（约 170MB）
# 跟着进了主镜像，每次构建都要重下。
RUN apt-get update \
    && uv run --no-dev --frozen playwright install-deps chromium \
    && rm -rf /var/lib/apt/lists/*

# 用同一份 Python 源生成 mihomo stub 基础配置（supervisord 首启复制到 /data/mihomo）
RUN uv run --no-dev python -c "from rt_backend.proxy.config_builder import write_base_yaml; write_base_yaml('/app/mihomo-base.yaml', stub=True)"

# ---- 资产源指纹：主镜像自声明「我需要哪一版资产」----
# 部署侧拿它跟宿主卷里 assets/source.fingerprint 比，不一致就 fail-fast。
# 少了这道检查，资产没跟着代码更新时 doc_crop / ASR 会**静默降级**
# （ASR 就是这么在生产上死掉的：模型目录从来没被挂进去过）。
COPY deploy/assets/prepare_assets.sh deploy/assets/fetch_asr_model.py deploy/assets/fingerprint.sh /app/assets-src/
COPY deploy/Dockerfile.assets /app/assets-src/Dockerfile.assets
COPY backend/src/rt_backend/doc_crop/weights.py /app/assets-src/weights.py
COPY backend/uv.lock /app/assets-src/uv.lock
RUN bash /app/assets-src/fingerprint.sh /app/assets-src/uv.lock \
        /app/assets-src/Dockerfile.assets /app/assets-src/prepare_assets.sh \
        /app/assets-src/fetch_asr_model.py /app/assets-src/weights.py \
        > /app/assets.source_fingerprint \
    && cat /app/assets.source_fingerprint

EXPOSE 80

CMD ["sh", "-c", "supervisord -c /etc/supervisord.conf & nginx -g 'daemon off;'"]
