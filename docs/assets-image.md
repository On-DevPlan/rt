# 资产镜像（rt-assets）与数据卷

## 为什么有这个东西

rt 的运行时里有三类东西：

| 类别 | 例子 | 特点 |
|---|---|---|
| 代码 | 前端 dist、后端 Python 包 | 每次发布都要变 |
| 运行时 | nginx、supervisor、uvicorn、mihomo、tesseract、ffmpeg | 小、跟调用点强耦合 |
| **资产** | DocAligner ONNX 权重、ASR zipformer 模型、Chromium 浏览器 | **大、版本稳定、与代码无关** |

资产以前有两个去处，都不好：

- **烤进主镜像** → 每次 `docker build` 都要重下（浏览器 ~170MB + 两套权重 ~300MB），
  镜像变大，`docker save | scp` 传得也慢。
- **运行期冷下载** → 容器起来后第一次请求才去下载，跨境网络慢、失败率高，
  权重缺失时功能**静默降级**（ASR 就是这么在生产上死掉的：模型目录从来没被挂进去过）。

现在资产走第三条路：**单独的纯数据镜像 `rt-assets` → 物化到宿主机卷 → 只读挂进主容器**。

```
GitHub Actions                服务器                          容器
─────────────                ──────                          ─────
Assets workflow
  build rt-assets (scratch)
  docker save ──── scp ────▶ docker load
                             docker cp → data/assets/
                                                        -v data/assets:/app/assets:ro
                                                          ├─ models/docaligner/*.onnx
                                                          ├─ models/sherpa-onnx-.../*
                                                          └─ ms-playwright/chromium-*/
```

## 镜像里放什么、不放什么

**放（纯数据，无系统依赖）**

- `models/docaligner/*.onnx` — DocAligner 检测权重（~101MB，SHA-256 校验）
- `models/sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20/*` — ASR 模型（~198MB，SHA-256 校验）
- `ms-playwright/*` — Chromium headless shell（浏览器本体）
- `manifest.txt` — 版本清单 + `content_fingerprint`

**不放**

- `tesseract` / `ffmpeg` / `mihomo` —— 留在主镜像用 apt / curl 装。它们体积小、
  跟后端的 subprocess 调用点强耦合；搬进资产卷就得做 sysroot 重定位 + 全容器
  `LD_LIBRARY_PATH`，那是最容易搞挂 python/nginx 主进程的地方。
- 系统共享库 / 字体 / tessdata —— 同上。资产卷保持「纯数据」还有个好处：
  不依赖发行版，换机迁移不会 ABI 不匹配。

Chromium 的**系统依赖**（libnss3/libatk/…）用 `playwright install-deps chromium`
装在**主镜像**里（纯 apt，不下浏览器）；浏览器本体在资产卷里，
由 `PLAYWRIGHT_BROWSERS_PATH=/app/assets/ms-playwright` 指过去。

## 两道指纹闸门

改前端、改后端业务代码，都**不该**触发任何资产下载。两道闸门保证这一点：

| 闸门 | 算什么 | 变了会怎样 |
|---|---|---|
| `source_fingerprint` | 定义资产内容的文件（`deploy/Dockerfile.assets` / `deploy/assets/prepare_assets.sh` / `fetch_asr_model.py` / `doc_crop/weights.py`）+ playwright 版本的 sha256 | → 重建资产镜像，重新物化 |
| `content_fingerprint` | `/assets` 下每个文件的 sha256 汇总 | → 只重新物化（内容真变了） |

两者都由 `deploy/assets/fingerprint.sh` 算，**只哈希文件内容、不哈希路径**，
所以 CI（仓库根布局）和主镜像（`/app/assets-src` 布局）算出来是同一个值。
模型哈希本身**不重复维护**——唯一真相在 `doc_crop/weights.py` 和
`fetch_asr_model.py` 里，指纹只哈希「定义这些哈希的文件」。

流程：

1. Assets workflow 算 `source_fingerprint` → ssh 读服务器上记的值 → **一致就整轮跳过**
   （不构建、不下载、不上传）。
2. 不一致 → 构建 `rt-assets`（BuildKit `cache-from/to: type=gha` + 下载目录走
   cache mount → 浏览器和权重的下载能命中缓存，不重下）。
3. 构建完读镜像里的 `content_fingerprint` → ssh 比对服务器上的 → **一致就跳过上传**
   （几百 MB 不重传），只刷新 `source.fingerprint`。
4. 不一致 → tarball 传过去 → `docker cp` 物化到 `data/assets`。

## 部署侧的对账

主镜像里有个 `/app/assets.source_fingerprint`，是**主镜像自声明「我需要哪一版资产」**。

Deploy workflow 在**停旧容器之前**先对账：

- 服务器上没有 `data/assets/source.fingerprint` → 直接失败，提示先跑 Assets workflow
- 指纹对不上 → 直接失败，提示等 Assets workflow 跑完再重跑

宁可部署失败，也不能让容器带着缺失的资产起来 —— 那样 doc_crop / ASR 会静默降级，
排查起来比部署失败难得多。

## 迁移

迁移单元 = **镜像 tar + `data/` 目录**，不是单个容器：

```bash
# 打包
docker save rt:latest | gzip > rt.tar.gz
tar czf data.tar.gz -C ~/app data

# 换机
docker load < rt.tar.gz && tar xzf data.tar.gz -C ~/app
```

`data/` 里有 mihomo 配置、tts 缓存，和 `data/assets/` 里的资产卷。

> 想要「只迁容器」的话，把 `data/assets` 换成 Docker 命名卷
> （`docker volume create rt_assets` + 用资产镜像做播种容器），迁移就变成
> 镜像 tar + 卷 tar。代价是卷内容不如目录直观，运维排查反而不方便。

## 相关文件

| 文件 | 作用 |
|---|---|
| `deploy/Dockerfile` | 主镜像（应用 + 运行时；只装浏览器系统依赖，不下浏览器） |
| `deploy/Dockerfile.assets` | 资产镜像（builder 阶段下载 + 校验，最终 `FROM scratch`） |
| `deploy/assets/prepare_assets.sh` | 下载浏览器与两套权重，生成 manifest 与 content 指纹 |
| `deploy/assets/fetch_asr_model.py` | 下载 ASR 模型（固定版本 + 固定 SHA-256） |
| `deploy/assets/fingerprint.sh` | 算 source 指纹（CI 与主镜像共用） |
| `deploy/nginx.conf` / `deploy/supervisord.conf` | 运行期配置（随主镜像 COPY 进 `/etc`） |
| `.github/workflows/assets.yml` | 资产镜像（**仅手动触发**；两道指纹闸门） |
| `.github/workflows/deploy.yml` | 主镜像构建部署（挂载资产卷 + 指纹对账） |

## 已知约束

- 资产卷里只装了 **Chromium headless shell**。后端唯一的浏览器启动点是
  `sicau_timetable_v2/browser.py` 的 `chromium.launch(headless=...)`，默认 True。
  要有头模式，去掉 `prepare_assets.sh` 里 `--only-shell` 重建资产镜像。
- 资产卷**只读**。权重缺失时后端的自动下载兜底会失败（会记日志）——这是有意的：
  资产卷没挂上属于部署事故，不该在运行期偷偷下载几百 MB。
- 首次上线这套架构必须**先跑一次 Assets workflow**，否则 Deploy 会在对账处失败
  （旧容器不会被停掉）。
