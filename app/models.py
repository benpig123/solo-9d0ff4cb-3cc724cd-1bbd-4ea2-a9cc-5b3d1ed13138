"""Request / response models for the migration batch planner."""

from __future__ import annotations

from pydantic import BaseModel, Field


class PodSpec(BaseModel):
    """A ready stateful pod waiting to be migrated, with one exclusive volume."""

    name: str = Field(..., min_length=1, description="Pod 名称，需唯一")
    workload: str = Field(..., min_length=1, description="所属工作负载名称")
    volume_id: str = Field(..., min_length=1, description="独占卷 ID，需唯一")
    source_node: str = Field(..., min_length=1, description="当前所在节点")
    target_node: str = Field(..., min_length=1, description="计划迁入节点")


class NodeSpec(BaseModel):
    """A node and its volume mount budget."""

    name: str = Field(..., min_length=1, description="节点名称，需唯一")
    mount_capacity: int = Field(..., ge=0, description="该节点可挂载卷的上限")
    other_volume_count: int = Field(
        default=0, ge=0, description="不参与本次迁移、已占用挂载位的其他卷数量"
    )


class WorkloadSpec(BaseModel):
    """A workload and its readiness floor."""

    name: str = Field(..., min_length=1, description="工作负载名称，需唯一")
    current_ready: int = Field(..., ge=0, description="当前就绪副本数（含不迁移的副本）")
    min_ready: int = Field(..., ge=0, description="迁移期间允许的最低就绪副本数")


class PlanRequest(BaseModel):
    pods: list[PodSpec] = Field(..., description="待迁移就绪 Pod，1 到 12 个，每个带一块独占卷")
    nodes: list[NodeSpec] = Field(..., min_length=1, description="涉及的全部节点")
    workloads: list[WorkloadSpec] = Field(..., min_length=1, description="涉及的全部工作负载")


class HealthResponse(BaseModel):
    status: str
    service: str
