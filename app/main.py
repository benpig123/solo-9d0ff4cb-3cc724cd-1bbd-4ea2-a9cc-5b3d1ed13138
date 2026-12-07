"""FastAPI entrypoint: stateful-pod volume migration batch planner + local drill."""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse

from . import drill
from .drill_api import router as drill_router
from .models import HealthResponse, PlanRequest
from .scheduler import PlanValidationError, solve


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # 应用退出时回收演练拉起的全部子进程，避免孤儿占用进程。
    try:
        yield
    finally:
        drill.store.shutdown_all()


app = FastAPI(
    title="Stateful Pod 卷换挂批次规划器 + 卸卷演练 API",
    version="1.1.0",
    openapi_tags=[
        {
            "name": "planner",
            "description": "原有的 `/plan` 批次规划引擎：位掩码 BFS + 就绪/容量约束诊断。",
        },
        {
            "name": "volume-drill",
            "description": (
                "本地卸卷演练：`POST /drills` 用与 `/plan` 相同的请求体开启演练，"
                "容器内目录模拟卷；拉起 cwd/删除打开文件两类占用进程；按批号读 "
                "Linux `/proc` 取证；`confirm-release` 整批确认可卸并关闭该批新占用入口。"
            ),
        },
        {"name": "ops", "description": "运维与健康检查。"},
    ],
    description=(
        "输入最多 12 个待迁移的就绪有状态 Pod（各带一块独占卷）、节点挂载上限与"
        "其他卷占用、工作负载现有/最低就绪数，输出满足约束的完整迁移批次。"
        "每批先停旧 Pod 并卸卷，再挂到目标节点，整批恢复就绪后才进入下一批。\n\n"
        "**卸卷演练（`/drills`）**：用与 `/plan` 相同的请求体 `POST /drills` 开启演练，"
        "服务端在容器内为每块卷建目录模拟卷；可拉起“工作目录留在卷内”或"
        "“打开卷内文件后删除”的演练进程，并按批号读取 Linux `/proc` 取证"
        "（删除但仍打开的文件、前缀同名卷均正确区分）；"
        "`confirm-release` 整批确认可卸后会关闭该批卷的新占用入口，"
        "有占用或证据不足时整批不放行，批外卷照常使用。"
    ),
    lifespan=lifespan,
)

app.include_router(drill_router)

SWAP_EXAMPLE = {
    "pods": [
        {
            "name": "db-a-0",
            "workload": "db-a",
            "volume_id": "vol-a0",
            "source_node": "node-1",
            "target_node": "node-2",
        },
        {
            "name": "db-b-0",
            "workload": "db-b",
            "volume_id": "vol-b0",
            "source_node": "node-2",
            "target_node": "node-1",
        },
    ],
    "nodes": [
        {"name": "node-1", "mount_capacity": 1, "other_volume_count": 0},
        {"name": "node-2", "mount_capacity": 1, "other_volume_count": 0},
    ],
    "workloads": [
        {"name": "db-a", "current_ready": 1, "min_ready": 0},
        {"name": "db-b", "current_ready": 1, "min_ready": 0},
    ],
}


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/health", response_model=HealthResponse, tags=["ops"])
def health() -> HealthResponse:
    return HealthResponse(status="ok", service="volume-migration-planner")


@app.post(
    "/plan",
    tags=["planner"],
    summary="生成卷换挂迁移批次",
    openapi_extra={"examples": {"满位对调示例": SWAP_EXAMPLE}},
)
def create_plan(req: PlanRequest) -> dict:
    """生成完整迁移批次；排不出时返回 solvable=false 与卡住的节点/工作负载诊断。"""

    try:
        return solve(req)
    except PlanValidationError as exc:
        # 输入级错误统一 422，与 pydantic 的字段校验风格保持一致。
        raise HTTPException(status_code=422, detail=str(exc)) from exc
