# Stateful Pod 卷换挂批次规划器 + 卸卷演练 API

平台工程师工具：给定最多 **12 个待迁移的就绪有状态 Pod**（每个带一块独占卷）、
各节点的挂载上限与其他卷占用、各工作负载的现有/最低就绪数，输出满足约束的
完整迁移批次；排不出完整方案时，报出卡住的节点或工作负载。

在此基础上新增**本地卸卷演练**：提交与 `/plan` 完全相同的请求开启演练，
服务端在容器内用目录模拟卷，可拉起“工作目录留在卷内”或“打开卷内文件后
删除”的演练进程，按批号读取 Linux `/proc` 取证，确认整批可卸后原子关闭该批
卷的新占用入口——用于值班员在真正卸卷换挂前，先在本地把“卸卷受阻 / 并发放行”
的流程跑通并留证。

## 批次语义（规划硬约束）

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
# 打开交互文档并直接试跑（/docs 里有 planner 与 volume-drill 两组接口）
open http://localhost:8000/docs     # Linux 用 xdg-open
# 健康检查
curl http://localhost:8000/health
# 卸卷演练端到端实测（受阻取证 -> 释放 -> 放行关闸 -> 批外卷隔离 -> 并发竞态）
BASE=http://127.0.0.1:8000 ./scripts/demo_drill.sh
# 原有四个规划场景
BASE=http://127.0.0.1:8000 ./scripts/demo.sh
```

`docker-compose.yml` 会把演练根目录 `/var/lib/volume-drill` 挂到命名卷
`drill-data`；演练创建的卷目录在容器内可见，也可以
`docker compose exec migration-planner find /var/lib/volume-drill -maxdepth 3`
查看。演练进程与服务同处一个容器的 PID 命名空间，API 扫描的 `/proc`
正是这些进程的真实证据。

`/docs`（Swagger UI）中：

- `POST /plan` 自带“满位对调示例”；
- `POST /drills` 的请求体与 `/plan` 完全相同，自带演练示例；
- 按“开启演练 → 启动占用进程 → 按批号查占用 → 确认放行 → 结束进程 → 再确认”
  的顺序 Try it out 即可完成一次完整演练。

### 不用 Docker 的本地运行方式

```bash
python3 -m venv .venv --without-pip      # 若系统 Python 无 ensurepip
.venv/bin/python /path/to/get-pip.py     # 引导 pip（见“余项”）
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
# 演练根目录默认 /tmp/volume-drill，可用环境变量 VOLUME_DRILL_ROOT 覆盖
```

`scripts/demo_drill.sh` 会自动选用 `.venv/bin/python`；驱动 `scripts/drill_demo.py`
只用 Python 标准库，也可以直接 `python3 scripts/drill_demo.py --base http://127.0.0.1:8000`。

## 规划 API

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

## 卸卷演练 API（`/drills`）

值班流程是“确认**本批**卷可以卸下 → 再换挂目标节点”。演练把一次 `/plan`
请求的规划结果变成可操作的本地沙盘：规划出的每个批次对应一组卷，每块卷在
容器内有一个同名目录；占用判定完全基于真实 Linux `/proc`。

### 状态与闸门语义

- 每次 `POST /drills` 生成一个**演练批号** `drill_id`（形如 `DRILL-68250268BA44`），
  并按规划批次建立 `batch_no → volume_ids` 映射；每个批次有独立闸门：
  - `open`（初始 / 确认受阻后）：该批卷**仍可接受**新的占用请求；
  - `closed`（整批确认可卸的同时置位）：该批卷的新占用入口关闭，
    再向这些卷发起 `POST /drills/{id}/processes` 返回 **409**。
- 批次之间互不影响：关掉批次 1 的闸门，批次 2（“批外卷”）照常使用。
- 确认时只要存在占用，或 `/proc` 证据不完整/不可得，整批 `released=false`、
  闸门保持 `open`，并回传全部证据。

### 端点一览

| 方法与路径 | 作用 |
| --- | --- |
| `POST /drills` | **提交与 `/plan` 完全相同的请求体开启演练**；返回 `drill_id`、卷→目录/批次映射、批次清单与完整 `plan` |
| `GET /drills` | 列出全部演练批号与闸门/进程摘要 |
| `GET /drills/{drill_id}` | 演练全貌：卷目录、各批闸门与状态、进程列表、历次确认结论 |
| `DELETE /drills/{drill_id}` | 结束演练：停止全部演练进程并删除模拟卷根目录 |
| `POST /drills/{drill_id}/processes` | 启动演练占用进程（见下），201 返回真实 `pid` |
| `GET /drills/{drill_id}/processes` | 列出本演练拉起的进程及存活状态 |
| `POST /drills/{drill_id}/processes/{pid}/stop` | 结束进程（SIGTERM，5s 不退则 SIGKILL）；`DELETE` 同路径等价 |
| `GET /drills/{drill_id}/occupancy?batch_no=N` | 按批号检查 `/proc` 占用；省略 `batch_no` 检查整次演练全部卷 |
| `GET /drills/{drill_id}/batches/{N}/occupancy` | 同上，路径里直接带批次号 |
| `POST /drills/{drill_id}/batches/{N}/confirm-release` | 复扫取证并整批确认：干净则 `released=true` 且闸门 `closed`；否则 `released=false` 且闸门保持 `open` |

### 占用进程的两种模式（`POST .../processes` 请求体）

```json
{ "volume_id": "vol-data-x", "mode": "cwd", "label": "cwd-holder" }
```

- `mode="cwd"`：子进程以卷目录为工作目录启动（worker 内再 `chdir` 兜底）并长期
  存活，`/proc/<pid>/cwd` 指向卷内目录 → 原因 `cwd-in-volume`。

```json
{ "volume_id": "vol-data", "mode": "open-delete", "file_name": "ledger.dat" }
```

- `mode="open-delete"`：在卷目录内创建 `ledger.dat`、打开并写入，随后
  `unlink` 文件名但**持有 fd 不关闭**；`/proc/<pid>/fd/<n>` 的 readlink 为
  `.../vol-data/ledger.dat (deleted)` → 原因 `open-deleted-file`，**文件删了
  仍算占用**。`file_name` 只允许单个路径分量（含 `../` 或分隔符返回 422）。

进程启动接口会轮询 `/proc` 直到确认该 PID 已形成对应占用证据才返回 201
（握手超时会杀掉子进程并返回 500 与日志末尾），因此调用方拿到 PID 时证据已在。

### `/proc` 取证与“前缀相同分别计算”

扫描器遍历 `/proc` 下全部数字 PID 的 `cwd` 与 `fd/*` 符号链接：

- 路径匹配按**路径分量前缀**而非字符串前缀：卷根 `…/DRILL-x/vol-data`
  不会匹配 `…/DRILL-x/vol-data-x`；反之 `vol-data-x` 子目录里的进程只记到
  `vol-data-x`。因此 `vol-data` 与 `vol-data-x` 这类目录名前缀相同的卷
  各自独立统计占用卷、PID 与原因。
- 对 readlink 目标同时尝试原样、`normpath`、`realpath` 多种规范化形式，
  兼容 `/tmp` 等路径符号链接差异；` (deleted)` 后缀单独识别。
- 证据状态：`ok`（扫描成功且链接可读）、`partial`（个别进程的 cwd/fd
  读不到，存在盲区）、`unavailable`（`/proc` 本身无法列出）。
  后两者与“有占用”一样会使 `confirm-release` 不放行。

典型占用响应（节选，实测真实输出）：

```json
{
  "drill_id": "DRILL-E446DFBA9EAC", "batch_no": 1,
  "evidence_status": "ok", "release_allowed": false,
  "occupied_volume_count": 2, "occupation_count": 2,
  "occupations": [
    {"pid": 1322, "volume_id": "vol-data-x", "reason": "cwd-in-volume",
     "path": "/tmp/volume-drill/DRILL-E446DFBA9EAC/vol-data-x",
     "detail": "进程 1322（python）的工作目录为 …/vol-data-x，位于卷目录 …/vol-data-x 内"},
    {"pid": 1326, "volume_id": "vol-data", "reason": "open-deleted-file",
     "path": "/tmp/volume-drill/DRILL-E446DFBA9EAC/vol-data/ledger.dat (deleted)",
     "detail": "…该文件已被删除：…/ledger.dat (deleted)；文件名已移除而 fd 未关闭，仍算占用"}
  ]
}
```

### 并发与竞态保证

服务端用一把进程内可重入锁把两条关键临界区串行化：

- **占用请求**：查闸门 → 拉起进程 → 等待 `/proc` 证据 → 登记，全程持锁；
- **整批确认**：扫描 `/proc` → 判定 → 切换闸门，全程持锁。

因此“确认期间经本 API 新加入且未释放的占用”一定会被同一次扫描看到
（结论 `released=false`）；而确认一旦判定干净，关闸与判定在同一临界区完成，
之后的新占用请求必然收到 409。其他批次的锁/闸门互不影响。对 API 之外
直接在容器里手工起的进程，扫描同样按路径取证——只要它在同一 PID 命名空间
且引用了批内卷目录，就会挡住放行。

### 推荐演练脚本（对应值班动作）

```bash
BASE=http://localhost:8000
# 1) 用满位对调请求开启演练（与 POST /plan 同一请求体）
DID=$(curl -fsS -X POST "$BASE/drills" -H 'Content-Type: application/json' \
        -d @scripts/demo_drill.json | jq -r .drill_id)
# 2) 制造两类占用
P1=$(curl -fsS -X POST "$BASE/drills/$DID/processes" -H 'Content-Type: application/json' \
        -d '{"volume_id":"vol-data-x","mode":"cwd"}' | jq -r .pid)
P2=$(curl -fsS -X POST "$BASE/drills/$DID/processes" -H 'Content-Type: application/json' \
        -d '{"volume_id":"vol-data","mode":"open-delete","file_name":"ledger.dat"}' | jq -r .pid)
# 3) 按批号取证（或直接看 /docs 的 GET .../batches/1/occupancy）
curl -fsS "$BASE/drills/$DID/batches/1/occupancy" | jq .
# 4) 确认 -> 受阻，整批不放行
curl -fsS -X POST "$BASE/drills/$DID/batches/1/confirm-release" | jq '{released,gate_after,occupations}'
# 5) 结束占用进程
curl -fsS -X POST "$BASE/drills/$DID/processes/$P1/stop"; curl -fsS -X POST "$BASE/drills/$DID/processes/$P2/stop"
# 6) 再确认 -> 可卸且闸门关闭；此后该批新占用 409，批外卷不受影响
curl -fsS -X POST "$BASE/drills/$DID/batches/1/confirm-release" | jq '{released,gate_after}'
```

一键版：`BASE=http://127.0.0.1:8000 ./scripts/demo_drill.sh`
（含断言与并发竞态轮次，退出码非 0 即失败；`--keep` 保留演练目录供检查）。

## 实现说明

代码分四层，全部在 `app/` 下：

- `models.py`：Pydantic v2 请求/响应模型与字段约束（规划器）；
- `scheduler.py`：纯函数规划引擎，不依赖 Web 框架，可独立单测；
- `drill.py`：演练核心——卷目录建模、`/proc` 取证扫描器（`proc_root` 可注入）、
  演练进程注册表、线程安全的批次闸门与确认状态机；
- `drill_worker.py`：演练子进程入口（`cwd` / `open-delete` 两种占用模式）；
- `drill_api.py`：`/drills` 路由与请求/响应模型；
- `main.py`：FastAPI 入口、路由装配、OpenAPI 标签/示例与应用退出时回收演练进程。

### 求解算法（规划器，未改动）

状态是“已迁移 Pod 集合”的位掩码（12 个 Pod 最多 4096 个状态），对其做
**广度优先搜索**：

- 每个状态枚举剩余 Pod 的全部非空子集作为候选批次，大批次优先；
- 候选批次通过两个增量判定：工作负载位掩码位计数核对就绪下限、
  只对本批涉及的节点做挂载量 `+1/-1` 增量核对容量；
- BFS 保证**首次到达全量迁移状态的路径批次最少**；
- 全量状态不可达时，取可达状态中迁移进度最远的一个作为卡点现场，
  对剩余 Pod 逐条给出就绪/容量阻塞原因。

热路径上的节点挂载量基线随 BFS 入队增量维护，子掩码枚举零排序。

### 演练取证实现要点

- 扫描器只读 `/proc`，匹配逻辑与门店状态解耦，伪造 `/proc` 树即可确定性单测
  （含权限不可读的 `partial` 分支）；
- 占用进程用 `sys.executable -m app.drill_worker` 拉起，独立会话
  （`start_new_session`），stdout/stderr 落 `drill_root/logs/<worker>.log`，
  不占用卷目录、不产生管道阻塞；
- 演练状态为单进程内存态，锁为 `threading.RLock`（同步路由跑在 uvicorn
  线程池，多线程请求同样串行化临界区）；应用 shutdown 时统一回收子进程。

## 实测结果

实测环境：本交付沙箱为 Linux 容器（Python 3.11.2，私有 PID 命名空间，
`/proc` 仅见本容器进程），venv 内 FastAPI 0.115.6 / Pydantic 2.10.4 /
uvicorn 0.34.0 / pytest 8.3.4；演练请求全部真实打到运行中的 uvicorn
（即 Dockerfile 的 CMD 等价命令），占用进程为真实子进程，证据来自真实 `/proc`。

### 自动化测试（32 项全过）

```text
$ .venv/bin/python -m pytest tests/
32 passed, 1 warning in 2.95s
```

- 原有 `tests/test_scheduler.py` + `tests/test_api.py` 共 **19 项**全部保持通过
  （规划算法、独立不变量模拟器、HTTP 状态码/文档）；
- 新增 `tests/test_drill.py` **13 项**，覆盖：
  - 原 `/plan` 请求开启演练、卷目录按 `volume_id` 落盘、422 与 404；
  - 真实 cwd 占用 → 按批号证据（PID/原因/路径）→ 确认受阻且闸门仍开放
    → 可继续接受占用 → 结束进程 → 复扫干净 → 放行关闸 → 再占用 409；
  - 真实 `open-delete` 进程的 `open-deleted-file` 证据与 `(deleted)` 路径，
    且磁盘文件名确实已消失；
  - `vol-prefix` 与 `vol-prefix-extra` 前缀同名卷分别归因、PID 不串；
  - 两批次隔离：关批次 1 不影响批次 2，批外卷可占用、可独立受阻/放行；
  - 注入不存在的 `/proc` → `unavailable` 整批不放行；伪造 `/proc` 树验证
    分量前缀匹配、`(deleted)` 识别与 fd 目录不可读的 `partial`；
  - 9 线程 barrier 并发 `confirm`×3 + `start`×6 的线性化不变量；
  - 非法 `file_name` 422、未知卷 404、进程列表与 DELETE 别名、演练删除清理。

### 端到端演练驱动（真实 HTTP + 真实 /proc，42 项断言全过）

```text
$ .venv/bin/python scripts/drill_demo.py --base http://127.0.0.1:8000
实测结果：42 项通过，0 项失败   （退出码 0）
```

三个场景：

1. **卸卷受阻**：同一批的 `vol-data-x` 上起 cwd 进程（PID 842，
   `cwd=…/vol-data-x`）、`vol-data` 上起 open-delete 进程（PID 843，
   fd 指向 `…/vol-data/ledger.dat (deleted)`）；按批号检查得到 2 条证据，
   `confirm-release` 返回 `released=false / gate_after=open`；结束两进程后
   复扫零占用，再确认 `released=true / gate_after=closed`；随后新占用 409。
2. **批外卷隔离**：就绪下限迫使 2 批的载荷中，批次 1 干净放行关闸，
   其卷占用请求 409；批次 2 的卷仍 201 接受 cwd 占用，批次 2 确认被该 PID
   挡住；释放后批次 2 放行；`GET /drills/{id}` 显示两闸门互不影响。
3. **并发放行**：barrier 同时发起 3 次 confirm 与 6 次 start，逐条校验
   “放行必无占用且关闸 / 受阻必有证据且闸门开放 / start 仅 201 或 409”。

### 并发竞态加压（12 轮，零不变量违反）

对运行中的服务连续 12 轮、每轮全新演练，每轮 5 confirm + 5 start 同时放行：

| 轮次分布 | 结果 |
| --- | --- |
| start 先拿锁（如第 0/3/4/5/9 轮） | 5 个 start 全 201，5 个 confirm 全 `released=false`，受阻证据 PID 全部属于本轮成功拉起的进程 |
| confirm 先拿锁（如第 1/2/6/7/8/10/11 轮） | 首个 confirm 干净放行并关闸，5 个 confirm 均 `released=true`，5 个 start 全 409 |

合计 35 次放行结论、25 次受阻结论、25 个成功占用、35 次关闸拒绝，
**0 次不变量违反**；每轮收尾停止进程后最终确认均收敛到 `released=true`。

### 手工 `/proc` 核对（与 API 同源）

演练存活时在容器/宿主同 PID 命名空间直接核对：

```text
[1322] cwd -> /tmp/volume-drill/DRILL-E446DFBA9EAC/vol-data-x
[1326] cwd -> /workspace                                  # cwd 不在卷内，不计 cwd 占用
[1326] fd 3 -> /tmp/volume-drill/DRILL-E446DFBA9EAC/vol-data/ledger.dat (deleted)
```

与 API 返回的两条证据完全一致；演练目录树中两块前缀相同的卷目录各自独立。

### 规划器回归

最终代码上重跑 `scripts/demo.sh` 四个原始场景，输出与基线一致
（满位对调 1 批、就绪不足无解、节点满位卡死 1/2 进度、多工作负载 2 批）；
原有 19 项测试全部通过。

## 目录结构

```text
app/
  models.py         # Pydantic 模型（规划请求/响应）
  scheduler.py      # 位掩码 BFS 规划引擎 + 无解诊断（未改动）
  drill.py          # 演练核心：卷目录、/proc 扫描、进程注册表、批次闸门
  drill_worker.py   # 演练子进程：cwd 留卷 / 打开后删除文件并持有 fd
  drill_api.py      # /drills 路由与 OpenAPI 模型
  main.py           # FastAPI 入口、路由装配、标签示例、退出回收
tests/
  test_scheduler.py  # 引擎场景测试 + 独立不变量模拟器（基线）
  test_api.py       # /health、/docs、/plan HTTP 测试（基线）
  test_drill.py      # 演练 API + 真实 /proc + 并发线性化测试（新增 13 项）
scripts/
  demo.sh               # 规划器四场景端到端演示（基线）
  demo_*.json           # 规划器演示请求体（基线）
  demo_drill.sh         # 卸卷演练一键实测入口（新增）
  drill_demo.py         # 演练端到端 + 并发断言驱动，仅标准库（新增）
  demo_drill.json       # 演练主示例：前缀同名卷的满位对调 1 批（新增）
Dockerfile
docker-compose.yml   # 增加 VOLUME_DRILL_ROOT 与 drill-data 命名卷
requirements.txt
pytest.ini
```

## 余项 / 已知边界

- **Docker 守护进程在本交付沙箱不可用**（无 `docker`/`podman`/`/var/run/docker.sock`，
  且当前用户无 root），因此本次未在本机实际 `docker compose build/up`；
  `docker-compose.yml` 已通过 YAML 解析校验，镜像只 `COPY app ./app`
  （新增三个模块自动入镜），并已用 Dockerfile 中完全相同的
  `python -m uvicorn app.main:app --host 0.0.0.0 --port 8000` 命令在 venv 下
  完成全部等价实测（真实子进程 + 真实 `/proc` + 真实 HTTP）。在有 Docker 的
  环境执行 `docker compose up --build` 即可按本文档从 `/docs` 演示；
  如构建有问题，优先核对 `requirements.txt` 版本与基础镜像网络。
- 系统 Python 不带 pip/ensurepip，本地通过 `get-pip.py` 引导出
  `.venv`（已在 `.gitignore`）；容器内走 `python:3.11-slim` 官方镜像不受影响。
- 演练状态（批号、进程注册表、闸门、确认历史）是**单进程内存态**；
  多 worker / 多副本部署需要把门店换成共享存储并把进程管理下沉到节点执行器。
  Compose 默认单 uvicorn 进程，符合当前设计；命名卷只持久化模拟卷目录，
  重启服务后旧批号在 API 中不存在（目录可手动清理或 `docker compose down -v`）。
- 占用取证覆盖同一 PID 命名空间内对卷目录的 **cwd 与打开 fd** 两类引用
  （工单要求的两种演练方式）；未建模挂载点本身、`inotify` 监听、内存映射
  （`/proc/pid/maps` 中的文件映射）等其他持有形式；真实卸卷前仍应以
  实际 `lsof`/`fuser`/编排系统的卷引用检查为准。
- 并发保证覆盖经本 API 发起的占用与确认；对“扫描完成之后、关闸之前”
  由 API 之外的极端外部进程在同一瞬间新引入的引用，靠锁无法完全消除
  （需要内核级 freeze/挂载点冻结）；当前实现把扫描与关闸放在同一临界区，
  且任何在锁内拉起的 API 进程都会被扫描到，实测 12 轮竞态零违反。
- 演练 API 与原 `/plan` 一样**无鉴权**且可在容器内拉起进程，定位为
  本地/隔离网络的值班演练工具；不要直接暴露到公网。
- 规划器建模的是“停 Pod → 卸卷 → 挂卷 → 恢复”的批次顺序，不含真实
  Kubernetes API 调用、PV/PVC 绑定细节与故障回滚编排；演练沙盘验证的是
  “卸卷前占用确认与放行闸门”这一环节，落地执行器需另行实现。
