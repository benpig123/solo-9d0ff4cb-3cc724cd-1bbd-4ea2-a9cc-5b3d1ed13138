# Stateful Pod 卷换挂批次规划器

平台工程师工具：给定最多 **12 个待迁移的就绪有状态 Pod**（每个带一块独占卷）、
各节点的挂载上限与其他卷占用、各工作负载的现有/最低就绪数，输出满足约束的
完整迁移批次；排不出完整方案时，报出卡住的节点或工作负载。

## 批次语义（硬约束）

每个批次严格按以下顺序执行，整批恢复就绪后才允许开始下一批：

1. **停旧 Pod 并卸下本批所有卷**；
2. **把本批卷挂到目标节点**，等待本批 Pod 全部恢复就绪。

全程保证：

- 任一工作负载的就绪数不低于其 `min_ready`；
- 任一节点的卷挂载量（其他固定卷 + 当前在该节点的迁移卷）不超过 `mount_capacity`；
- 每块卷独占，只属于一个 Pod，同一时刻只挂在一个节点上。

## 快速开始（Docker Compose）

```bash
docker compose up --build
# 打开交互文档并直接试跑
open http://localhost:8000/docs     # Linux 用 xdg-open
# 健康检查
curl http://localhost:8000/health
```

`/docs`（Swagger UI）里的 `POST /plan` 自带“满位对调示例”，点开即可 Try it out。

### 不用 Docker 的本地运行方式

```bash
python3 -m venv .venv
.venv/bin/python get-pip.py          # 若系统 Python 缺 pip，见“余项”说明
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## API

### `POST /plan`

请求字段：

| 字段 | 说明 |
| --- | --- |
| `pods[].name / workload / volume_id / source_node / target_node` | 1–12 个待迁 Pod，名称与卷 ID 均需唯一，源/目标不能相同 |
| `nodes[].mount_capacity` | 节点挂载上限 |
| `nodes[].other_volume_count` | 不参与迁移、已占用挂载位的其他卷数量 |
| `workloads[].current_ready` | 现有就绪副本数（含不迁移副本） |
| `workloads[].min_ready` | 迁移期间允许的最低就绪数 |

成功响应（`solvable=true`）包含：

- `summary.total_batches`、每个工作负载**整个窗口内出现过的最低就绪数**、
  每个节点的最终挂载量；
- `batches[]`：每批的 Pod 列表、`step_1_stop_and_detach`（停旧 Pod + 卸卷）、
  `step_2_attach_and_recover`（挂目标节点 + 恢复）、批内各工作负载就绪数与
  各节点挂载量。

排不出时 `solvable=false`、`batches=[]`，`blockers` 给出：

- `hint`：卡死时的迁移进度（如 `已完成 8/12 个 Pod 后无任何可执行批次`）；
- `stuck_workloads` / `stuck_nodes`：就绪数贴下限的工作负载、挂载量达上限的节点；
- `pod_blockers[]`：每个剩余 Pod 的具体阻塞原因。

输入级错误（重复卷、未知节点、初始超额、下限高于现有就绪数等）返回 HTTP 422。

### `GET /health`、`GET /docs`、`GET /`（重定向到 `/docs`）

## 实现说明

代码分三层，全部在 `app/` 下：

- `models.py`：Pydantic v2 请求/响应模型与字段约束；
- `scheduler.py`：纯函数规划引擎，不依赖 Web 框架，可独立单测；
- `main.py`：FastAPI 路由、OpenAPI 示例与 422 错误转换。

### 求解算法

状态是“已迁移 Pod 集合”的位掩码（12 个 Pod 最多 4096 个状态），对其做
**广度优先搜索**：

- 每个状态枚举剩余 Pod 的全部非空子集作为候选批次，大批次优先；
- 候选批次通过两个增量判定：工作负载位掩码位计数核对就绪下限、
  只对本批涉及的节点做挂载量 `+1/-1` 增量核对容量；
- BFS 保证**首次到达全量迁移状态的路径批次最少**；
- 全量状态不可达时，取可达状态中迁移进度最远的一个作为卡点现场，
  对剩余 Pod 逐条给出就绪/容量阻塞原因。

热路径上的节点挂载量基线随 BFS 入队增量维护，子掩码枚举零排序。

## 实测结果

实测环境：Python 3.11.2，FastAPI 0.115.6 / Pydantic 2.10.4，uvicorn 单进程，
本机回环；测试与演示请求均真实打到运行中的服务。

### 自动化测试（19 项全过）

```text
$ .venv/bin/python -m pytest tests/ -q
19 passed in 1.15s
```

其中 `tests/test_scheduler.py` 内置一个**独立模拟器**（不复用调度器内部函数），
按“先停后挂、整批恢复”的语义逐批复放，核对：就绪数从不跌破下限、
节点挂载从不超额、每块卷恰好迁移一次且最终位于目标节点。

### 四个手工场景（`scripts/demo.sh`，均通过真实 HTTP 调用）

1. **满位对调**：node-1/node-2 挂载上限均为 1，两块卷互相对调。
   规划为 **1 批**：同批先把两块卷都卸下（两节点归零）再交叉挂入，
   批内挂载峰值 1/1，未超额。
2. **就绪数不足**：db-a 仅 1 个就绪副本且 `min_ready=1`。
   返回 `solvable=false`，`stuck_workloads=db-a（1/1）`，
   原因“再停 db-a-0 会跌破下限”。
3. **节点满位卡死**：目标 node-1 被不迁移的其他卷占满（1/1），
   且本批无卷可从该节点卸走。返回 `stuck_nodes=node-1（1/1）`，
   并指出可先迁走的 db-y-0 已迁、卡在 1/2 进度。
4. **多工作负载多批次**：wa 两副本下限 1，禁止同批，规划为 **2 批**，
   窗口最低就绪数 wa=1（=下限），节点 n3 峰值 2/2 未超额。

### 12 Pod 规模与性能（真实接口计时）

| 场景 | 结果 | 服务端耗时 |
| --- | --- | --- |
| 12 Pod、容量宽松、4 工作负载下限 1 | 2 批完成 | ≈ 310 ms |
| 12 Pod 同工作负载、下限 11（强制每批 1 个） | 12 批完成 | ≈ 650 ms |
| 12 Pod 单向涌入已满节点（满位死锁） | 无解，定位到节点 8/8 | ≈ 4.4 s（最坏情况） |
| 12 Pod 先走 8 个后满位卡死 | 无解，报 8/12 进度与剩余 Pod | ≈ 3.4 s |

无解场景需要探尽可达状态空间，最坏约 4 秒；有解路径通常在 1 秒内返回。
该接口为离线规划用途，此量级可接受。

## 目录结构

```text
app/
  models.py        # Pydantic 模型
  scheduler.py     # 位掩码 BFS 规划引擎 + 无解诊断
  main.py          # FastAPI 入口
tests/
  test_scheduler.py  # 引擎场景测试 + 独立不变量模拟器
  test_api.py        # ASGI 路由/状态码/文档测试
scripts/
  demo.sh             # 四场景端到端演示
  demo_*.json         # 演示请求体
Dockerfile
docker-compose.yml
requirements.txt
```

## 余项 / 已知边界

- 当前交付环境没有 Docker 守护进程，`Dockerfile` 与 `docker-compose.yml`
  已按 `python:3.11-slim` 编写并做了健康检查，但**镜像构建与 compose up
  未在本机实跑**；本地用 venv + uvicorn 完成了等价实测。有 Docker 的环境
  直接 `docker compose up --build` 即可。
- 系统 Python 不带 pip/ensurepip，本地通过 `get-pip.py` 引导 venv；
  容器内走官方镜像不受影响。
- 规划器建模的是“停 Pod → 卸卷 → 挂卷 → 恢复”的批次顺序，不含真实
  Kubernetes API 调用、PV/PVC 绑定细节与故障回滚编排；落地执行器需另行实现。
- 约束按确定性输入建模（容量、就绪数为静态快照），不处理迁移途中节点
  扩容、Pod 漂移等并发变更。
