"""本地卷卸下演练 API（``/drills``）。

流程：

1. ``POST /drills`` 提交与 ``/plan`` 相同的请求体，开启一个演练批号；
   服务端在容器内为每块卷建目录，并按规划批次组织。
2. ``POST /drills/{id}/processes`` 拉起演练进程：工作目录留在卷内（cwd），
   或打开卷内文件后删除文件（open-delete）。
3. ``GET /drills/{id}/occupancy?batch_no=N``（或
   ``/batches/N/occupancy``）按批号读 Linux /proc，列出占用卷、PID 与原因；
   删了仍打开的文件也算占用，前缀相同的卷按路径分量分别计算。
4. ``POST /drills/{id}/batches/N/confirm-release`` 整批确认：有占用或证据
   取不到 -> ``released=false`` 且卷仍可接受占用；干净 -> ``released=true``
   并原子关闭该批卷的新占用入口（之后占用请求 409），其他批次卷不受影响。
5. ``POST /drills/{id}/processes/{pid}/stop`` 结束演练进程，随后可重新确认。
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from . import drill
from .models import PlanRequest
from .scheduler import PlanValidationError, solve

router = APIRouter(prefix="/drills", tags=["volume-drill"])


# --------------------------------------------------------------------------- #
# 请求 / 响应模型（仅用于 OpenAPI 文档与校验；核心数据结构在 app.drill）
# --------------------------------------------------------------------------- #
class ProcessStartRequest(BaseModel):
    volume_id: str = Field(..., min_length=1, description="要占用的模拟卷 ID（POST /drills 返回的 volumes[].volume_id）")
    mode: Literal["cwd", "open-delete"] = Field(
        ...,
        description="cwd=进程工作目录留在卷内；open-delete=打开卷内文件后删除文件名但继续持有 fd",
    )
    label: str | None = Field(default=None, description="可选的人工标签，便于在进程列表中辨认")
    file_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="open-delete 模式的卷内文件名；缺省自动生成 occ-<随机>.dat",
    )

    @field_validator("file_name")
    @classmethod
    def _safe_file_name(cls, value: str | None) -> str | None:
        # 文件名只允许是卷目录内的单个路径分量，防止借助 ../ 逃出模拟卷目录。
        if value is not None and (
            value in (".", "..") or "/" in value or "\\" in value or "\x00" in value
        ):
            raise ValueError("file_name 必须是卷目录内的单个文件名，不能包含路径分隔符或 ..")
        return value


class ProcessStopResponse(BaseModel):
    pid: int
    volume_id: str
    mode: str
    status: str
    ended_at: str | None = None
    stop_detail: str | None = None


class DrillCreatedResponse(BaseModel):
    drill_id: str = Field(..., description="演练批号，后续接口都用它定位")
    created_at: str
    root_dir: str = Field(..., description="容器内模拟卷根目录")
    plan_solvable: bool
    total_batches: int
    volumes: list[dict[str, Any]]
    batches: list[dict[str, Any]]
    gates: dict[str, str]
    plan: dict[str, Any] = Field(..., description="与 POST /plan 完全相同的规划结果")


class ConfirmReleaseResponse(BaseModel):
    batch_no: int
    checked_at: str
    released: bool = Field(..., description="true=整批可卸且已关闭该批卷新占用入口；false=有占用或证据不足，整批不放行")
    gate_before: str
    gate_after: str
    evidence_status: str
    scanned_pids: int
    occupied_volume_count: int
    occupation_count: int
    occupations: list[dict[str, Any]]
    evidence_errors: list[str]
    volumes: list[dict[str, Any]]


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #
def _get_drill_or_404(drill_id: str) -> drill.Drill:
    d = drill.store.get(drill_id)
    if d is None:
        raise HTTPException(status_code=404, detail=f"演练批号 {drill_id} 不存在，请先 POST /drills 开启演练")
    return d


# --------------------------------------------------------------------------- #
# 演练生命周期
# --------------------------------------------------------------------------- #
@router.post(
    "",
    response_model=DrillCreatedResponse,
    status_code=201,
    summary="开启卷卸下演练（请求体与 POST /plan 完全相同）",
    openapi_extra={
        "examples": {
            "满位对调（1 批 2 卷）": {
                "summary": "用 scripts/demo_full_swap.json 的请求开启演练",
                "value": {
                    "pods": [
                        {"name": "db-a-0", "workload": "db-a", "volume_id": "vol-a0",
                         "source_node": "node-1", "target_node": "node-2"},
                        {"name": "db-b-0", "workload": "db-b", "volume_id": "vol-b0",
                         "source_node": "node-2", "target_node": "node-1"},
                    ],
                    "nodes": [
                        {"name": "node-1", "mount_capacity": 1, "other_volume_count": 0},
                        {"name": "node-2", "mount_capacity": 1, "other_volume_count": 0},
                    ],
                    "workloads": [
                        {"name": "db-a", "current_ready": 1, "min_ready": 0},
                        {"name": "db-b", "current_ready": 1, "min_ready": 0},
                    ],
                },
            }
        }
    },
)
def create_drill(req: PlanRequest) -> dict[str, Any]:
    """提交原 /plan 请求开启演练：跑规划、建模拟卷目录、初始化各批放行闸门。"""

    try:
        plan = solve(req)
    except PlanValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    d = drill.store.create_drill(req, plan)
    return {
        "drill_id": d.drill_id,
        "created_at": d.created_at,
        "root_dir": str(d.root),
        "plan_solvable": bool(plan.get("solvable")),
        "total_batches": len(d.batch_volumes),
        "volumes": [
            {
                "volume_id": v.volume_id,
                "pod": v.pod_name,
                "batch_no": v.batch_no,
                "dir_name": v.dir_name,
                "path": str(v.path),
            }
            for v in d.volumes.values()
        ],
        "batches": [
            {"batch_no": no, "volume_ids": d.batch_volumes[no]}
            for no in sorted(d.batch_volumes)
        ],
        "gates": {str(no): gate for no, gate in d.gates.items()},
        "plan": plan,
    }


@router.get("", summary="列出全部演练批号")
def list_drills() -> dict[str, Any]:
    return {"drills": drill.store.list_summaries()}


@router.get("/{drill_id}", summary="查看演练状态（卷目录、批次闸门、进程、确认历史）")
def get_drill(drill_id: str) -> dict[str, Any]:
    return drill.store.describe(_get_drill_or_404(drill_id))


@router.delete("/{drill_id}", summary="结束演练：停止全部演练进程并删除模拟卷目录")
def delete_drill(drill_id: str) -> dict[str, Any]:
    try:
        return drill.store.delete_drill(drill_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"演练批号 {drill_id} 不存在") from exc


# --------------------------------------------------------------------------- #
# 演练占用进程
# --------------------------------------------------------------------------- #
@router.post(
    "/{drill_id}/processes",
    status_code=201,
    summary="启动演练占用进程（cwd 留卷内 / 打开卷内文件后删除）",
)
def start_process(drill_id: str, body: ProcessStartRequest) -> dict[str, Any]:
    d = _get_drill_or_404(drill_id)
    try:
        record = drill.store.start_process(
            d,
            volume_id=body.volume_id,
            mode=body.mode,
            label=body.label,
            file_name=body.file_name,
        )
    except drill.GateClosedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc).strip("'")) from exc
    except drill.ProcessStartError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return record.to_dict()


@router.get("/{drill_id}/processes", summary="列出演练拉起的全部进程及其存活状态")
def list_processes(drill_id: str) -> dict[str, Any]:
    d = _get_drill_or_404(drill_id)
    return {"drill_id": drill_id, "processes": drill.store.process_list(d)}


@router.post(
    "/{drill_id}/processes/{pid}/stop",
    response_model=ProcessStopResponse,
    summary="结束指定演练进程（SIGTERM，超时 SIGKILL）",
)
def stop_process(drill_id: str, pid: int) -> ProcessStopResponse:
    d = _get_drill_or_404(drill_id)
    try:
        record = drill.store.stop_process(d, pid)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"演练 {drill_id} 中没有 PID {pid} 的演练进程") from exc
    return ProcessStopResponse(**record.to_dict())


@router.delete(
    "/{drill_id}/processes/{pid}",
    response_model=ProcessStopResponse,
    summary="结束指定演练进程（DELETE 别名，等价于 stop）",
)
def delete_process(drill_id: str, pid: int) -> ProcessStopResponse:
    return stop_process(drill_id, pid)


# --------------------------------------------------------------------------- #
# /proc 占用检查（按批号）
# --------------------------------------------------------------------------- #
def _occupancy_response(d: drill.Drill, batch_no: int | None) -> dict[str, Any]:
    try:
        result = drill.store.occupancy(d, batch_no)
    except KeyError as exc:
        raise HTTPException(
            status_code=404,
            detail=f"演练 {d.drill_id} 不存在批次 {batch_no}；可用批次：{sorted(d.batch_volumes)}",
        ) from exc
    payload = result.to_dict()
    payload["drill_id"] = d.drill_id
    payload["batch_no"] = batch_no
    payload["checked_at"] = drill.now_iso()
    payload["gate"] = d.gates.get(batch_no) if batch_no is not None else None
    payload["occupation_count"] = len(result.occupations)
    payload["occupied_volume_count"] = sum(1 for v in result.volumes if v.occupied)
    return payload


@router.get(
    "/{drill_id}/occupancy",
    summary="按批号检查 /proc 占用（?batch_no=N；省略则检查整次演练全部卷）",
)
def get_occupancy(
    drill_id: str,
    batch_no: int | None = Query(default=None, description="规划批次号；省略=检查整次演练全部卷"),
) -> dict[str, Any]:
    d = _get_drill_or_404(drill_id)
    return _occupancy_response(d, batch_no)


@router.get(
    "/{drill_id}/batches/{batch_no}/occupancy",
    summary="按批次号检查该批卷的 Linux /proc 占用（卷、PID、原因）",
)
def get_batch_occupancy(drill_id: str, batch_no: int) -> dict[str, Any]:
    d = _get_drill_or_404(drill_id)
    if batch_no not in d.batch_volumes:
        raise HTTPException(
            status_code=404,
            detail=f"演练 {drill_id} 不存在批次 {batch_no}；可用批次：{sorted(d.batch_volumes)}",
        )
    return _occupancy_response(d, batch_no)


# --------------------------------------------------------------------------- #
# 整批确认可卸（放行闸门）
# --------------------------------------------------------------------------- #
@router.post(
    "/{drill_id}/batches/{batch_no}/confirm-release",
    response_model=ConfirmReleaseResponse,
    summary="整批确认可卸：复扫 /proc，无占用且证据完整才放行并关闭该批新占用入口",
)
def confirm_release(drill_id: str, batch_no: int) -> ConfirmReleaseResponse:
    d = _get_drill_or_404(drill_id)
    if batch_no not in d.batch_volumes:
        raise HTTPException(
            status_code=404,
            detail=f"演练 {drill_id} 不存在批次 {batch_no}；可用批次：{sorted(d.batch_volumes)}",
        )
    verdict = drill.store.confirm_batch(d, batch_no)
    return ConfirmReleaseResponse(**verdict)
