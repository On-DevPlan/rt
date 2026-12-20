#!/usr/bin/env bash
# 资产「源指纹」：/assets 的内容会不会变。
#
# 输入 = 定义资产内容的那些文件（Dockerfile.assets / prepare_assets.sh /
#       fetch_asr_model.py / doc_crop 的 weights.py）+ playwright 版本
#       （从 uv.lock 取 —— 浏览器 revision 跟着 playwright 包版本走）。
#
# 不重复维护任何模型哈希：哈希的唯一真相在 weights.py 与 fetch_asr_model.py 里，
# 这里只对「定义这些哈希的文件」本身做 sha256，所以永远不会和它们漂移。
#
# 只哈希文件**内容**（不含路径）+ playwright 版本 → 与调用点的相对路径无关，
# CI（仓库根布局）和主镜像（/app/assets-src 布局）算出来是同一个值。
#
# 用法：fingerprint.sh <uv.lock> <file> [file...]
set -euo pipefail

if [ "$#" -lt 2 ]; then
  echo "用法: $0 <uv.lock> <file> [file...]" >&2
  exit 2
fi

UV_LOCK="$1"
shift

PLAYWRIGHT_VERSION="$(grep -A1 '^name = "playwright"$' "$UV_LOCK" \
  | grep -m1 '^version' | cut -d'"' -f2 || true)"
if [ -z "$PLAYWRIGHT_VERSION" ]; then
  echo "ERROR: 未能从 $UV_LOCK 解析 playwright 版本" >&2
  exit 1
fi

{
  sha256sum "$@" | awk '{print $1}' | sort
  printf 'playwright=%s\n' "$PLAYWRIGHT_VERSION"
} | sha256sum | cut -d' ' -f1
