"""跨进程工作区执行租约（C01）：同一工作区只允许唯一 daemon 持有执行权。

使用操作系统文件锁实现，进程退出/崩溃由 OS 自动释放：
- Windows: ``msvcrt.locking(LK_NBLCK)``
- POSIX:   ``fcntl.flock(LOCK_EX | LOCK_NB)``

锁文件位于工作区根目录 ``.rivulet-daemon.lock``。第二个进程尝试独占
租约时立即失败并抛出 :class:`WorkspaceLeaseBusy`，调用方应明确拒绝启动
执行入口（或后续通过 IPC 访问唯一 daemon），不得并发驱动同一工作区。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional


class WorkspaceLeaseBusy(RuntimeError):
    """另一进程已持有该工作区执行租约。"""


class WorkspaceFileLock:
    """非阻塞跨进程文件锁；同一进程内可重入（由上层引用计数保证）。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._fh = None

    @property
    def acquired(self) -> bool:
        return self._fh is not None

    def try_acquire(self) -> bool:
        if self._fh is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+b")
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._fh = fh
            return True
        except OSError:
            try:
                fh.close()
            except Exception:
                pass
            return False

    def release(self) -> None:
        fh = self._fh
        if fh is None:
            return
        self._fh = None
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            fh.close()
        except Exception:
            pass


def workspace_lease_path(workspace: str | Path) -> Path:
    return Path(workspace).resolve() / ".rivulet-daemon.lock"


def desktop_session_lease_path() -> Path:
    """桌面会话级跨进程互斥锁文件（D02-D）。

    同一桌面即使允许多个逻辑 workspace，也只能有一个进程持有真实执行权；
    锁位于用户级目录，跨 workspace / 跨进程共享，由 OS 自动回收。
    """
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_STATE_HOME") or str(Path.home())
    return Path(base) / "rivulet" / ".rivulet-desktop-session.lock"
