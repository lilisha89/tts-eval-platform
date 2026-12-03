#!/usr/bin/env bash
# TTS 评测平台启动：在发布包根目录运行 bash start.sh
# 默认 http://localhost:8790；管理员 admin / admin123（可用 EVAL_ADMIN_PASSWORD 覆盖）
# 可用 PORT / HOST 环境变量覆盖端口与监听地址
set -e
ROOT="$(cd "$(dirname "$0")" && pwd)"
PY="python3"
[ -x "$ROOT/.venv/bin/python" ] && PY="$ROOT/.venv/bin/python"
"$PY" -c "import fastapi, uvicorn, httpx, openpyxl" 2>/dev/null || "$PY" -m pip install -q -r "$ROOT/requirements.txt"
cd "$ROOT"
exec "$PY" eval_platform/server.py
