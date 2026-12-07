"""端到端场景测试：用独立模拟器复核规划器输出的每个批次不变量。"""

from __future__ import annotations

import pytest

from app.models import PlanRequest
from app.scheduler import PlanValidationError, solve


# --------------------------------------------------------------------------- #
# 独立模拟器：不调用调度器内部函数，按批次语义重放，逐条核对约束
# --------------------------------------------------------------------------- #
def simulate_and_assert(payload: dict) -> dict:
    req = PlanRequest.model_validate(payload)
    result = solve(req)

    assert result["solvable"] is True
    batches = result["batches"]

    pods = {p.name: p for p in req.pods}
    capacity = {n.name: n.mount_capacity for n in req.nodes}
    other = {n.name: n.other_volume_count for n in req.nodes}
    current_ready = {w.name: w.current_ready for w in req.workloads}
    min_ready = {w.name: w.min_ready for w in req.workloads}

    # 卷当前所在节点。
    volume_node = {p.volume_id: p.source_node for p in req.pods}
    # Pod 就绪状态（输入保证全部就绪）。
    pod_ready = {p.name: True for p in req.pods}
    planned_names: list[str] = []

    for b in batches:
        batch_names = b["pods"]
        assert len(batch_names) == len(set(batch_names)), "批次内 Pod 不得重复"
        planned_names.extend(batch_names)

        # ---- 步骤 1：停旧 Pod、卸下本批所有卷 ----
        for name in batch_names:
            pod = pods[name]
            assert pod_ready[pod.name] is True, f"{name} 必须在就绪状态才能进入批次"
            pod_ready[pod.name] = False
            del volume_node[pod.volume_id]  # 卸卷

        # 停完后的就绪数：不能跌破下限。
        ready_now = dict(current_ready)
        for name, ok in pod_ready.items():
            if not ok:
                ready_now[pods[name].workload] -= 1
        for wl, value in ready_now.items():
            assert value >= min_ready[wl], f"批次 {b['batch_no']} 期间 {wl} 跌破就绪下限"
            report = next(x for x in b["workload_ready"] if x["workload"] == wl)
            assert report["ready_during_batch"] == value
            assert report["satisfies_floor"] is True

        # ---- 步骤 2：往目标节点挂卷、恢复就绪 ----
        for name in batch_names:
            pod = pods[name]
            volume_node[pod.volume_id] = pod.target_node
            pod_ready[pod.name] = True

        # 挂载量复核（独占卷 + 其他固定占用）。
        usage = dict(other)
        for vol, node in volume_node.items():
            usage[node] += 1
        for node, value in usage.items():
            assert value <= capacity[node], f"批次 {b['batch_no']} 节点 {node} 挂载超额"
            report = next(x for x in b["node_mounts"] if x["node"] == node)
            assert report["mounts_after_batch"] == value
            assert value <= report["capacity"]

        # 整批恢复后，每个工作负载回到 current_ready。
        for wl, value in current_ready.items():
            live = sum(
                1 for p in req.pods if p.workload == wl and pod_ready[p.name]
            )
            non_migrating = value - sum(
                1 for p in req.pods if p.workload == wl
            )
            assert live + non_migrating == value

    # 所有 Pod 恰好迁移一次，且卷最终都在目标节点。
    assert sorted(planned_names) == sorted(pods)
    for pod in req.pods:
        assert volume_node[pod.volume_id] == pod.target_node
        assert pod_ready[pod.name] is True

    # summary 里的窗口最低就绪数与逐批重放一致。
    for w in result["summary"]["workload_min_ready_observed"]:
        assert w["minimum_ready_observed"] >= w["min_ready_floor"]
        assert w["floor_never_breached"] is True
    for n in result["summary"]["node_final_mounts"]:
        assert n["within_capacity"] is True
        assert n["final_mounts"] <= n["capacity"]

    return result


def base_swap_payload() -> dict:
    return {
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


# --------------------------------------------------------------------------- #
# 场景 1：满位对调——两节点挂载上限均为 1，必须同批先卸后挂
# --------------------------------------------------------------------------- #
def test_full_capacity_swap_single_batch():
    result = simulate_and_assert(base_swap_payload())
    assert result["summary"]["total_batches"] == 1
    batch = result["batches"][0]
    assert sorted(batch["pods"]) == ["db-a-0", "db-b-0"]
    # 先卸后挂：停旧 Pod 的节点与挂载目标节点分属两步。
    assert {s["node"] for s in batch["step_1_stop_and_detach"]} == {
        "node-1",
        "node-2",
    }
    assert {a["node"] for a in batch["step_2_attach_and_recover"]} == {
        "node-1",
        "node-2",
    }


# --------------------------------------------------------------------------- #
# 场景 2：就绪数不足——工作负载只有 1 个就绪副本却要求 min_ready=1
# --------------------------------------------------------------------------- #
def test_ready_floor_blocks_migration():
    payload = base_swap_payload()
    payload["workloads"][0]["min_ready"] = 1  # db-a 唯一副本不能停
    req = PlanRequest.model_validate(payload)
    result = solve(req)

    assert result["solvable"] is False
    assert result["summary"]["total_batches"] == 0
    blockers = result["blockers"]
    assert blockers is not None
    assert "db-a" in {x["workload"] for x in blockers["stuck_workloads"]}
    stuck = next(x for x in blockers["stuck_workloads"] if x["workload"] == "db-a")
    assert stuck["ready_at_stall"] == 1
    assert stuck["min_ready_floor"] == 1
    pod_blocker = next(x for x in blockers["pod_blockers"] if x["pod"] == "db-a-0")
    assert any("就绪" in r for r in pod_blocker["reasons"])


# --------------------------------------------------------------------------- #
# 场景 3：就绪下限迫使拆分批次——同工作负载 2 副本、下限 1，必须两批
# --------------------------------------------------------------------------- #
def test_ready_floor_forces_two_batches():
    payload = {
        "pods": [
            {
                "name": "w-0",
                "workload": "w",
                "volume_id": "v0",
                "source_node": "n1",
                "target_node": "n2",
            },
            {
                "name": "w-1",
                "workload": "w",
                "volume_id": "v1",
                "source_node": "n1",
                "target_node": "n2",
            },
        ],
        "nodes": [
            {"name": "n1", "mount_capacity": 4, "other_volume_count": 0},
            {"name": "n2", "mount_capacity": 4, "other_volume_count": 0},
        ],
        "workloads": [
            {"name": "w", "current_ready": 2, "min_ready": 1},
        ],
    }
    result = simulate_and_assert(payload)
    assert result["summary"]["total_batches"] == 2
    assert all(len(b["pods"]) == 1 for b in result["batches"])
    summary = result["summary"]["workload_min_ready_observed"][0]
    assert summary["minimum_ready_observed"] == 1


# --------------------------------------------------------------------------- #
# 场景 4：其他卷占满目标节点的可用位，且没有同批可从该节点卸走的迁移卷——节点卡死
# --------------------------------------------------------------------------- #
def test_node_capacity_blocked_by_other_volumes():
    # 三节点单向迁移：vol-x 从 node-2 前往 node-1，但 node-1 被一个不迁移的
    # 其他卷占满；本批没有任何迁移卷从 node-1 卸走，节点无空位可释放。
    payload = {
        "pods": [
            {
                "name": "db-x-0",
                "workload": "db-x",
                "volume_id": "vol-x0",
                "source_node": "node-2",
                "target_node": "node-1",
            },
            {
                "name": "db-y-0",
                "workload": "db-y",
                "volume_id": "vol-y0",
                "source_node": "node-2",
                "target_node": "node-3",
            },
        ],
        "nodes": [
            # node-1：容量 1，已被不迁移的其他卷占满。
            {"name": "node-1", "mount_capacity": 1, "other_volume_count": 1},
            {"name": "node-2", "mount_capacity": 4, "other_volume_count": 0},
            {"name": "node-3", "mount_capacity": 4, "other_volume_count": 0},
        ],
        "workloads": [
            {"name": "db-x", "current_ready": 1, "min_ready": 0},
            {"name": "db-y", "current_ready": 1, "min_ready": 0},
        ],
    }
    req = PlanRequest.model_validate(payload)
    result = solve(req)

    assert result["solvable"] is False
    blockers = result["blockers"]
    assert blockers is not None
    assert "node-1" in {x["node"] for x in blockers["stuck_nodes"]}
    node_block = next(x for x in blockers["stuck_nodes"] if x["node"] == "node-1")
    assert node_block["mounts_at_stall"] == 1
    assert node_block["capacity"] == 1
    assert node_block["other_volume_count"] == 1
    pod_blocker = next(x for x in blockers["pod_blockers"] if x["pod"] == "db-x-0")
    assert any("node-1" in r and "上限" in r for r in pod_blocker["reasons"])
    # db-y-0 可以先迁走，但它的迁移解不开 node-1 的死结：
    # 最远可达状态里只剩 db-x-0，迁移进度停在 1/2。
    assert blockers["migrated_pods"] == ["db-y-0"]
    assert blockers["remaining_pods"] == ["db-x-0"]
    assert "1/2" in blockers["hint"]


# --------------------------------------------------------------------------- #
# 场景 5：多工作负载并行、多批次，含其他卷占用
# --------------------------------------------------------------------------- #
def test_mixed_workloads_multi_batch():
    payload = {
        "pods": [
            {
                "name": "a-0",
                "workload": "wa",
                "volume_id": "va0",
                "source_node": "n1",
                "target_node": "n2",
            },
            {
                "name": "a-1",
                "workload": "wa",
                "volume_id": "va1",
                "source_node": "n1",
                "target_node": "n3",
            },
            {
                "name": "b-0",
                "workload": "wb",
                "volume_id": "vb0",
                "source_node": "n2",
                "target_node": "n1",
            },
            {
                "name": "c-0",
                "workload": "wc",
                "volume_id": "vc0",
                "source_node": "n3",
                "target_node": "n2",
            },
        ],
        "nodes": [
            {"name": "n1", "mount_capacity": 3, "other_volume_count": 1},
            {"name": "n2", "mount_capacity": 3, "other_volume_count": 0},
            {"name": "n3", "mount_capacity": 2, "other_volume_count": 1},
        ],
        "workloads": [
            {"name": "wa", "current_ready": 2, "min_ready": 1},
            {"name": "wb", "current_ready": 1, "min_ready": 0},
            {"name": "wc", "current_ready": 1, "min_ready": 1},
        ],
    }
    # wc 的唯一副本不允许停，因此 c-0 永远迁不动 -> 无解。
    blocked = solve(PlanRequest.model_validate(payload))
    assert blocked["solvable"] is False
    assert "wc" in {
        x["workload"] for x in blocked["blockers"]["stuck_workloads"]
    }

    # 放宽 wc 下限后得到完整方案；wa 下限 1，两个副本仍不允许同批。
    payload["workloads"][2]["min_ready"] = 0
    result = simulate_and_assert(payload)
    assert result["summary"]["total_batches"] >= 1
    # wa 下限 1，两个副本不允许同批。
    for b in result["batches"]:
        wa_in_batch = [p for p in b["pods"] if p.startswith("a-")]
        assert len(wa_in_batch) <= 1


# --------------------------------------------------------------------------- #
# 场景 6：12 个 Pod 的规模上限，BFS 必须可承受且结果完整
# --------------------------------------------------------------------------- #
def test_twelve_pods_scale():
    pods = []
    for i in range(12):
        pods.append(
            {
                "name": f"p{i}",
                "workload": f"w{i % 4}",
                "volume_id": f"v{i}",
                "source_node": f"n{i % 3}",
                "target_node": f"n{(i + 1) % 3}",
            }
        )
    payload = {
        "pods": pods,
        "nodes": [
            {"name": "n0", "mount_capacity": 12, "other_volume_count": 0},
            {"name": "n1", "mount_capacity": 12, "other_volume_count": 0},
            {"name": "n2", "mount_capacity": 12, "other_volume_count": 0},
        ],
        "workloads": [
            {"name": f"w{j}", "current_ready": 3, "min_ready": 1}
            for j in range(4)
        ],
    }
    result = simulate_and_assert(payload)
    assert result["summary"]["total_pods"] == 12
    assert sum(len(b["pods"]) for b in result["batches"]) == 12
    # 每个工作负载 3 副本、下限 1：每批最多走 2 个，至少 2 批。
    assert result["summary"]["total_batches"] >= 2


# --------------------------------------------------------------------------- #
# 输入校验
# --------------------------------------------------------------------------- #
def test_reject_over_12_pods():
    payload = base_swap_payload()
    base_pod = payload["pods"][0]
    payload["pods"] = [
        {
            **base_pod,
            "name": f"p{i}",
            "volume_id": f"vol{i}",
            "source_node": "node-1",
            "target_node": "node-2",
        }
        for i in range(13)
    ]
    with pytest.raises(PlanValidationError, match="1 到 12"):
        solve(PlanRequest.model_validate(payload))


def test_reject_duplicate_volume():
    payload = base_swap_payload()
    payload["pods"][1]["volume_id"] = "vol-a0"
    with pytest.raises(PlanValidationError, match="独占"):
        solve(PlanRequest.model_validate(payload))


def test_reject_same_source_target():
    payload = base_swap_payload()
    payload["pods"][0]["target_node"] = "node-1"
    with pytest.raises(PlanValidationError, match="无需迁移"):
        solve(PlanRequest.model_validate(payload))


def test_reject_unknown_node_reference():
    payload = base_swap_payload()
    payload["pods"][0]["target_node"] = "node-x"
    with pytest.raises(PlanValidationError, match="未在 nodes"):
        solve(PlanRequest.model_validate(payload))


def test_reject_initial_overcapacity():
    payload = base_swap_payload()
    payload["nodes"][0]["other_volume_count"] = 2  # 上限 1，初始即超额
    with pytest.raises(PlanValidationError, match="初始挂载量"):
        solve(PlanRequest.model_validate(payload))


def test_reject_min_ready_above_current():
    payload = base_swap_payload()
    payload["workloads"][0]["min_ready"] = 2
    with pytest.raises(PlanValidationError, match="初始状态"):
        solve(PlanRequest.model_validate(payload))
