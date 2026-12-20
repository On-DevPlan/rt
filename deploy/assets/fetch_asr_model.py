#!/usr/bin/env python3
"""下载固定版本/固定校验值的 sherpa-onnx streaming zipformer 双语 zh-en（int8）模型文件。

来源：https://huggingface.co/csukuangfj/sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20
只拉 rt 的 ASR 引擎实际加载的 4 个文件（encoder/decoder/joiner int8 + tokens.txt），共 ~189MiB。
"""
from __future__ import annotations

import hashlib
import sys
import urllib.request
from pathlib import Path

BASE_URL = (
    "https://huggingface.co/csukuangfj/"
    "sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20/resolve/main"
)

# filename -> (size_bytes, sha256)
FILES: dict[str, tuple[int, str]] = {
    "tokens.txt": (
        56_317,
        "a8e0e4ec53810e433789b54a5c0134a7eaa2ffca595a6334d54c00da858841d3",
    ),
    "encoder-epoch-99-avg-1.int8.onnx": (
        181_895_032,
        "8fa764187a261844f859d7143ebaa563af5d10adfece4c18a8f414c88cba2a9b",
    ),
    "decoder-epoch-99-avg-1.int8.onnx": (
        13_091_040,
        "1a70c593d71e53f023f5f55b0b4cfff5055abb786ee3992e5f63dc2e273cc4fa",
    ),
    "joiner-epoch-99-avg-1.int8.onnx": (
        3_228_404,
        "1ed689c5ed19dbaa725d9d191bb4822b5f4855a39e1ffd28cbc1f340d25b2ee0",
    ),
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            block = f.read(1 << 20)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def main() -> int:
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    for name, (size, sha) in FILES.items():
        dst = out / name
        if dst.is_file() and dst.stat().st_size == size and sha256_file(dst) == sha:
            print(f"present     {name}")
            continue
        url = f"{BASE_URL}/{name}"
        print(f"downloading {name} ({size / 1e6:.1f} MB) <- {url}", flush=True)
        part = dst.with_suffix(dst.suffix + ".part")
        h = hashlib.sha256()
        got = 0
        req = urllib.request.Request(url, headers={"User-Agent": "rt-assets/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=180) as resp, open(part, "wb") as f:
                while True:
                    block = resp.read(1 << 20)
                    if not block:
                        break
                    f.write(block)
                    h.update(block)
                    got += len(block)
            if got != size:
                raise RuntimeError(f"size mismatch: {got} != {size}")
            digest = h.hexdigest()
            if digest != sha:
                raise RuntimeError(f"sha256 mismatch: {digest} != {sha}")
            part.replace(dst)
        except Exception:
            part.unlink(missing_ok=True)
            raise
        print(f"ok          {name}")
    print("ASR model ready:", sorted(p.name for p in out.iterdir()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())