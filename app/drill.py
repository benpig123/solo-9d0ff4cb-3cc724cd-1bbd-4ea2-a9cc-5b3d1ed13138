"""卷卸下演练核心：容器内目录模拟卷、Linux /proc 占用取证、批次放行闸门。

设计要点（与工单逐条对应）：

1. ``POST /drills`` 复用与 ``/plan`` 完全相同的 :class:`PlanRequest`，
   先跑规划引擎得到批次，再为每个 volume_id 在演练根目录下建一个目录模拟卷；
   目录名默认就是 volume_id，因此 ``vol-a`` 与 ``vol-a2`` 这类前缀相同的卷
   可以自然构造，且取证按**路径分量前缀**匹配，不会互相误算。
2. 占用证据只认真实 ``/proc``：遍历 ``/proc/<pid>/cwd`` 与
   ``/proc/<pid>/fd/*`` 的 readlink。工作目录在卷内记 ``cwd-in-volume``；
   打开的卷内文件记 ``open-file``；文件名已删除但 fd 仍打开（readlink 带
   `` (deleted)`` 后缀）记 ``open-deleted-file``，照样算占用。
3. 证据状态三态：``ok``（/proc 可扫、相关链接可读）、``partial``（个别进程
   证据读不到，存在盲区）、``unavailable``（/proc 本身无法读取）。
   确认放行要求 ``ok`` 且零占用；否则整批不放行，批次闸门保持 ``open``，
   卷仍可接受新的占用请求。
4. “扫描 → 判定 → 关闸”在门店全局锁内一次完成；占用请求的“查闸 → 拉起
   进程 → 取证确认”也在同一把锁内。因此确认期间经 API 新加入的占用要么被
   本次扫描看到（不放行），要么在关闸后被 409 拒绝；其他批次的闸门互不影响，
   批外卷照常接受占用。

该模块不依赖 FastAPI，扫描器的 ``proc_root`` 可注入，便于用伪造 /proc 树做
确定性单测。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import PlanRequest

PROC_ROOT = Path("/proc")
DRILL_ROOT = Path(os.environ.get("VOLUME_DRILL_ROOT", "/tmp/volume-drill"))
WORKER_MODULE = "app.drill_worker"

EVIDENCE_OK = "ok"
EVIDENCE_PARTIAL = "partial"
EVIDENCE_UNAVAILABLE = "unavailable"

GATE_OPEN = "open"
GATE_CLOSED = "closed"

REASON_CWD = "cwd-in-volume"
REASON_OPEN_FILE = "open-file"
REASON_OPEN_DELETED = "open-deleted-file"

_DELETED_SUFFIX = " (deleted)"
_SAFE_DIR_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,200}$")
_READY_TIMEOUT_SECONDS = 5.0


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_drill_id() -> str:
    return f"DRILL-{uuid.uuid4().hex[:12].upper()}"


def safe_dir_name(volume_id: str, index: int) -> str:
    """把 volume_id 映射为单一目录分量；不安全的 ID 退化为 ``vol-<index>``。

    正常卷 ID（如 ``vol-a0``、``vol-data-x``）原样使用，保证“目录名前缀相同
    的卷”这一演练条件可直接用真实 volume_id 构造。
    """

    if _SAFE_DIR_NAME.fullmatch(volume_id) and volume_id not in (".", ".."):
        return volume_id
    return f"vol-{index:02d}"


# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class VolumeDir:
    volume_id: str
    dir_name: str
    path: Path
    pod_name: str
    batch_no: int | None


@dataclass
class Occupation:
    pid: int
    volume_id: str
    reason: str
    path: str
    process: str | None
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "volume_id": self.volume_id,
            "reason": self.reason,
            "reason_text": REASON_TEXT[self.reason],
            "path": self.path,
            "process": self.process,
            "detail": self.detail,
        }


REASON_TEXT = {
    REASON_CWD: "进程工作目录位于卷目录内",
    REASON_OPEN_FILE: "进程持有卷内打开的文件句柄",
    REASON_OPEN_DELETED: "卷内文件已被删除，但进程仍持有打开的文件句柄（删除未释放）",
}


@dataclass
class VolumeScan:
    volume_id: str
    dir: str
    occupied: bool
    occupations: list[Occupation] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "volume_id": self.volume_id,
            "dir": self.dir,
            "occupied": self.occupied,
            "occupation_count": len(self.occupations),
            "occupations": [o.to_dict() for o in self.occupations],
        }


@dataclass
class ScanResult:
    evidence_status: str
    volumes: list[VolumeScan]
    occupations: list[Occupation]
    errors: list[str]
    scanned_pids: int

    @property
    def release_allowed(self) -> bool:
        return self.evidence_status == EVIDENCE_OK and not self.occupations

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_status": self.evidence_status,
            "release_allowed": self.release_allowed,
            "scanned_pids": self.scanned_pids,
            "errors": self.errors,
            "volumes": [v.to_dict() for v in self.volumes],
            "occupations": [o.to_dict() for o in self.occupations],
        }


@dataclass
class TrackedProcess:
    pid: int
    volume_id: str
    mode: str
    label: str | None
    proc: subprocess.Popen
    log_path: Path
    started_at: str
    status: str = "running"
    ended_at: str | None = None
    stop_detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "volume_id": self.volume_id,
            "mode": self.mode,
            "label": self.label,
            "status": self.status,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "log_path": str(self.log_path),
            "stop_detail": self.stop_detail,
        }


@dataclass
class Drill:
    drill_id: str
    created_at: str
    root: Path
    request: PlanRequest
    plan: dict[str, Any]
    volumes: dict[str, VolumeDir]
    batch_volumes: dict[int, list[str]]
    volume_batch: dict[str, int]
    gates: dict[int, str]
    batch_status: dict[int, str]
    confirmations: dict[int, list[dict[str, Any]]]
    processes: dict[int, TrackedProcess]


# --------------------------------------------------------------------------- #
# /proc 取证
# --------------------------------------------------------------------------- #
def _readlink(path: Path) -> str | None:
    try:
        return os.readlink(path)
    except OSError:
        return None


def _read_comm(pid_dir: Path) -> str | None:
    try:
        return (pid_dir / "comm").read_text(encoding="utf-8", errors="replace").strip() or None
    except OSError:
        return None


def _path_components(path_str: str) -> tuple[str, ...]:
    """把 readlink 目标规范化为路径分量元组（去掉 `` (deleted)`` 由调用方处理）。"""

    try:
        return Path(path_str).parts
    except Exception:  # pragma: no cover - 极端路径
        return ()


def _component_prefix_match(target: str, root: str) -> bool:
    """目标路径是否等于根目录或位于根目录之下（按路径分量，而非字符串前缀）。

    这是“前缀相同的卷分别计算”的关键：``/v/vol-a2/x`` 的分量前缀是
    ``('/','v','vol-a2')``，不会匹配根 ``/v/vol-a`` 的分量前缀。
    """

    t_parts = _path_components(target)
    r_parts = _path_components(root)
    if not r_parts or not t_parts:
        return False
    return t_parts[: len(r_parts)] == r_parts


def _candidate_forms(path_str: str) -> list[str]:
    """readlink 目标的多种规范化形式，兼容 /tmp 等符号链接路径差异。"""

    forms = [path_str, os.path.normpath(path_str)]
    try:
        forms.append(os.path.realpath(path_str))
    except OSError:
        pass
    # 去重并保序。
    seen: set[str] = set()
    out: list[str] = []
    for form in forms:
        if form and form not in seen:
            seen.add(form)
            out.append(form)
    return out


def _match_volume(
    link_target: str, index: list[tuple[VolumeDir, list[str]]]
) -> tuple[VolumeDir, bool] | None:
    """把一个 /proc readlink 目标匹配到某个受监控卷。

    返回 (卷目录, 是否为已删除文件句柄)；匹配按分量前缀且在多个规范化形式上尝试。
    """

    deleted = link_target.endswith(_DELETED_SUFFIX)
    raw = link_target[: -len(_DELETED_SUFFIX)] if deleted else link_target
    target_forms = _candidate_forms(raw)

    for volume, root_forms in index:
        for target in target_forms:
            for root in root_forms:
                if _component_prefix_match(target, root):
                    return volume, deleted
    return None


def _root_forms(volume: VolumeDir) -> list[str]:
    forms = [str(volume.path), os.path.normpath(str(volume.path))]
    try:
        forms.append(os.path.realpath(volume.path))
        forms.append(str(volume.path.resolve(strict=False)))
    except OSError:
        pass
    seen: set[str] = set()
    out: list[str] = []
    for form in forms:
        if form and form not in seen:
            seen.add(form)
            out.append(form)
    return out


def scan_volumes(
    volumes: list[VolumeDir], proc_root: Path = PROC_ROOT
) -> ScanResult:
    """扫描 ``proc_root`` 下全部进程的 cwd 与 fd，返回与给定卷相关的占用证据。

    ``volumes`` 为本次检查范围（某一批的卷或整个演练的全部卷）。扫描本身只读
    /proc，不依赖演练 store，便于注入伪造 proc_root 做测试。
    """

    index = [(v, _root_forms(v)) for v in volumes]
    scans = {v.volume_id: VolumeScan(volume_id=v.volume_id, dir=str(v.path), occupied=False)
             for v in volumes}
    occupations: list[Occupation] = []
    errors: list[str] = []
    scanned_pids = 0

    try:
        entries = os.listdir(proc_root)
    except OSError as exc:
        # /proc 都读不了：无法取得任何证据，按“取不到证据”整批不放行。
        return ScanResult(
            evidence_status=EVIDENCE_UNAVAILABLE,
            volumes=list(scans.values()),
            occupations=[],
            errors=[f"无法读取进程目录 {proc_root}: {exc}"],
            scanned_pids=0,
        )

    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        scanned_pids += 1
        pid_dir = proc_root / entry
        comm = _read_comm(pid_dir)

        cwd_target = _readlink(pid_dir / "cwd")
        if cwd_target is not None:
            matched = _match_volume(cwd_target, index)
            if matched is not None:
                volume, _deleted = matched
                occ = Occupation(
                    pid=pid,
                    volume_id=volume.volume_id,
                    reason=REASON_CWD,
                    path=cwd_target,
                    process=comm,
                    detail=(
                        f"进程 {pid}（{comm or '未知进程'}）的工作目录为 "
                        f"{cwd_target}，位于卷目录 {volume.path} 内"
                    ),
                )
                occupations.append(occ)
                scans[volume.volume_id].occupations.append(occ)
                scans[volume.volume_id].occupied = True
        elif (pid_dir / "cwd").exists():
            # cwd 链接存在但 readlink 失败（权限/进程态），构成证据盲区。
            errors.append(f"进程 {pid} 的 cwd 链接无法读取")

        fd_dir = pid_dir / "fd"
        try:
            fd_entries = os.listdir(fd_dir)
        except OSError as exc:
            errors.append(f"进程 {pid} 的 fd 目录 {fd_dir} 无法读取: {exc}")
            continue

        for fd_entry in fd_entries:
            link_target = _readlink(fd_dir / fd_entry)
            if link_target is None:
                continue
            matched = _match_volume(link_target, index)
            if matched is None:
                continue
            volume, deleted = matched
            reason = REASON_OPEN_DELETED if deleted else REASON_OPEN_FILE
            if deleted:
                detail = (
                    f"进程 {pid}（{comm or '未知进程'}）仍持有卷 {volume.volume_id} 内文件的打开句柄，"
                    f"但该文件已被删除：{link_target}；文件名已移除而 fd 未关闭，仍算占用"
                )
            else:
                detail = (
                    f"进程 {pid}（{comm or '未知进程'}）持有卷 {volume.volume_id} 内打开的"
                    f"文件句柄：{link_target}"
                )
            occ = Occupation(
                pid=pid,
                volume_id=volume.volume_id,
                reason=reason,
                path=link_target,
                process=comm,
                detail=detail,
            )
            occupations.append(occ)
            scans[volume.volume_id].occupations.append(occ)
            scans[volume.volume_id].occupied = True

    status = EVIDENCE_OK if not errors else EVIDENCE_PARTIAL
    return ScanResult(
        evidence_status=status,
        volumes=[scans[v.volume_id] for v in volumes],
        occupations=occupations,
        errors=errors,
        scanned_pids=scanned_pids,
    )


# --------------------------------------------------------------------------- #
# 演练门店（进程注册表 + 批次闸门，线程安全）
# --------------------------------------------------------------------------- #
class DrillStore:
    """内存态演练仓库。单 uvicorn 进程内用一把可重入锁保证放行/占用竞态线性化。"""

    def __init__(self, root: Path | str = DRILL_ROOT) -> None:
        self.root = Path(root)
        self._drills: dict[str, Drill] = {}
        self._lock = threading.RLock()

    # ---------------- 演练生命周期 ---------------- #
    def create_drill(self, req: PlanRequest, plan: dict[str, Any]) -> Drill:
        with self._lock:
            drill_id = new_drill_id()
            root = self.root / drill_id
            (root / "logs").mkdir(parents=True, exist_ok=True)

            batch_volumes: dict[int, list[str]] = {}
            volume_batch: dict[str, int] = {}
            for batch in plan.get("batches", []):
                batch_no = int(batch["batch_no"])
                vids = [step["volume_id"] for step in batch.get("step_1_stop_and_detach", [])]
                batch_volumes[batch_no] = vids
                for vid in vids:
                    volume_batch[vid] = batch_no

            volumes: dict[str, VolumeDir] = {}
            for index, pod in enumerate(req.pods):
                dir_name = safe_dir_name(pod.volume_id, index)
                vpath = root / dir_name
                vpath.mkdir(parents=True, exist_ok=True)
                volumes[pod.volume_id] = VolumeDir(
                    volume_id=pod.volume_id,
                    dir_name=dir_name,
                    path=vpath,
                    pod_name=pod.name,
                    batch_no=volume_batch.get(pod.volume_id),
                )

            drill = Drill(
                drill_id=drill_id,
                created_at=now_iso(),
                root=root,
                request=req,
                plan=plan,
                volumes=volumes,
                batch_volumes=batch_volumes,
                volume_batch=volume_batch,
                gates={no: GATE_OPEN for no in batch_volumes},
                batch_status={no: GATE_OPEN for no in batch_volumes},
                confirmations={no: [] for no in batch_volumes},
                processes={},
            )
            self._drills[drill_id] = drill
            return drill

    def get(self, drill_id: str) -> Drill | None:
        with self._lock:
            return self._drills.get(drill_id)

    def require(self, drill_id: str) -> Drill:
        drill = self.get(drill_id)
        if drill is None:
            raise KeyError(drill_id)
        return drill

    def list_summaries(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._summary_locked(d) for d in self._drills.values()]

    @staticmethod
    def _summary_locked(drill: Drill) -> dict[str, Any]:
        return {
            "drill_id": drill.drill_id,
            "created_at": drill.created_at,
            "root_dir": str(drill.root),
            "plan_solvable": bool(drill.plan.get("solvable")),
            "total_batches": len(drill.batch_volumes),
            "total_volumes": len(drill.volumes),
            "gates": dict(drill.gates),
            "batch_status": dict(drill.batch_status),
            "running_processes": sum(
                1 for p in drill.processes.values() if p.status == "running"
            ),
        }

    def describe(self, drill: Drill) -> dict[str, Any]:
        """整演练状态快照；在锁内构造，避免与并发 start/stop/confirm 竞争字典。"""

        with self._lock:
            return {
                "drill_id": drill.drill_id,
                "created_at": drill.created_at,
                "root_dir": str(drill.root),
                "plan_solvable": bool(drill.plan.get("solvable")),
                "volumes": [
                    {
                        "volume_id": v.volume_id,
                        "pod": v.pod_name,
                        "batch_no": v.batch_no,
                        "dir_name": v.dir_name,
                        "path": str(v.path),
                    }
                    for v in drill.volumes.values()
                ],
                "batches": [
                    {
                        "batch_no": no,
                        "volume_ids": drill.batch_volumes[no],
                        "gate": drill.gates[no],
                        "status": drill.batch_status[no],
                        "last_confirmation": (
                            drill.confirmations[no][-1] if drill.confirmations.get(no) else None
                        ),
                    }
                    for no in sorted(drill.batch_volumes)
                ],
                "gates": {str(no): gate for no, gate in drill.gates.items()},
                "batch_status": {str(no): s for no, s in drill.batch_status.items()},
                "processes": [
                    p.to_dict() for p in sorted(drill.processes.values(), key=lambda p: p.pid)
                ],
                "confirmation_history": {
                    str(no): verdicts for no, verdicts in drill.confirmations.items()
                },
            }

    def process_list(self, drill: Drill) -> list[dict[str, Any]]:
        with self._lock:
            return [
                p.to_dict() for p in sorted(drill.processes.values(), key=lambda p: p.pid)
            ]

    def delete_drill(self, drill_id: str) -> dict[str, Any]:
        with self._lock:
            drill = self._drills.pop(drill_id, None)
            if drill is None:
                raise KeyError(drill_id)
            stopped = self._stop_all_locked(drill)
            shutil.rmtree(drill.root, ignore_errors=True)
            return {"drill_id": drill_id, "stopped_processes": stopped, "removed_dir": str(drill.root)}

    def shutdown_all(self) -> None:
        """应用关闭时回收所有演练进程，避免孤儿 sleep 进程。"""

        with self._lock:
            for drill in list(self._drills.values()):
                self._stop_all_locked(drill)

    def reset(self) -> None:
        """测试辅助：停止全部进程并清空仓库（目录交由 tmp_path 回收）。"""

        with self._lock:
            for drill in list(self._drills.values()):
                self._stop_all_locked(drill)
            self._drills.clear()

    # ---------------- 占用进程 ---------------- #
    def start_process(
        self,
        drill: Drill,
        volume_id: str,
        mode: str,
        label: str | None = None,
        file_name: str | None = None,
    ) -> TrackedProcess:
        with self._lock:
            volume = drill.volumes.get(volume_id)
            if volume is None:
                raise KeyError(f"卷 {volume_id} 不属于演练 {drill.drill_id}")

            batch_no = drill.volume_batch.get(volume_id)
            if batch_no is not None and drill.gates.get(batch_no) == GATE_CLOSED:
                raise GateClosedError(
                    f"批次 {batch_no} 已整批确认可卸，卷 {volume_id} 的新占用入口已关闭"
                )

            worker_args = ["-m", WORKER_MODULE, "--mode", mode]
            if mode == "cwd":
                # 子进程的工作目录直接落在卷目录内；worker 内再 chdir 兜底。
                spawn_cwd = str(volume.path)
                worker_args += ["--dir", str(volume.path)]
            else:
                spawn_cwd = str(Path(__file__).resolve().parent.parent)
                name = file_name or f"occ-{uuid.uuid4().hex[:8]}.dat"
                worker_args += ["--dir", str(volume.path), "--file", name]

            env = os.environ.copy()
            project_root = str(Path(__file__).resolve().parent.parent)
            env["PYTHONPATH"] = project_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
            log_path = drill.root / "logs" / f"worker-{uuid.uuid4().hex[:8]}.log"
            log_handle = open(log_path, "wb")  # noqa: SIM115 - 父进程关闭自己的副本
            try:
                proc = subprocess.Popen(
                    [sys.executable, *worker_args],
                    cwd=spawn_cwd,
                    env=env,
                    stdout=log_handle,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            finally:
                log_handle.close()

            record = TrackedProcess(
                pid=proc.pid,
                volume_id=volume_id,
                mode=mode,
                label=label,
                proc=proc,
                log_path=log_path,
                started_at=now_iso(),
            )
            drill.processes[proc.pid] = record

            # 端到端握手：等到 /proc 证据里确实出现这个 pid 对该卷的占用，
            # 避免接口返回时进程尚未完成 chdir/open。
            if not self._wait_for_pid_occupation(drill, volume, proc.pid):
                self._terminate_record_locked(record)
                tail = self._log_tail(log_path)
                raise ProcessStartError(
                    f"演练进程 {proc.pid} 启动后未在 {_READY_TIMEOUT_SECONDS:.0f}s 内形成卷占用证据；"
                    f"日志末尾：{tail}"
                )
            return record

    @staticmethod
    def _wait_for_pid_occupation(
        drill: Drill, volume: VolumeDir, pid: int, timeout: float = _READY_TIMEOUT_SECONDS
    ) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if drill.processes.get(pid) is not None and drill.processes[pid].proc.poll() is not None:
                return False
            scan = scan_volumes([volume])
            if any(o.pid == pid for o in scan.occupations):
                return True
            time.sleep(0.05)
        return False

    def stop_process(self, drill: Drill, pid: int) -> TrackedProcess:
        with self._lock:
            record = drill.processes.get(pid)
            if record is None:
                raise KeyError(str(pid))
            self._terminate_record_locked(record)
            return record

    @staticmethod
    def _terminate_record_locked(record: TrackedProcess) -> None:
        proc = record.proc
        if proc.poll() is None:
            proc.terminate()  # SIGTERM
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()  # SIGKILL
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:  # pragma: no cover
                    pass
        record.status = "stopped" if record.proc.returncode in (-15, -9, 0) else "exited"
        if record.ended_at is None:
            record.ended_at = now_iso()
        record.stop_detail = f"returncode={record.proc.returncode}"

    def _stop_all_locked(self, drill: Drill) -> int:
        count = 0
        for record in drill.processes.values():
            if record.status == "running" or record.proc.poll() is None:
                self._terminate_record_locked(record)
                count += 1
        return count

    @staticmethod
    def _log_tail(log_path: Path, max_chars: int = 800) -> str:
        try:
            text = log_path.read_text(encoding="utf-8", errors="replace")
            return text[-max_chars:] or "(空日志)"
        except OSError:
            return "(日志不可读)"

    # ---------------- 占用查询与放行确认 ---------------- #
    def occupancy(
        self, drill: Drill, batch_no: int | None = None, proc_root: Path = PROC_ROOT
    ) -> ScanResult:
        with self._lock:
            volumes = self._scoped_volumes(drill, batch_no)
            return scan_volumes(volumes, proc_root)

    def confirm_batch(
        self, drill: Drill, batch_no: int, proc_root: Path = PROC_ROOT
    ) -> dict[str, Any]:
        """扫描本批卷并原子地“判定 + 关闸”。

        持有门店锁完成整个 scan→decide→gate 切换，与 :meth:`start_process`
        互斥，保证确认窗口内经 API 新拉起的占用不会漏判、关闸后的新占用必被拒。
        """

        with self._lock:
            if batch_no not in drill.batch_volumes:
                raise KeyError(str(batch_no))
            volumes = self._scoped_volumes(drill, batch_no)
            scan = scan_volumes(volumes, proc_root)

            released = scan.release_allowed
            verdict: dict[str, Any] = {
                "batch_no": batch_no,
                "checked_at": now_iso(),
                "released": released,
                "gate_before": drill.gates[batch_no],
                "evidence_status": scan.evidence_status,
                "scanned_pids": scan.scanned_pids,
                "occupied_volume_count": sum(1 for v in scan.volumes if v.occupied),
                "occupation_count": len(scan.occupations),
                "occupations": [o.to_dict() for o in scan.occupations],
                "evidence_errors": scan.errors,
                "volumes": [v.to_dict() for v in scan.volumes],
            }
            drill.confirmations.setdefault(batch_no, []).append(verdict)

            if released:
                # 整批确认可卸的同时关闭这批卷的新占用入口。
                drill.gates[batch_no] = GATE_CLOSED
                drill.batch_status[batch_no] = GATE_CLOSED
            else:
                # 有占用或证据不足：整批不放行，闸门保持开放，卷仍可接受占用。
                drill.gates[batch_no] = GATE_OPEN
                drill.batch_status[batch_no] = "blocked"
            verdict["gate_after"] = drill.gates[batch_no]
            return verdict

    @staticmethod
    def _scoped_volumes(drill: Drill, batch_no: int | None) -> list[VolumeDir]:
        if batch_no is None:
            return list(drill.volumes.values())
        if batch_no not in drill.batch_volumes:
            raise KeyError(str(batch_no))
        return [drill.volumes[vid] for vid in drill.batch_volumes[batch_no]]


class GateClosedError(RuntimeError):
    """批次已放行关闸后，仍尝试向该批卷发起新占用。"""


class ProcessStartError(RuntimeError):
    """演练进程拉起或占用取证握手失败。"""


# 进程级单例；测试可 monkeypatch ``app.drill.store`` 替换为 tmp 根目录实例。
store = DrillStore()
