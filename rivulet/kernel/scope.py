"""作用域资源管理：每个注册/订阅/定时器/后台任务绑定 owner/scope，逆序释放。"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Callable, List, Optional


class Scope:
    """一个作用域内登记可释放资源，close() 逆序释放且幂等。"""

    def __init__(self, name: str = "scope", owner: str = ""):
        self.name = name
        self.owner = owner
        self._lock = threading.RLock()
        self._releasers: List[Tuple[str, Callable[[], None]]] = []
        self._closed = False

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def add(self, resource: str, release: Callable[[], None]) -> Callable[[], None]:
        """登记资源；返回幂等的单项释放函数。"""
        with self._lock:
            if self._closed:
                release()  # 作用域已关闭：立即释放，避免泄漏
                return lambda: None
            self._releasers.append((resource, release))

        def _release_one():
            with self._lock:
                if (resource, release) in self._releasers:
                    self._releasers.remove((resource, release))
                    try:
                        release()
                    except Exception:
                        pass
        return _release_one

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            releasers = list(reversed(self._releasers))
            self._releasers.clear()
        for _, fn in releasers:
            try:
                fn()
            except Exception:
                pass


class ScopeManager:
    """按 owner/scope 名称管理嵌套作用域。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._scopes: dict = {}

    def create(self, name: str, owner: str = "") -> Scope:
        with self._lock:
            s = Scope(name, owner)
            self._scopes[name] = s
            return s

    def get(self, name: str) -> Optional[Scope]:
        with self._lock:
            return self._scopes.get(name)

    def close(self, name: str) -> None:
        with self._lock:
            s = self._scopes.pop(name, None)
        if s is not None:
            s.close()

    def close_all(self) -> None:
        with self._lock:
            scopes = list(self._scopes.values())
            self._scopes.clear()
        for s in reversed(scopes):
            s.close()

    @contextmanager
    def scoped(self, name: str, owner: str = ""):
        s = self.create(name, owner)
        try:
            yield s
        finally:
            self.close(name)
