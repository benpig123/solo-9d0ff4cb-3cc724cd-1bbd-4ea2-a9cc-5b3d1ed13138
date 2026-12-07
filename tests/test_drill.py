"""卸卷演练 API 测试：真实 /proc 取证、两种占用、前缀区分、放行闸门与并发线性化。

这些测试会通过 API 真实拉起 ``app.drill_worker`` 子进程（与 pytest 同 PID
命名空间），并扫描真实 ``/proc``；伪造 /proc 树的用例则直接调用扫描器，
覆盖“证据取不到”与路径匹配边界。
"""

from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import drill
from app.main import app


# --------------------------------------------------------------------------- #
# 夹具：每个测试使用 tmp 根目录的独立 DrillStore，结束后回收全部子进程
# --------------------------------------------------------------------------- #
@pytest.fixture
def drill_env(tmp_path, monkeypatch):
    store = drill.DrillStore(tmp_path / "volume-drill")
    monkeypatch.setattr(drill, "store", store)
    client = TestClient(app)
    yield {"store": store, "client": client, "root": tmp_path / "volume-drill"}
    store.reset()


def swap_payload() -> dict:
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


def create_drill(client: TestClient, payload: dict | None = None) -> dict:
    resp = client.post("/drills", json=payload or swap_payload())
    assert resp.status_code == 201, resp.text
    return resp.json()


def stop_all(client: TestClient, drill_id: str, pids: list[int]) -> None:
    for pid in pids:
        r = client.post(f"/drills/{drill_id}/processes/{pid}/stop")
        assert r.status_code == 200, r.text


# --------------------------------------------------------------------------- #
# 1. 开启演练：原 /plan 请求体 -> 批次 + 容器内卷目录
# --------------------------------------------------------------------------- #
def test_create_drill_reuses_plan_request_and_creates_volume_dirs(drill_env):
    client = drill_env["client"]
    d = create_drill(client)
    assert d["drill_id"].startswith("DRILL-")
    assert d["total_batches"] == 1
    assert d["plan"]["solvable"] is True
    assert d["gates"] == {"1": "open"}
    # 容器内目录确实按 volume_id 创建。
    root = Path(d["root_dir"])
    assert (root / "vol-a0").is_dir()
    assert (root / "vol-b0").is_dir()
    assert {v["volume_id"] for v in d["volumes"]} == {"vol-a0", "vol-b0"}
    assert all(v["batch_no"] == 1 for v in d["volumes"])
    # /docs 的 openapi 已收录演练路由。
    paths = client.get("/openapi.json").json()["paths"]
    assert "/drills" in paths
    assert "/drills/{drill_id}/batches/{batch_no}/confirm-release" in paths


def test_create_drill_validation_errors_are_422(drill_env):
    client = drill_env["client"]
    r = client.post("/drills", json={"pods": [], "nodes": [], "workloads": []})
    assert r.status_code == 422

    bad = swap_payload()
    bad["pods"][0]["target_node"] = "node-1"  # 源 == 目标，业务校验失败
    r = client.post("/drills", json=bad)
    assert r.status_code == 422
    assert "无需迁移" in r.json()["detail"]


def test_unknown_drill_returns_404(drill_env):
    client = drill_env["client"]
    assert client.get("/drills/DRILL-NOPE").status_code == 404
    assert client.post("/drills/DRILL-NOPE/batches/1/confirm-release").status_code == 404
    d = create_drill(client)
    assert client.get(f"/drills/{d['drill_id']}/batches/9/occupancy").status_code == 404


# --------------------------------------------------------------------------- #
# 2. cwd 占用：按批号列出卷 / PID / 原因，确认受阻且闸门保持开放
# --------------------------------------------------------------------------- #
def test_cwd_occupation_blocks_confirm_but_volume_still_accepts(drill_env):
    client = drill_env["client"]
    d = create_drill(client)
    did = d["drill_id"]

    r = client.post(
        f"/drills/{did}/processes",
        json={"volume_id": "vol-a0", "mode": "cwd", "label": "cwd-holder"},
    )
    assert r.status_code == 201, r.text
    pid = r.json()["pid"]

    occ = client.get(f"/drills/{did}/batches/1/occupancy").json()
    assert occ["evidence_status"] == "ok"
    assert occ["release_allowed"] is False
    vol_a = next(v for v in occ["volumes"] if v["volume_id"] == "vol-a0")
    assert vol_a["occupied"] is True
    assert len(vol_a["occupations"]) == 1
    item = vol_a["occupations"][0]
    assert item["pid"] == pid
    assert item["reason"] == "cwd-in-volume"
    assert item["path"].endswith("vol-a0")
    assert "工作目录" in item["detail"]
    # 另一块卷未被占用。
    vol_b = next(v for v in occ["volumes"] if v["volume_id"] == "vol-b0")
    assert vol_b["occupied"] is False

    # 整批不放行；闸门仍是 open，卷仍可接受新的占用请求。
    cf = client.post(f"/drills/{did}/batches/1/confirm-release").json()
    assert cf["released"] is False
    assert cf["gate_after"] == "open"
    assert cf["occupied_volume_count"] == 1
    assert {o["pid"] for o in cf["occupations"]} == {pid}

    r2 = client.post(
        f"/drills/{did}/processes",
        json={"volume_id": "vol-a0", "mode": "cwd", "label": "second-holder"},
    )
    assert r2.status_code == 201, r2.text
    pid2 = r2.json()["pid"]

    # 结束两个进程后，证据清空，可以放行关闸。
    stop_all(client, did, [pid, pid2])
    time.sleep(0.2)
    cf2 = client.post(f"/drills/{did}/batches/1/confirm-release").json()
    assert cf2["released"] is True, cf2
    assert cf2["gate_after"] == "closed"
    assert cf2["occupations"] == []

    # 关闸后该批卷的新占用入口关闭 -> 409。
    r3 = client.post(f"/drills/{did}/processes", json={"volume_id": "vol-a0", "mode": "cwd"})
    assert r3.status_code == 409
    assert "新占用入口已关闭" in r3.json()["detail"]


# --------------------------------------------------------------------------- #
# 3. 打开卷内文件后删除：fd 仍打开照样算占用，路径带 (deleted)
# --------------------------------------------------------------------------- #
def test_deleted_open_file_still_counts_as_occupation(drill_env):
    client = drill_env["client"]
    d = create_drill(client)
    did = d["drill_id"]

    r = client.post(
        f"/drills/{did}/processes",
        json={"volume_id": "vol-b0", "mode": "open-delete", "file_name": "ledger.dat"},
    )
    assert r.status_code == 201, r.text
    pid = r.json()["pid"]

    occ = client.get(f"/drills/{did}/occupancy?batch_no=1").json()
    vol_b = next(v for v in occ["volumes"] if v["volume_id"] == "vol-b0")
    assert vol_b["occupied"] is True
    reasons = {(o["pid"], o["reason"]) for o in vol_b["occupations"]}
    assert (pid, "open-deleted-file") in reasons
    deleted = next(o for o in vol_b["occupations"] if o["pid"] == pid)
    assert deleted["path"].endswith("ledger.dat (deleted)")
    assert "已被删除" in deleted["detail"]

    # 磁盘上文件名确实已不存在（但进程 fd 持有）。
    assert not (Path(d["root_dir"]) / "vol-b0" / "ledger.dat").exists()

    cf = client.post(f"/drills/{did}/batches/1/confirm-release").json()
    assert cf["released"] is False
    assert any(o["reason"] == "open-deleted-file" for o in cf["occupations"])

    stop_all(client, did, [pid])
    time.sleep(0.2)
    cf2 = client.post(f"/drills/{did}/batches/1/confirm-release").json()
    assert cf2["released"] is True, cf2


def test_stop_unknown_pid_404(drill_env):
    client = drill_env["client"]
    d = create_drill(client)
    r = client.post(f"/drills/{d['drill_id']}/processes/999999/stop")
    assert r.status_code == 404


def test_start_unknown_volume_and_unsafe_filename(drill_env):
    client = drill_env["client"]
    d = create_drill(client)
    did = d["drill_id"]

    r = client.post(f"/drills/{did}/processes", json={"volume_id": "vol-nope", "mode": "cwd"})
    assert r.status_code == 404

    # file_name 不允许携带路径分量，防止写出卷目录。
    r = client.post(
        f"/drills/{did}/processes",
        json={"volume_id": "vol-b0", "mode": "open-delete", "file_name": "../escape.dat"},
    )
    assert r.status_code == 422
    r = client.post(
        f"/drills/{did}/processes",
        json={"volume_id": "vol-b0", "mode": "open-delete", "file_name": "a/b.dat"},
    )
    assert r.status_code == 422

    # 合法启动后进程列表可查，DELETE 别名也能结束进程。
    r = client.post(
        f"/drills/{did}/processes",
        json={"volume_id": "vol-a0", "mode": "cwd", "label": "list-me"},
    )
    assert r.status_code == 201
    pid = r.json()["pid"]
    listing = client.get(f"/drills/{did}/processes").json()["processes"]
    assert any(p["pid"] == pid and p["label"] == "list-me" and p["status"] == "running" for p in listing)
    r = client.delete(f"/drills/{did}/processes/{pid}")
    assert r.status_code == 200
    assert r.json()["status"] == "stopped"


# --------------------------------------------------------------------------- #
# 4. 目录名前缀相同的卷分别计算（分量前缀匹配，不做字符串前缀误配）
# --------------------------------------------------------------------------- #
def prefix_payload() -> dict:
    return {
        "pods": [
            {"name": "p-short", "workload": "w1", "volume_id": "vol-prefix",
             "source_node": "n1", "target_node": "n2"},
            {"name": "p-long", "workload": "w2", "volume_id": "vol-prefix-extra",
             "source_node": "n1", "target_node": "n2"},
        ],
        "nodes": [
            {"name": "n1", "mount_capacity": 4, "other_volume_count": 0},
            {"name": "n2", "mount_capacity": 4, "other_volume_count": 0},
        ],
        "workloads": [
            {"name": "w1", "current_ready": 1, "min_ready": 0},
            {"name": "w2", "current_ready": 1, "min_ready": 0},
        ],
    }


def test_same_prefix_volume_dirs_counted_separately(drill_env):
    client = drill_env["client"]
    d = create_drill(client, prefix_payload())
    did = d["drill_id"]
    assert d["total_batches"] == 1

    # 只在长名卷里放一个 cwd 进程。
    r = client.post(
        f"/drills/{did}/processes",
        json={"volume_id": "vol-prefix-extra", "mode": "cwd"},
    )
    assert r.status_code == 201, r.text
    pid_long = r.json()["pid"]

    occ = client.get(f"/drills/{did}/batches/1/occupancy").json()
    by_id = {v["volume_id"]: v for v in occ["volumes"]}
    assert by_id["vol-prefix-extra"]["occupied"] is True
    assert [o["pid"] for o in by_id["vol-prefix-extra"]["occupations"]] == [pid_long]
    # 短名卷是长名卷的字符串前缀，但按路径分量不得被连带判定。
    assert by_id["vol-prefix"]["occupied"] is False

    # 再在短名卷放一个进程：两块卷各自独立占用、各有 PID。
    r2 = client.post(
        f"/drills/{did}/processes",
        json={"volume_id": "vol-prefix", "mode": "cwd"},
    )
    assert r2.status_code == 201, r2.text
    pid_short = r2.json()["pid"]

    occ2 = client.get(f"/drills/{did}/occupancy").json()
    by_id2 = {v["volume_id"]: v for v in occ2["volumes"]}
    assert by_id2["vol-prefix"]["occupied"] is True
    assert by_id2["vol-prefix-extra"]["occupied"] is True
    assert {o["pid"] for o in by_id2["vol-prefix"]["occupations"]} == {pid_short}
    assert {o["pid"] for o in by_id2["vol-prefix-extra"]["occupations"]} == {pid_long}
    assert occ2["occupation_count"] == 2

    stop_all(client, did, [pid_long, pid_short])


# --------------------------------------------------------------------------- #
# 5. 多批次：关一批只关该批入口，批外卷照常使用
# --------------------------------------------------------------------------- #
def two_batch_payload() -> dict:
    return {
        "pods": [
            {"name": "w-0", "workload": "w", "volume_id": "va0",
             "source_node": "n1", "target_node": "n2"},
            {"name": "w-1", "workload": "w", "volume_id": "va1",
             "source_node": "n1", "target_node": "n2"},
        ],
        "nodes": [
            {"name": "n1", "mount_capacity": 4, "other_volume_count": 0},
            {"name": "n2", "mount_capacity": 4, "other_volume_count": 0},
        ],
        "workloads": [{"name": "w", "current_ready": 2, "min_ready": 1}],
    }


def test_closed_batch_gate_does_not_affect_other_batches(drill_env):
    client = drill_env["client"]
    d = create_drill(client, two_batch_payload())
    did = d["drill_id"]
    assert d["total_batches"] == 2
    batch_vols = {b["batch_no"]: b["volume_ids"] for b in d["batches"]}
    b1_vol = batch_vols[1][0]
    b2_vol = batch_vols[2][0]
    assert b1_vol != b2_vol

    # 批次 1 干净放行并关闸。
    cf1 = client.post(f"/drills/{did}/batches/1/confirm-release").json()
    assert cf1["released"] is True, cf1
    assert cf1["gate_after"] == "closed"

    # 批次 1 的卷拒绝新占用。
    r = client.post(f"/drills/{did}/processes", json={"volume_id": b1_vol, "mode": "cwd"})
    assert r.status_code == 409

    # 批外（批次 2）卷照常接受占用，且确认批次 2 会被该占用挡住。
    r2 = client.post(f"/drills/{did}/processes", json={"volume_id": b2_vol, "mode": "cwd"})
    assert r2.status_code == 201, r2.text
    pid_b2 = r2.json()["pid"]

    cf2_blocked = client.post(f"/drills/{did}/batches/2/confirm-release").json()
    assert cf2_blocked["released"] is False
    assert {o["pid"] for o in cf2_blocked["occupations"]} == {pid_b2}
    assert cf2_blocked["gate_after"] == "open"

    # 批次 1 的闸门状态保持 closed，没有被批次 2 的检查影响。
    detail = client.get(f"/drills/{did}").json()
    assert detail["gates"]["1"] == "closed"
    assert detail["gates"]["2"] == "open"

    stop_all(client, did, [pid_b2])
    cf2 = client.post(f"/drills/{did}/batches/2/confirm-release").json()
    assert cf2["released"] is True, cf2


# --------------------------------------------------------------------------- #
# 6. 取不到证据：伪造 /proc 不可读 -> 整批不放行、闸门保持开放
# --------------------------------------------------------------------------- #
def test_unavailable_proc_evidence_blocks_release(drill_env, tmp_path):
    store = drill_env["store"]
    client = drill_env["client"]
    d = create_drill(client, swap_payload())
    drill_obj = store.require(d["drill_id"])
    vol = drill_obj.volumes["vol-a0"]

    missing_proc = tmp_path / "no-proc"
    result = drill.scan_volumes([vol], proc_root=missing_proc)
    assert result.evidence_status == drill.EVIDENCE_UNAVAILABLE
    assert result.release_allowed is False
    assert result.errors

    verdict = store.confirm_batch(drill_obj, 1, proc_root=missing_proc)
    assert verdict["released"] is False
    assert verdict["evidence_status"] == "unavailable"
    assert verdict["gate_after"] == "open"

    # 真实 /proc 干净时同批可以放行（证据恢复）。
    verdict_real = store.confirm_batch(drill_obj, 1)
    assert verdict_real["released"] is True, verdict_real
    assert verdict_real["gate_after"] == "closed"


def test_synthetic_proc_tree_matching_and_partial_evidence(tmp_path):
    root = tmp_path / "drill-root" / "D1"
    short = root / "vol-prefix"
    long = root / "vol-prefix-extra"
    short.mkdir(parents=True)
    long.mkdir(parents=True)
    vols = [
        drill.VolumeDir("vol-prefix", "vol-prefix", short, "p-short", 1),
        drill.VolumeDir("vol-prefix-extra", "vol-prefix-extra", long, "p-long", 1),
    ]

    proc = tmp_path / "fake-proc"

    def pid_dir(pid: int) -> Path:
        p = proc / str(pid)
        p.mkdir(parents=True, exist_ok=True)
        return p

    # pid 100：cwd 在长名卷的子目录里。
    p100 = pid_dir(100)
    (p100 / "comm").write_text("worker-long\n")
    os.symlink(str(long / "subdir"), p100 / "cwd")

    # pid 101：cwd 正好是短名卷根。
    p101 = pid_dir(101)
    os.symlink(str(short), p101 / "cwd")

    # pid 102：持有短名卷内已删除文件的 fd。
    p102 = pid_dir(102)
    fd102 = p102 / "fd"
    fd102.mkdir()
    os.symlink(str(short / "secret.dat") + " (deleted)", fd102 / "3")

    # pid 103：无关进程（解释器），不得匹配。
    p103 = pid_dir(103)
    fd103 = p103 / "fd"
    fd103.mkdir()
    os.symlink("/usr/local/bin/python", fd103 / "0")
    os.symlink("socket:[12345]", fd103 / "1")

    # pid 104：fd 目录权限 000，制造“证据读不全”。
    p104 = pid_dir(104)
    fd104 = p104 / "fd"
    fd104.mkdir()
    os.chmod(fd104, 0o000)
    try:
        result = drill.scan_volumes(vols, proc_root=proc)
    finally:
        os.chmod(fd104, 0o755)

    by_volume = {v.volume_id: v for v in result.volumes}
    long_occs = by_volume["vol-prefix-extra"].occupations
    assert [(o.pid, o.reason) for o in long_occs] == [(100, "cwd-in-volume")]
    short_reasons = sorted((o.pid, o.reason) for o in by_volume["vol-prefix"].occupations)
    assert short_reasons == [(101, "cwd-in-volume"), (102, "open-deleted-file")]
    assert result.evidence_status == drill.EVIDENCE_PARTIAL
    assert any("104" in e for e in result.errors)
    assert result.release_allowed is False


# --------------------------------------------------------------------------- #
# 7. 并发：confirm 与 start 同时打，锁保证线性化不变量
# --------------------------------------------------------------------------- #
def test_concurrent_confirm_and_start_linearizable(drill_env):
    client = drill_env["client"]
    d = create_drill(client, prefix_payload())
    did = d["drill_id"]
    volume_ids = [v["volume_id"] for v in d["volumes"]]

    barrier = threading.Barrier(9)

    def confirm_once(_idx: int) -> dict:
        barrier.wait()
        r = client.post(f"/drills/{did}/batches/1/confirm-release")
        assert r.status_code == 200
        return r.json()

    def start_once(idx: int) -> dict:
        barrier.wait()
        r = client.post(
            f"/drills/{did}/processes",
            json={"volume_id": volume_ids[idx % 2], "mode": "cwd", "label": f"race-{idx}"},
        )
        return {"status": r.status_code, "body": r.json()}

    with ThreadPoolExecutor(max_workers=9) as pool:
        confirm_futures = [pool.submit(confirm_once, i) for i in range(3)]
        start_futures = [pool.submit(start_once, i) for i in range(6)]
        confirms = [f.result() for f in confirm_futures]
        starts = [f.result() for f in start_futures]

    # 放行结论与证据必须自洽。
    for cf in confirms:
        if cf["released"]:
            assert cf["evidence_status"] == "ok"
            assert cf["occupations"] == []
            assert cf["gate_after"] == "closed"
        else:
            assert cf["occupation_count"] > 0 or cf["evidence_status"] != "ok"
            assert cf["gate_after"] == "open"

    # 占用请求只有两种结局：成功 201（进程真实存在）或关闸后 409。
    started_pids: list[int] = []
    for s in starts:
        assert s["status"] in (201, 409), s
        if s["status"] == 201:
            started_pids.append(s["body"]["pid"])
        else:
            assert "新占用入口已关闭" in s["body"]["detail"]

    # 一旦有任意一次 confirm 放行，批次闸门最终必为 closed；否则保持 open。
    detail = client.get(f"/drills/{did}").json()
    any_released = any(cf["released"] for cf in confirms)
    assert detail["gates"]["1"] == ("closed" if any_released else "open")

    # 成功拉起的进程都能在 /proc 占用列表里找到；收尾停止后可最终放行。
    stop_all(client, did, started_pids)
    time.sleep(0.3)
    final = client.post(f"/drills/{did}/batches/1/confirm-release").json()
    assert final["released"] is True, final


def test_drill_list_and_detail_shape(drill_env):
    client = drill_env["client"]
    d = create_drill(client)
    listing = client.get("/drills").json()["drills"]
    assert len(listing) == 1
    assert listing[0]["drill_id"] == d["drill_id"]
    detail = client.get(f"/drills/{d['drill_id']}").json()
    assert len(detail["volumes"]) == 2
    assert detail["batches"][0]["batch_no"] == 1
    # DELETE 演练会停止进程并删除目录。
    r = client.delete(f"/drills/{d['drill_id']}")
    assert r.status_code == 200
    assert client.get(f"/drills/{d['drill_id']}").status_code == 404
