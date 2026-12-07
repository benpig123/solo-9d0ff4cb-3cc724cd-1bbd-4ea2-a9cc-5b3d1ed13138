"""FastAPI entrypoint: stateful-pod volume migration batch planner."""

from __future__ import annotations

from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse

from .models import HealthResponse, PlanRequest
from .scheduler import PlanValidationError, solve

app = FastAPI(
    title="Stateful Pod 卷换挂批次规划器",
    version="1.0.0",
    description=(
        "输入最多 12 个待迁移的就绪有状态 Pod（各带一块独占卷）、节点挂载上限与"
        "其他卷占用、工作负载现有/最低就绪数，输出满足约束的完整迁移批次。"
        "每批先停旧 Pod 并卸卷，再挂到目标节点，整批恢复就绪后才进入下一批。"
    ),
)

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
