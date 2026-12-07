#!/usr/bin/env bash
# 端到端演示：对运行中的规划器服务依次发起四个场景。
# 用法：BASE=http://127.0.0.1:8000 ./scripts/demo.sh
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
HERE="$(cd "$(dirname "$0")" && pwd)"

say() { printf '\n========== %s ==========\n' "$1"; }

say "健康检查"
curl -fsS "$BASE/health"; echo

say "场景 1：满位对调（两节点容量均为 1，同批先卸后挂，一批完成）"
curl -fsS -X POST "$BASE/plan" -H 'Content-Type: application/json' \
  -d @"$HERE/demo_full_swap.json"; echo

say "场景 2：就绪数不足（db-a 唯一副本不允许停，报卡住的工作负载）"
curl -fsS -X POST "$BASE/plan" -H 'Content-Type: application/json' \
  -d @"$HERE/demo_ready_shortfall.json"; echo

say "场景 3：节点满位卡死（其他卷占满目标节点且无卷可卸）"
curl -fsS -X POST "$BASE/plan" -H 'Content-Type: application/json' \
  -d @"$HERE/demo_node_blocked.json"; echo

say "场景 4：多工作负载多批次（就绪下限迫使拆批）"
curl -fsS -X POST "$BASE/plan" -H 'Content-Type: application/json' \
  -d @"$HERE/demo_multi_batch.json"; echo
