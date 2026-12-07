#!/usr/bin/env python3
"""卸卷演练端到端实测驱动（仅用 Python 标准库）。

对运行中的演练服务（uvicorn 或 docker compose 映射的 8000 端口）真实发起
HTTP 请求，并由服务端在容器/本机内真实拉起演练进程、扫描真实 /proc。

覆盖工单要求的关键实测：
  1. 卸卷受阻：cwd 留卷内 + 打开文件后删除，两种占用都被 /proc 取证到，
     整批 confirm 不放行；
  2. 前缀相同的卷（vol-data / vol-data-x）按路径分量分别计算；
  3. 结束进程后复扫干净 -> 整批放行并关闭该批新占用入口（再请求 409）；
  4. 多批次：关一批不影响批外卷，批外卷仍可占用并独立确认；
  5. 并发放行：confirm 与 start 同时打，校验线性化不变量，收尾后最终放行。

用法：
    python3 scripts/drill_demo.py --base http://127.0.0.1:8000 [--keep]
退出码非 0 表示有断言失败。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent

MULTI_BATCH_PAYLOAD = {
    "pods": [
        {"name": "w-0", "workload": "w", "volume_id": "va0", "source_node": "n1", "target_node": "n2"},
        {"name": "w-1", "workload": "w", "volume_id": "va1", "source_node": "n1", "target_node": "n2"},
    ],
    "nodes": [
        {"name": "n1", "mount_capacity": 4, "other_volume_count": 0},
        {"name": "n2", "mount_capacity": 4, "other_volume_count": 0},
    ],
    "workloads": [{"name": "w", "current_ready": 2, "min_ready": 1}],
}

PREFIX_PAYLOAD = json.loads((HERE / "demo_drill.json").read_text(encoding="utf-8"))

PASS = 0
FAIL = 0
CREATED: list[str] = []


def section(title: str) -> None:
    print(f"\n{'=' * 72}\n{title}\n{'=' * 72}")


def check(cond: bool, label: str, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {label}")
    else:
        FAIL += 1
        print(f"  [FAIL] {label} {('-> ' + detail) if detail else ''}")


def call(base: str, method: str, path: str, body: dict | None = None):
    url = base.rstrip("/") + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def wait_health(base: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        try:
            status, body = call(base, "GET", "/health")
            if status == 200 and body.get("status") == "ok":
                print(f"健康检查通过：{body}")
                return
        except Exception as exc:  # noqa: BLE001
            last = str(exc)
        time.sleep(0.5)
    raise SystemExit(f"服务 {base} 健康检查超时：{last}")


def create_drill(base: str, payload: dict) -> dict:
    status, body = call(base, "POST", "/drills", payload)
    if status != 201:
        raise SystemExit(f"开启演练失败 HTTP {status}: {body}")
    CREATED.append(body["drill_id"])
    return body


def start_proc(base: str, did: str, volume_id: str, mode: str, **extra) -> tuple[int, dict]:
    status, body = call(base, "POST", f"/drills/{did}/processes",
                       {"volume_id": volume_id, "mode": mode, **extra})
    return status, body


def stop_proc(base: str, did: str, pid: int) -> None:
    call(base, "POST", f"/drills/{did}/processes/{pid}/stop")


def print_occupancy(occ: dict) -> None:
    print(f"  证据状态={occ['evidence_status']} 扫描进程数={occ['scanned_pids']} "
          f"占用卷数={occ['occupied_volume_count']} 占用记录={occ['occupation_count']}")
    for vol in occ["volumes"]:
        if vol["occupied"]:
            print(f"  - 卷 {vol['volume_id']} 目录 {vol['dir']}")
            for o in vol["occupations"]:
                print(f"      PID={o['pid']} 原因={o['reason']} 进程={o['process']}")
                print(f"        路径={o['path']}")


# --------------------------------------------------------------------------- #
# 场景 1：卸卷受阻 + 前缀分别计算 + 删除仍占用 + 放行关闸
# --------------------------------------------------------------------------- #
def scenario_blocked_and_release(base: str) -> None:
    section("场景 1：本批卷有占用 -> 卸卷受阻；取证后释放 -> 整批放行并关闸")
    d = create_drill(base, PREFIX_PAYLOAD)
    did = d["drill_id"]
    print(f"演练批号 {did}，模拟卷根目录 {d['root_dir']}，批次数 {d['total_batches']}")
    check(d["total_batches"] == 1, "示例规划为 1 批（满位对调）")
    check({v["volume_id"] for v in d["volumes"]} == {"vol-data", "vol-data-x"},
          "两块前缀相同的卷都已建目录")

    s1, p1 = start_proc(base, did, "vol-data-x", "cwd", label="cwd-in-long-prefix")
    check(s1 == 201, "在 vol-data-x 拉起 cwd 占用进程", str(p1))
    pid_cwd = p1.get("pid")

    s2, p2 = start_proc(base, did, "vol-data", "open-delete", file_name="ledger.dat",
                        label="deleted-open")
    check(s2 == 201, "在 vol-data 拉起打开后删除文件的进程", str(p2))
    pid_del = p2.get("pid")

    occ_status, occ = call(base, "GET", f"/drills/{did}/batches/1/occupancy")
    check(occ_status == 200, "按批号查询占用 200")
    print_occupancy(occ)

    by_id = {v["volume_id"]: v for v in occ["volumes"]}
    check(by_id["vol-data-x"]["occupied"] and
          [o["pid"] for o in by_id["vol-data-x"]["occupations"]] == [pid_cwd] and
          by_id["vol-data-x"]["occupations"][0]["reason"] == "cwd-in-volume",
          "vol-data-x 仅被 cwd 进程占用，未被前缀相近的 vol-data 混淆")
    del_items = by_id["vol-data"]["occupations"]
    check(any(o["pid"] == pid_del and o["reason"] == "open-deleted-file"
              and o["path"].endswith("ledger.dat (deleted)") for o in del_items),
          "vol-data 上“文件已删但 fd 仍打开”被记为 open-deleted-file")
    check(occ["release_allowed"] is False, "存在占用时 release_allowed=false")

    cf_status, cf = call(base, "POST", f"/drills/{did}/batches/1/confirm-release")
    check(cf_status == 200 and cf["released"] is False, "整批确认不放行（released=false）")
    check(cf["gate_after"] == "open", "受阻后批次闸门仍开放，卷仍可接受占用")
    check(cf["occupation_count"] == 2, "确认结果列出 2 条占用证据", json.dumps(cf["occupations"], ensure_ascii=False))

    # 结束两个进程。
    stop_proc(base, did, pid_cwd)
    stop_proc(base, did, pid_del)
    time.sleep(0.4)

    occ2_status, occ2 = call(base, "GET", f"/drills/{did}/occupancy?batch_no=1")
    check(occ2["occupation_count"] == 0 and occ2["evidence_status"] == "ok",
          "进程结束后 /proc 复扫无占用、证据完整")

    cf2_status, cf2 = call(base, "POST", f"/drills/{did}/batches/1/confirm-release")
    check(cf2_status == 200 and cf2["released"] is True, "干净复扫后整批确认可卸")
    check(cf2["gate_after"] == "closed", "放行同时关闭该批卷新占用入口")

    s3, p3 = start_proc(base, did, "vol-data", "cwd")
    check(s3 == 409 and "新占用入口已关闭" in p3.get("detail", ""),
          "关闸后对该批卷的新占用请求被 409 拒绝", str(p3))


# --------------------------------------------------------------------------- #
# 场景 2：多批次，批外卷照常使用
# --------------------------------------------------------------------------- #
def scenario_other_batches(base: str) -> None:
    section("场景 2：多批次隔离——关闭批次 1 不影响批次 2 的卷")
    d = create_drill(base, MULTI_BATCH_PAYLOAD)
    did = d["drill_id"]
    check(d["total_batches"] == 2, "就绪下限迫使规划为 2 批", f"total_batches={d['total_batches']}")
    batch_vols = {b["batch_no"]: b["volume_ids"] for b in d["batches"]}
    b1_vol, b2_vol = batch_vols[1][0], batch_vols[2][0]
    print(f"批次 1 卷={batch_vols[1]}；批次 2 卷={batch_vols[2]}")

    _, cf1 = call(base, "POST", f"/drills/{did}/batches/1/confirm-release")
    check(cf1["released"] is True and cf1["gate_after"] == "closed", "批次 1 干净放行关闸")

    s, body = start_proc(base, did, b1_vol, "cwd")
    check(s == 409, "批次 1 的卷拒绝新占用")

    s, body = start_proc(base, did, b2_vol, "cwd", label="out-of-batch-holder")
    check(s == 201, "批外（批次 2）卷照常接受占用请求", str(body))
    pid = body["pid"]

    _, cf2_blocked = call(base, "POST", f"/drills/{did}/batches/2/confirm-release")
    check(cf2_blocked["released"] is False and
          any(o["pid"] == pid for o in cf2_blocked["occupations"]),
          "批次 2 因自身占用而不放行，且证据指向该 PID")

    _, detail = call(base, "GET", f"/drills/{did}")
    check(detail["gates"]["1"] == "closed" and detail["gates"]["2"] == "open",
          "两个批次闸门状态互不影响")

    stop_proc(base, did, pid)
    time.sleep(0.3)
    _, cf2 = call(base, "POST", f"/drills/{did}/batches/2/confirm-release")
    check(cf2["released"] is True, "释放后批次 2 也可放行")


# --------------------------------------------------------------------------- #
# 场景 3：并发放行 / 并发占用竞态
# --------------------------------------------------------------------------- #
def scenario_concurrency(base: str) -> None:
    section("场景 3：并发——confirm 与 start 同时发起，校验线性化不变量")
    d = create_drill(base, PREFIX_PAYLOAD)
    did = d["drill_id"]
    vids = [v["volume_id"] for v in d["volumes"]]
    barrier = threading.Barrier(9)

    def confirm(_i: int):
        barrier.wait()
        status, body = call(base, "POST", f"/drills/{did}/batches/1/confirm-release")
        return status, body

    def start(i: int):
        barrier.wait()
        status, body = start_proc(base, did, vids[i % 2], "cwd", label=f"race-{i}")
        return status, body

    with ThreadPoolExecutor(max_workers=9) as pool:
        confirms = [pool.submit(confirm, i) for i in range(3)]
        starts = [pool.submit(start, i) for i in range(6)]
        confirm_results = [f.result() for f in confirms]
        start_results = [f.result() for f in starts]

    released_any = False
    for status, cf in confirm_results:
        check(status == 200, "并发 confirm 返回 200")
        if cf["released"]:
            released_any = True
            check(cf["evidence_status"] == "ok" and cf["occupations"] == []
                  and cf["gate_after"] == "closed",
                  "放行结论自洽：无证据异常、无占用、闸门已关")
        else:
            check(cf["occupation_count"] > 0 or cf["evidence_status"] != "ok"
                  and cf["gate_after"] == "open",
                  "受阻结论自洽：存在占用或证据问题且闸门保持开放")

    pids: list[int] = []
    for status, body in start_results:
        check(status in (201, 409), f"并发 start 结局合法（201/409），实际 {status}")
        if status == 201:
            pids.append(body["pid"])
        else:
            check("新占用入口已关闭" in body.get("detail", ""), "409 均为关闸拒绝")

    _, detail = call(base, "GET", f"/drills/{did}")
    check(detail["gates"]["1"] == ("closed" if released_any else "open"),
          "最终闸门状态与是否出现过放行一致")

    # 清理并发拉起的进程，再做一次最终确认，证明系统收敛到可卸。
    for pid in pids:
        stop_proc(base, did, pid)
    time.sleep(0.4)
    _, final_cf = call(base, "POST", f"/drills/{did}/batches/1/confirm-release")
    check(final_cf["released"] is True, "并发活动全部结束后最终确认可卸")

    print(f"  并发轮次：3 confirm + 6 start 同时放行；成功拉起 {len(pids)} 个进程，"
          f"出现放行结论 {sum(1 for _, c in confirm_results if c['released'])} 次")


def cleanup(base: str, keep: bool) -> None:
    if keep:
        print(f"\n--keep：保留演练 {CREATED}，可在 /docs 或容器内查看目录")
        return
    for did in CREATED:
        status, body = call(base, "DELETE", f"/drills/{did}")
        print(f"清理演练 {did}: HTTP {status} stopped={body.get('stopped_processes')}")


def main() -> int:
    parser = argparse.ArgumentParser(description="卷卸下演练端到端实测")
    parser.add_argument("--base", default="http://127.0.0.1:8000", help="服务基址")
    parser.add_argument("--keep", action="store_true", help="结束后保留演练与卷目录")
    args = parser.parse_args()

    wait_health(args.base)
    try:
        scenario_blocked_and_release(args.base)
        scenario_other_batches(args.base)
        scenario_concurrency(args.base)
    finally:
        cleanup(args.base, args.keep)

    section(f"实测结果：{PASS} 项通过，{FAIL} 项失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
