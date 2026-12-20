"""证件/文档主体裁剪模块（DocAligner ONNX 四角检测 + OpenCV 透视矫正）。

无状态：上传图片 → 内存里检测四边/拉正/增强 → 直接回图或 JSON，不落盘、不保存任何上传内容。

运行依赖 onnxruntime / opencv-python-headless（numpy / pillow 已有）：二者已由 ddddocr 锁定在
backend/uv.lock 中（Linux 标记安装 opencv-python-headless），`uv sync --no-dev --frozen` 即会装上。
"""