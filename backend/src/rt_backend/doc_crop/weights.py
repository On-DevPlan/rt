"""DocAligner 1.1.1 ONNX 权重清单与下载器（Apache-2.0, DocsaidLab）。

权重共 ~101MB，**不进 git、也不烤进主镜像**：
- 生产：由 rt-assets 资产镜像在构建期下载 + 校验 SHA-256，物化到宿主机
  `$APP_DIR/data/assets` 后只读挂到容器的 `/app/assets`（权重落在
  `/app/assets/models/docaligner`），跨镜像 / 跨版本复用。
  服务启动预热 / 首次请求发现权重缺失时自动调用本模块下载并校验 SHA-256 —— 这是
  资产卷没挂上时的兜底路径，资产卷正常时不会触发。
- 本地开发：`DOC_CROP_MODEL_DIR=<dir> uv run python -m rt_backend.doc_crop.weights --models-dir <dir>`

下载地址与校验值来自官方文档 https://docsaid.org/en/models/docaligner
（对应 catalog/SHA256SUMS.txt）；每个文件落盘前校验 SHA-256，失败自动重试。
"""
from __future__ import annotations

import argparse
import hashlib
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Iterable

DOCALIGNER_BASE_URL = "https://docsaid.org/downloads/docaligner"
DEFAULT_MODELS: tuple[str, ...] = ("fastvit_sa24", "lcnet100", "fastvit_t8")

# name -> 文件名 / 大小 / SHA-256（官方 SHA256SUMS） / 下载 URL（URL 路径里的短哈希 = sha256 前 16 位）
MODEL_SPECS: dict[str, dict] = {
    "lcnet100": {
        "filename": "lcnet100_h_e_bifpn_256_fp32.onnx",
        "size": 4_767_987,
        "sha256": "f4117b786e3a18470f3865c93f3c2bd69d9b998edd60f385574a5c665e79594e",
    },
    "fastvit_t8": {
        "filename": "fastvit_t8_h_e_bifpn_256_fp32.onnx",
        "size": 13_167_814,
        "sha256": "950070fd4a46e25d46db7c35d0ed77612d9063f70d4543c7c504f0da6a943a89",
    },
    "fastvit_sa24": {
        "filename": "fastvit_sa24_h_e_bifpn_256_fp32.onnx",
        "size": 83_084_930,
        "sha256": "7f9f5a8935b2eb22b3ee0245d34996063f54562df390d34714af2d76928695bc",
    },
}

for _name, _spec in MODEL_SPECS.items():
    _spec["url"] = f"{DOCALIGNER_BASE_URL}/{_spec['sha256'][:16]}/{_spec['filename']}"


def model_path(models_dir: str | Path, name: str) -> Path:
    return Path(models_dir) / MODEL_SPECS[name]["filename"]


def is_present(models_dir: str | Path, name: str) -> bool:
    """快速可用性判断：文件存在且大小与官方一致（全量 SHA 校验只在下载 / --verify 时做）。"""
    p = model_path(models_dir, name)
    try:
        return p.is_file() and p.stat().st_size == MODEL_SPECS[name]["size"]
    except OSError:
        return False


def sha256_file(path: str | Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            block = f.read(chunk)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def download_model(name: str, models_dir: str | Path, *, timeout: float = 60.0,
                   retries: int = 3, log: Callable[[str], None] | None = None) -> str:
    """下载单个权重到 models_dir/<filename>（先写 .part，SHA-256 校验通过后原子改名）。

    返回 "present"（本地已有）或 "downloaded"；失败抛 RuntimeError。
    """
    spec = MODEL_SPECS[name]
    dst = model_path(models_dir, name)
    if is_present(models_dir, name):
        return "present"
    models_dir = Path(models_dir)
    models_dir.mkdir(parents=True, exist_ok=True)
    part = dst.with_suffix(dst.suffix + ".part")
    last_err: Exception | None = None
    for attempt in range(1, max(1, retries) + 1):
        try:
            if log:
                log(f"[doc_crop] 下载 {spec['filename']} ({spec['size'] / 1e6:.1f} MB) "
                    f"第 {attempt}/{retries} 次 ← {spec['url']}")
            req = urllib.request.Request(spec["url"], headers={"User-Agent": "rt-backend/doc-crop"})
            h = hashlib.sha256()
            got = 0
            with urllib.request.urlopen(req, timeout=timeout) as resp, open(part, "wb") as out:
                while True:
                    block = resp.read(1 << 18)
                    if not block:
                        break
                    out.write(block)
                    h.update(block)
                    got += len(block)
            if got != spec["size"]:
                raise RuntimeError(f"大小不符：期望 {spec['size']}，实际 {got}")
            digest = h.hexdigest()
            if digest != spec["sha256"]:
                raise RuntimeError(f"SHA-256 不符：期望 {spec['sha256']}，实际 {digest}")
            part.replace(dst)
            if log:
                log(f"[doc_crop] ✓ {spec['filename']} 下载并校验通过")
            return "downloaded"
        except Exception as exc:  # noqa: BLE001 — 网络/校验错误统一重试
            last_err = exc
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
            if log:
                log(f"[doc_crop] ✗ {spec['filename']} 第 {attempt} 次失败: {exc}")
            if attempt < retries:
                time.sleep(min(2.0 * attempt, 6.0))
    raise RuntimeError(f"下载 {spec['filename']} 失败: {last_err}")


def ensure_models(models_dir: str | Path, names: Iterable[str] | None = None, *,
                  timeout: float = 60.0, retries: int = 3,
                  log: Callable[[str], None] | None = None) -> dict[str, str]:
    """确保指定权重可用。返回 {name: "present" | "downloaded" | "failed: ..."}。"""
    wanted = list(names) if names is not None else list(DEFAULT_MODELS)
    report: dict[str, str] = {}
    for name in wanted:
        if name not in MODEL_SPECS:
            report[name] = f"failed: 未知模型变体 {name!r}"
            continue
        try:
            report[name] = download_model(name, models_dir, timeout=timeout, retries=retries, log=log)
        except Exception as exc:  # noqa: BLE001
            report[name] = f"failed: {exc}"
    return report


def ok_values(report: dict[str, str]) -> bool:
    return all(v in ("present", "downloaded") for v in report.values())


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="下载/校验 DocAligner ONNX 权重（不进 git）")
    ap.add_argument("--models-dir", required=True, help="权重存放目录")
    ap.add_argument("--models", default=",".join(DEFAULT_MODELS), help="逗号分隔的变体名")
    ap.add_argument("--retries", type=int, default=3)
    ap.add_argument("--timeout", type=float, default=60.0, help="单次请求超时秒数")
    ap.add_argument("--verify", action="store_true", help="对本地已有文件做全量 SHA-256 校验")
    ap.add_argument("--check-only", action="store_true", help="只检查不下载")
    args = ap.parse_args(argv)

    names = [n.strip() for n in args.models.split(",") if n.strip()]
    unknown = [n for n in names if n not in MODEL_SPECS]
    if unknown:
        print(f"未知模型变体: {unknown}，可选: {list(MODEL_SPECS)}", file=sys.stderr)
        return 2

    models_dir = Path(args.models_dir)
    if args.verify:
        for n in names:
            p = model_path(models_dir, n)
            if not p.is_file():
                print(f"MISSING {n}: {p}")
                continue
            digest = sha256_file(p)
            status = "OK" if digest == MODEL_SPECS[n]["sha256"] else "SHA_MISMATCH"
            print(f"{status:12s} {n}: {p} ({p.stat().st_size} bytes)")
        return 0

    if args.check_only:
        for n in names:
            print(f"{'present' if is_present(models_dir, n) else 'missing':8s} {n}: {model_path(models_dir, n)}")
        return 0 if all(is_present(models_dir, n) for n in names) else 1

    report = ensure_models(models_dir, names, timeout=args.timeout, retries=args.retries,
                           log=lambda msg: print(msg, flush=True))
    for n, v in report.items():
        print(f"{v:12s} {n}")
    return 0 if ok_values(report) else 1


if __name__ == "__main__":
    raise SystemExit(_main())