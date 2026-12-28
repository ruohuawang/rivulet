"""生命周期状态机：STOPPED → STARTING → RUNNING → STOPPING → STOPPED，异常进入 FAILED。

- start/stop 并发串行化（同一把锁），重复启停幂等；
- 失败时清理已获得的资源（回滚已启动的组件逆序 stop）；
- 每个组件绑定 owner/scope，stop 时按逆序释放。
"""
from __future__ import annotations

import threading
from typing import Callable, List, Tuple

STOPPED = "STOPPED"
STARTING = "STARTING"
RUNNING = "RUNNING"
STOPPING = "STOPPING"
FAILED = "FAILED"


class LifecycleError(RuntimeError):
    pass


class Lifecycle:
    """管理一组 (name, start_fn, stop_fn) 组件的启停顺序与失败清理。"""

    def __init__(self, name: str = "lifecycle"):
        self.name = name
        self._lock = threading.RLock()
        self._state = STOPPED
        self._components: List[Tuple[str, Callable[[], object], Callable[[], None]]] = []
        self._started: List[Tuple[str, Callable[[], None]]] = []
        self.error: str = ""

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    def add(self, name: str, start: Callable[[], object], stop: Callable[[], None]) -> None:
        with self._lock:
            if any(c[0] == name for c in self._components):
                raise LifecycleError(f"重复组件: {name}")
            self._components.append((name, start, stop))

    def start(self) -> None:
        with self._lock:
            if self._state == RUNNING:
                return
            if self._state in (STARTING, STOPPING):
                raise LifecycleError(f"并发启停冲突: {self._state}")
            self._state = STARTING
            self.error = ""
            self._started = []
            try:
                for name, start_fn, stop_fn in self._components:
                    start_fn()
                    self._started.append((name, stop_fn))
            except Exception as e:
                self.error = f"{type(e).__name__}: {e}"
                self._rollback()
                self._state = FAILED
                raise
            self._state = RUNNING

    def stop(self) -> None:
        with self._lock:
            if self._state in (STOPPED, FAILED):
                self._state = STOPPED
                return
            if self._state == STOPPING:
                return
            self._state = STOPPING
            self._rollback()
            self._state = STOPPED

    def _rollback(self) -> None:
        """逆序释放已启动资源；单个 stop 异常不阻断其余清理。"""
        while self._started:
            name, stop_fn = self._started.pop()
            try:
                stop_fn()
            except Exception:
                pass
