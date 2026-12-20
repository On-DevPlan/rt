#!/usr/bin/env bash
# 构建 rt-assets 镜像用：把 rt 运行时的「冷加载资产」物化到 /assets：
#   models/docaligner/*.onnx    DocAligner 检测权重（~101MB，SHA-256 校验）
#   models/sherpa-onnx-.../*    ASR 流式 zipformer int8 模型（~198MB，SHA-256 校验）
#   ms-playwright/*             Playwright Chromium headless shell（浏览器本体）
#   manifest.txt                版本清单 + content 指纹
#
# 只放数据，不放系统二进制：tesseract / ffmpeg / mihomo 留在主镜像（apt 装），
# 免掉 sysroot 重定位和全容器 LD_LIBRARY_PATH。
#
# ASSETS_CACHE_DIR：可选的下载缓存目录（BuildKit cache mount 挂进来）。
#   设了就先下到缓存目录、再拷进 ASSETS_DIR——这样改 uv.lock 触发重建时，
#   浏览器与权重不会重新下载（缓存里已有 → playwright / 下载器都判定「已存在」）。
#   没设就直接下到 ASSETS_DIR（本地调试用）。
set -euo pipefail

ASSETS_DIR="${ASSETS_DIR:-/assets}"
ASSETS_CACHE_DIR="${ASSETS_CACHE_DIR:-}"
BACKEND_DIR="${BACKEND_DIR:-/tmp/backend}"
SCRIPTS_DIR="$(cd "$(dirname "$0")" && pwd)"
ASR_MODEL_NAME="sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20"

WORK_DIR="$ASSETS_DIR"
if [ -n "$ASSETS_CACHE_DIR" ]; then
  WORK_DIR="$ASSETS_CACHE_DIR"
fi

mkdir -p "$WORK_DIR/models/docaligner" "$WORK_DIR/models/$ASR_MODEL_NAME" "$WORK_DIR/ms-playwright"

echo "== [1/5] Playwright Chromium（headless shell）"
# 浏览器 revision 由 playwright 包版本决定 —— 这里装的是 backend/uv.lock 里那个版本，
# 与主镜像的 playwright 严格一致（不一致会报 "Executable doesn't exist"）。
#
# --only-shell：只装 headless shell（~90MB），完整 chromium 约 170MB。
# ⚠️ 前提是 headless=True。后端唯一的浏览器启动点是
#    sicau_timetable_v2/browser.py 的 chromium.launch(headless=...)，
#    默认值 True（sicau_v2_headless）。要跑有头模式必须去掉 --only-shell。
PLAYWRIGHT_BROWSERS_PATH="$WORK_DIR/ms-playwright" \
  "$BACKEND_DIR/.venv/bin/playwright" install --only-shell chromium

echo "== [2/5] doc_crop DocAligner 权重"
PYTHONPATH="$BACKEND_DIR/src" "$BACKEND_DIR/.venv/bin/python" -m rt_backend.doc_crop.weights \
  --models-dir "$WORK_DIR/models/docaligner"

echo "== [3/5] ASR sherpa-onnx 模型"
"$BACKEND_DIR/.venv/bin/python" "$SCRIPTS_DIR/fetch_asr_model.py" \
  "$WORK_DIR/models/$ASR_MODEL_NAME"

echo "== [4/5] 浏览器冒烟（确认这批资产真能跑起来）"
# 浏览器真起不来是最难查的一类问题（缺系统库 / revision 不匹配），
# 在构建期就炸掉，别留到线上第一次请求。
CHROME=""
for pat in chrome-headless-shell headless_shell; do
  CHROME="$(find "$WORK_DIR/ms-playwright" -type f -name "$pat" | head -1)"
  [ -n "$CHROME" ] && break
done
if [ -z "$CHROME" ]; then
  echo "ERROR: ms-playwright 里找不到 chromium headless shell" >&2
  exit 1
fi
echo "chrome: $CHROME"
"$CHROME" --version
timeout 60 "$CHROME" --no-sandbox --headless --disable-gpu \
  --dump-dom "data:text/html,<h1>ok</h1>" | grep -q ok

echo "== [5/5] 汇总到 $ASSETS_DIR + manifest"
if [ "$WORK_DIR" != "$ASSETS_DIR" ]; then
  mkdir -p "$ASSETS_DIR/models"
  rm -rf "$ASSETS_DIR/ms-playwright" "$ASSETS_DIR/models/docaligner" "$ASSETS_DIR/models/$ASR_MODEL_NAME"
  cp -a "$WORK_DIR/ms-playwright" "$ASSETS_DIR/"
  cp -a "$WORK_DIR/models/docaligner" "$ASSETS_DIR/models/"
  cp -a "$WORK_DIR/models/$ASR_MODEL_NAME" "$ASSETS_DIR/models/"
fi

{
  echo "built_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "os=$(. /etc/os-release; echo "$PRETTY_NAME")"
  echo "arch=$(uname -m)"
  echo "playwright=$("$BACKEND_DIR/.venv/bin/python" -c 'import importlib.metadata as m; print(m.version("playwright"))')"
  echo "asr_model=$ASR_MODEL_NAME"
  ls "$ASSETS_DIR/ms-playwright" | sed 's/^/browser=/'
} > "$ASSETS_DIR/manifest.txt"

# content 指纹：覆盖 assets 下每个文件（sha256sum 的输出行含相对路径）。
# 服务器侧拿它跟宿主卷里已有的 manifest 比：一致 → 跳过 docker cp（几百 MB 不重传）。
CONTENT_FINGERPRINT="$(cd "$ASSETS_DIR" && find . -type f ! -name manifest.txt -print0 \
  | sort -z | xargs -0 sha256sum | sha256sum | cut -d' ' -f1)"
echo "content_fingerprint=$CONTENT_FINGERPRINT" >> "$ASSETS_DIR/manifest.txt"

cat "$ASSETS_DIR/manifest.txt"
du -sh "$ASSETS_DIR"/* | sort -h
echo "== assets ready =="
