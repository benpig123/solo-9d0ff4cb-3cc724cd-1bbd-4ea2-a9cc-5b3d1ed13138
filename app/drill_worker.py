"""演练占用进程（由演练 API 在容器内拉起的子进程入口）。

两种占用方式与值班场景一一对应：

- ``--mode cwd``：父进程把工作目录直接设为卷目录（或本进程再 chdir 一次），
  进程长期存活，``/proc/<pid>/cwd`` 指向卷内目录 —— 模拟“进程把工作目录留在卷内”。
- ``--mode open-delete``：在卷目录内创建文件、打开并持有 fd，随后 ``unlink``
  文件名。文件目录项消失但 fd 仍打开，``/proc/<pid>/fd/<n>`` 的 readlink 会出现
  ``<卷内文件> (deleted)`` —— 模拟“打开卷内文件后删除文件”，删了仍算占用。

进程收到 SIGTERM 即退出（stop 接口先发 SIGTERM，超时再 SIGKILL）。
"""

from __future__ import annotations

import argparse
import os
import time


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="卷卸下演练占用进程")
    parser.add_argument(
        "--mode",
        choices=("cwd", "open-delete"),
        default="cwd",
        help="cwd=工作目录留在卷内；open-delete=打开卷内文件后删除文件名并持有 fd",
    )
    parser.add_argument("--dir", dest="directory", default=None, help="模拟卷的容器内目录")
    parser.add_argument(
        "--file", dest="file_name", default="occupant.dat", help="open-delete 模式使用的卷内文件名"
    )
    return parser.parse_args()


def main() -> None:
    args = _parse_args()

    if args.mode == "open-delete":
        if not args.directory:
            raise SystemExit("open-delete 模式必须通过 --dir 指定卷目录")
        os.makedirs(args.directory, exist_ok=True)
        path = os.path.join(args.directory, args.file_name)
        # 打开后立即删除目录项；fd 保持打开直到进程结束。
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o644)
        os.write(fd, b"volume-drill occupant; file name removed but fd held\n")
        os.fsync(fd)
        os.unlink(path)
        print(
            f"DRILL_READY pid={os.getpid()} mode=open-delete fd={fd} "
            f"path={path} deleted=true",
            flush=True,
        )
        # 局部变量 fd 在整个等待循环期间保持引用，文件不会被真正释放。
        while True:
            time.sleep(3600)

    # cwd 模式：父进程已用 cwd=卷目录 拉起；这里再显式 chdir 兜底并上报证据。
    if args.directory:
        os.chdir(args.directory)
    print(
        f"DRILL_READY pid={os.getpid()} mode=cwd cwd={os.getcwd()}",
        flush=True,
    )
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
