"""Batch planning engine.

规则（与题目一一对应）：

1. 每个批次先停止本批 Pod、卸下本批全部卷，再把卷挂到目标节点，
   整批 Pod 恢复就绪后才进入下一批。
2. 迁移期间任一工作负载的就绪数不得低于其 min_ready。
3. 任一节点的卷挂载量不得超过其 mount_capacity（先统计与迁移无关的
   other_volume_count 占用）。
4. 每块卷为 Pod 独占，挂载量按“其他固定占用 + 当前已在该节点上的卷”计算。

求解器对“已迁移 Pod 集合（位掩码）”做广度优先搜索：每个状态按批次大小
从大到小枚举满足约束的非空批次，最先到达全部迁移完成的路径批次最少。
无法到达时给出卡住的工作负载 / 节点诊断。

性能：12 个 Pod 上限下，就绪约束按工作负载位掩码做位计数、挂载约束只对
本批涉及的节点做增量计算，枚举用组合生成（Gosper 风格）而不是全量子掩码排序。
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator

from .models import PlanRequest, PodSpec


class PlanValidationError(ValueError):
    """输入本身不合法（对应 HTTP 422）。"""


# --------------------------------------------------------------------------- #
# 输入校验
# --------------------------------------------------------------------------- #
def validate_request(req: PlanRequest) -> None:
    if not 1 <= len(req.pods) <= 12:
        raise PlanValidationError("待迁移 Pod 数量必须在 1 到 12 之间")

    pod_names = [p.name for p in req.pods]
    if len(set(pod_names)) != len(pod_names):
        raise PlanValidationError("Pod 名称存在重复")

    volume_ids = [p.volume_id for p in req.pods]
    if len(set(volume_ids)) != len(volume_ids):
        raise PlanValidationError("volume_id 存在重复，每块卷必须独占")

    node_names = [n.name for n in req.nodes]
    if len(set(node_names)) != len(node_names):
        raise PlanValidationError("节点名称存在重复")

    workload_names = [w.name for w in req.workloads]
    if len(set(workload_names)) != len(workload_names):
        raise PlanValidationError("工作负载名称存在重复")

    node_set = set(node_names)
    workload_set = set(workload_names)

    for pod in req.pods:
        if pod.workload not in workload_set:
            raise PlanValidationError(
                f"Pod {pod.name} 的工作负载 {pod.workload} 未在 workloads 中声明"
            )
        if pod.source_node not in node_set:
            raise PlanValidationError(
                f"Pod {pod.name} 的源节点 {pod.source_node} 未在 nodes 中声明"
            )
        if pod.target_node not in node_set:
            raise PlanValidationError(
                f"Pod {pod.name} 的目标节点 {pod.target_node} 未在 nodes 中声明"
            )
        if pod.source_node == pod.target_node:
            raise PlanValidationError(
                f"Pod {pod.name} 的源节点与目标节点相同（{pod.source_node}），无需迁移"
            )

    for w in req.workloads:
        if w.min_ready > w.current_ready:
            raise PlanValidationError(
                f"工作负载 {w.name} 的最低就绪数 {w.min_ready} 高于现有就绪数 "
                f"{w.current_ready}，初始状态即不满足约束"
            )

    # 初始挂载量：其他固定卷 + 尚在源节点上的迁移卷（此时一块都没迁走）。
    initial_usage = {n.name: n.other_volume_count for n in req.nodes}
    for pod in req.pods:
        initial_usage[pod.source_node] += 1
    for node in req.nodes:
        if initial_usage[node.name] > node.mount_capacity:
            raise PlanValidationError(
                f"节点 {node.name} 初始挂载量 {initial_usage[node.name]} 已超过挂载上限 "
                f"{node.mount_capacity}"
            )

    # 有迁移 Pod 的工作负载，其就绪数必须包含这些 Pod。
    migrating: dict[str, int] = {}
    for pod in req.pods:
        migrating[pod.workload] = migrating.get(pod.workload, 0) + 1
    workload_by_name = {w.name: w for w in req.workloads}
    for wl_name, count in migrating.items():
        spec = workload_by_name[wl_name]
        if count > spec.current_ready:
            raise PlanValidationError(
                f"工作负载 {wl_name} 申报的当前就绪数 {spec.current_ready} 少于其待迁移 "
                f"Pod 数 {count}"
            )


# --------------------------------------------------------------------------- #
# 面向响应报告的状态计算（语义直观，只在构造报告时调用，不在搜索热路径上）
# --------------------------------------------------------------------------- #
def _ready_during_batch(req: PlanRequest, mask: int, batch: int) -> dict[str, int]:
    """批次执行期间（本批 Pod 已停止、其余已迁移 Pod 已恢复）各工作负载就绪数。"""

    ready = {w.name: w.current_ready for w in req.workloads}
    for i, pod in enumerate(req.pods):
        if mask & (1 << i):
            # 之前批次迁移的 Pod 已在目标节点恢复就绪，就绪数不变。
            continue
        if batch & (1 << i):
            ready[pod.workload] -= 1  # 本批停掉
    return ready


def _node_usage(req: PlanRequest, mask: int, batch: int) -> dict[str, int]:
    """挂载动作完成后的节点挂载量。

    - 其他固定卷始终占用；
    - mask 中已迁移的卷与 batch 中本批挂入的卷位于目标节点；
    - 其余卷仍在源节点。
    """

    usage = {n.name: n.other_volume_count for n in req.nodes}
    for i, pod in enumerate(req.pods):
        if mask & (1 << i) or batch & (1 << i):
            usage[pod.target_node] += 1
        else:
            usage[pod.source_node] += 1
    return usage


# --------------------------------------------------------------------------- #
# 组合枚举
# --------------------------------------------------------------------------- #
def _iter_nonempty_submasks(bits: int) -> Iterator[int]:
    """bits 的全部非空子掩码，按整数降序（大批次优先，顺序确定、无需排序）。"""

    sub = bits
    while sub:
        yield sub
        sub = (sub - 1) & bits


# --------------------------------------------------------------------------- #
# 主求解流程
# --------------------------------------------------------------------------- #
def solve(req: PlanRequest) -> dict:
    validate_request(req)

    n = len(req.pods)
    full = (1 << n) - 1
    capacity = {node.name: node.mount_capacity for node in req.nodes}
    min_ready = {w.name: w.min_ready for w in req.workloads}
    current_ready = {w.name: w.current_ready for w in req.workloads}

    # 预构建索引。
    wl_masks: dict[str, int] = {w.name: 0 for w in req.workloads}
    pod_meta: list[tuple[str, str, str]] = []  # (workload, source, target)
    for i, pod in enumerate(req.pods):
        wl_masks[pod.workload] |= 1 << i
        pod_meta.append((pod.workload, pod.source_node, pod.target_node))
    wl_order = [w.name for w in req.workloads]

    def eligible(batch: int, base_usage: dict[str, int]) -> bool:
        # 约束一：批次停掉的副本不能把任一工作负载压到就绪下限以下。
        for wl in wl_order:
            if current_ready[wl] - (batch & wl_masks[wl]).bit_count() < min_ready[wl]:
                return False

        # 约束二：本批卷从源节点 -1、目标节点 +1，只检查涉及的节点。
        delta: dict[str, int] = {}
        b = batch
        while b:
            low = b & -b
            i = low.bit_length() - 1
            _, src, dst = pod_meta[i]
            delta[src] = delta.get(src, 0) - 1
            delta[dst] = delta.get(dst, 0) + 1
            b ^= low
        for node, d in delta.items():
            if base_usage[node] + d > capacity[node]:
                return False
        return True

    def iter_batches(mask: int, base_usage: dict[str, int]) -> Iterator[int]:
        """枚举 mask 状态下所有满足约束的非空批次，大批次优先。

        子掩码按整数降序天然保证“位数多的在前”；visited 状态直接跳过、
        不做合法性计算，从而在搜索后段把每层开销压到最低。
        """

        remaining = full ^ mask
        for batch in _iter_nonempty_submasks(remaining):
            if (mask | batch) in parents:
                continue
            if eligible(batch, base_usage):
                yield batch

    # BFS：状态 = 已迁移 Pod 的位掩码；首批到达 full 的路径批次最少。
    parents: dict[int, tuple[int, int] | None] = {0: None}
    # 每个状态对应的挂载量基线，随状态入队一次性增量计算。
    usages: dict[int, dict[str, int]] = {
        0: _node_usage(req, 0, 0),
    }
    queue: deque[int] = deque([0])

    while queue:
        mask = queue.popleft()
        if mask == full:
            break
        base_usage = usages[mask]
        for batch in iter_batches(mask, base_usage):
            nxt = mask | batch
            if nxt in parents:
                continue
            parents[nxt] = (mask, batch)
            # 增量维护挂载量：本批卷源节点 -1、目标节点 +1。
            nxt_usage = dict(base_usage)
            b = batch
            while b:
                low = b & -b
                i = low.bit_length() - 1
                _, src, dst = pod_meta[i]
                nxt_usage[src] -= 1
                nxt_usage[dst] += 1
                b ^= low
            usages[nxt] = nxt_usage
            queue.append(nxt)

    if full in parents:
        batches = _reconstruct_batches(parents, full)
        return _build_solved_response(req, batches)
    return _build_blocked_response(req, parents, capacity, min_ready)


def _reconstruct_batches(
    parents: dict[int, tuple[int, int] | None], end_mask: int
) -> list[int]:
    batches: list[int] = []
    mask = end_mask
    while parents[mask] is not None:
        prev, batch = parents[mask]  # type: ignore[misc]
        batches.append(batch)
        mask = prev
    batches.reverse()
    return batches


# --------------------------------------------------------------------------- #
# 响应构造
# --------------------------------------------------------------------------- #
def _build_solved_response(req: PlanRequest, batches: list[int]) -> dict:
    batch_reports: list[dict] = []
    observed_min = {w.name: w.current_ready for w in req.workloads}

    mask = 0
    for idx, batch in enumerate(batches, start=1):
        pods = [req.pods[i].name for i in range(len(req.pods)) if batch & (1 << i)]
        stop = [
            {
                "pod": req.pods[i].name,
                "workload": req.pods[i].workload,
                "volume_id": req.pods[i].volume_id,
                "node": req.pods[i].source_node,
            }
            for i in range(len(req.pods))
            if batch & (1 << i)
        ]
        attach = [
            {
                "pod": req.pods[i].name,
                "workload": req.pods[i].workload,
                "volume_id": req.pods[i].volume_id,
                "node": req.pods[i].target_node,
            }
            for i in range(len(req.pods))
            if batch & (1 << i)
        ]

        ready_during = _ready_during_batch(req, mask, batch)
        for wl_name, value in ready_during.items():
            observed_min[wl_name] = min(observed_min[wl_name], value)

        usage_after = _node_usage(req, mask, batch)
        node_reports = [
            {
                "node": node.name,
                "mounts_after_batch": usage_after[node.name],
                "capacity": node.mount_capacity,
                "other_volume_count": node.other_volume_count,
            }
            for node in req.nodes
        ]
        workload_reports = [
            {
                "workload": w.name,
                "ready_during_batch": ready_during[w.name],
                "min_ready": w.min_ready,
                "satisfies_floor": ready_during[w.name] >= w.min_ready,
            }
            for w in req.workloads
        ]

        batch_reports.append(
            {
                "batch_no": idx,
                "pods": pods,
                "step_1_stop_and_detach": stop,
                "step_2_attach_and_recover": attach,
                "workload_ready": workload_reports,
                "node_mounts": node_reports,
            }
        )
        mask |= batch

    final_usage = _node_usage(req, mask, 0)
    return {
        "solvable": True,
        "summary": {
            "total_pods": len(req.pods),
            "total_batches": len(batches),
            "workload_min_ready_observed": [
                {
                    "workload": w.name,
                    "current_ready": w.current_ready,
                    "min_ready_floor": w.min_ready,
                    "minimum_ready_observed": observed_min[w.name],
                    "floor_never_breached": observed_min[w.name] >= w.min_ready,
                }
                for w in req.workloads
            ],
            "node_final_mounts": [
                {
                    "node": node.name,
                    "final_mounts": final_usage[node.name],
                    "capacity": node.mount_capacity,
                    "within_capacity": final_usage[node.name] <= node.mount_capacity,
                }
                for node in req.nodes
            ],
        },
        "batches": batch_reports,
        "blockers": None,
    }


def _build_blocked_response(
    req: PlanRequest,
    parents: dict[int, tuple[int, int] | None],
    capacity: dict[str, int],
    min_ready: dict[str, int],
) -> dict:
    # 可达状态里迁移进度最远的一个，作为“卡点”现场。
    stuck_mask = max(parents, key=lambda m: (m.bit_count(), m))
    remaining = ((1 << len(req.pods)) - 1) ^ stuck_mask

    ready = _ready_during_batch(req, stuck_mask, 0)
    usage = _node_usage(req, stuck_mask, 0)

    pod_blockers: list[dict] = []
    stuck_workloads: set[str] = set()
    stuck_nodes: set[str] = set()

    for i, pod in enumerate(req.pods):
        if not remaining & (1 << i):
            continue
        reasons: list[str] = []

        # 约束一：工作负载就绪下限（单迁该 Pod 也会跌破）。
        if ready[pod.workload] - 1 < min_ready[pod.workload]:
            reasons.append(
                f"工作负载 {pod.workload} 就绪数 {ready[pod.workload]} 已贴近下限 "
                f"{min_ready[pod.workload]}，再停 {pod.name} 会跌破下限"
            )
            stuck_workloads.add(pod.workload)

        # 约束二：目标节点挂载上限。
        if usage[pod.target_node] >= capacity[pod.target_node]:
            reasons.append(
                f"目标节点 {pod.target_node} 挂载量 {usage[pod.target_node]} 已达上限 "
                f"{capacity[pod.target_node]}，且没有同批可从该节点卸走的卷"
            )
            stuck_nodes.add(pod.target_node)

        if not reasons:
            # 单独迁可行、但被组合搜索排除的情况：给出说明而不是空诊断。
            reasons.append(
                f"{pod.name} 单独迁移可行，但任何包含它的可执行批次都无法推动搜索到达完成状态"
            )

        pod_blockers.append(
            {
                "pod": pod.name,
                "workload": pod.workload,
                "volume_id": pod.volume_id,
                "source_node": pod.source_node,
                "target_node": pod.target_node,
                "reasons": reasons,
            }
        )

    if stuck_mask == 0:
        hint = "不存在任何满足约束的起始批次，迁移在第 1 批之前即卡死"
    else:
        hint = (
            f"已完成 {stuck_mask.bit_count()}/{len(req.pods)} 个 Pod 后无任何可执行批次"
        )

    # 窗口内观察到的最低就绪数：扫描所有真正执行过的批次。
    observed_min = {w.name: w.current_ready for w in req.workloads}
    for state, parent in parents.items():
        if parent is None:
            continue
        _, batch = parent
        prev_state = state ^ batch
        ready_in_batch = _ready_during_batch(req, prev_state, batch)
        for wl_name, value in ready_in_batch.items():
            observed_min[wl_name] = min(observed_min[wl_name], value)

    return {
        "solvable": False,
        "summary": {
            "total_pods": len(req.pods),
            "total_batches": 0,
            "workload_min_ready_observed": [
                {
                    "workload": w.name,
                    "current_ready": w.current_ready,
                    "min_ready_floor": w.min_ready,
                    "minimum_ready_observed": observed_min[w.name],
                    "floor_never_breached": observed_min[w.name] >= w.min_ready,
                }
                for w in req.workloads
            ],
            "node_final_mounts": [
                {
                    "node": node.name,
                    "final_mounts": usage[node.name],
                    "capacity": node.mount_capacity,
                    "within_capacity": usage[node.name] <= node.mount_capacity,
                }
                for node in req.nodes
            ],
        },
        "batches": [],
        "blockers": {
            "hint": hint,
            "migrated_pods": [
                req.pods[i].name
                for i in range(len(req.pods))
                if stuck_mask & (1 << i)
            ],
            "remaining_pods": [
                req.pods[i].name
                for i in range(len(req.pods))
                if remaining & (1 << i)
            ],
            "stuck_workloads": [
                {
                    "workload": w.name,
                    "ready_at_stall": ready[w.name],
                    "min_ready_floor": w.min_ready,
                }
                for w in req.workloads
                if w.name in stuck_workloads
            ],
            "stuck_nodes": [
                {
                    "node": node.name,
                    "mounts_at_stall": usage[node.name],
                    "capacity": node.mount_capacity,
                    "other_volume_count": node.other_volume_count,
                }
                for node in req.nodes
                if node.name in stuck_nodes
            ],
            "pod_blockers": pod_blockers,
            "workload_ready_at_stall": [
                {
                    "workload": w.name,
                    "ready": ready[w.name],
                    "min_ready": w.min_ready,
                }
                for w in req.workloads
            ],
            "node_mounts_at_stall": [
                {
                    "node": node.name,
                    "mounts": usage[node.name],
                    "capacity": node.mount_capacity,
                }
                for node in req.nodes
            ],
        },
    }
