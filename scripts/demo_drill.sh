#!/usr/bin/env bash
# 卸卷演练端到端演示 + 实测校验：对运行中的规划器服务走完整演练流程，
# 包括卸卷受阻、删除仍占用、前缀同名卷分别计算、放行关闸、批外卷不受影响、
# 以及 confirm/start 并发竞态校验。
#
# 用法：
#   docker compose up --build            # 或本地：.venv/bin/uvicorn app.main:app --port 8000
#   BASE=http://127.0.0.1:8000 ./scripts/demo_drill.sh
#
# 交互版可直接打开 http://localhost:8000/docs，在 /drills 分组里按顺序 Try it out。
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
HERE="$(cd "$(dirname "$0")" && pwd)"

# 优先使用项目 venv 的 Python（若存在），否则用系统 python3（驱动仅用标准库）。
if [[ -x "$HERE/../.venv/bin/python" ]]; then
  PY="$HERE/../.venv/bin/python"
else
  PY="$(command -v python3)"
fi

exec "$PY" "$HERE/drill_demo.py" --base "$BASE" "$@"
