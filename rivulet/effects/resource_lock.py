"""资源锁：同一资源键（键鼠 / 目标文件）互斥，防止两任务争用。

C01：桌面资源锁的作用域覆盖同一桌面，进程内所有 workspace / 入口共享
``desktop_lock("desktop")``，不能按不同 workspace 隔离。
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Dict, Iterable, List


class ResourceLock:
    def __init__(self):
        self._lock = threading.RLock()
        self._owners: Dict[str, str] = {}
        self._cv = threading.Condition(self._lock)

    def acquire(self, keys: Iterable[str], owner: str, timeout: float = 5.0,
                cancel_token=None) -> bool:
        ordered = sorted(set(keys))
        with self._cv:
            def _predicate():
                if cancel_token is not None and cancel_token.cancelled:
                    from rivulet.effects.cancel import EffectCancelled
                    raise EffectCancelled("资源锁等待期间已取消")
                return all(self._owners.get(k) in (None, owner) for k in ordered)
            if not self._cv.wait_for(_predicate, timeout=timeout):
                return False
            for k in ordered:
                self._owners[k] = owner
            return True

    def release(self, keys: Iterable[str], owner: str) -> None:
        with self._cv:
            for k in sorted(set(keys)):
                if self._owners.get(k) == owner:
                    self._owners.pop(k, None)
            self._cv.notify_all()

    @contextmanager
    def guard(self, keys: Iterable[str], owner: str, timeout: float = 5.0,
              cancel_token=None):
        ordered = list(sorted(set(keys)))
        if not self.acquire(ordered, owner, timeout, cancel_token=cancel_token):
            raise TimeoutError(f"资源争用超时: {ordered} (owner={owner})")
        try:
            yield
        finally:
            self.release(ordered, owner)

    def owners(self) -> Dict[str, str]:
        with self._lock:
            return dict(self._owners)


_DESKTOP_LOCKS: Dict[str, ResourceLock] = {}
_DESKTOP_LOCKS_GUARD = threading.Lock()


def desktop_lock(scope: str = "desktop") -> ResourceLock:
    """返回桌面级共享资源锁（进程内单例，覆盖同一桌面所有 workspace）。"""
    with _DESKTOP_LOCKS_GUARD:
        lk = _DESKTOP_LOCKS.get(scope)
        if lk is None:
            lk = ResourceLock()
            _DESKTOP_LOCKS[scope] = lk
        return lk
