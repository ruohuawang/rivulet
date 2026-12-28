"""工具/组件注册表：owner + name 唯一；重复注册相同实现无变化，冲突拒绝；配置版本化。"""
from __future__ import annotations

import threading
from typing import Any, Callable, Dict, Optional


class RegistryConflictError(RuntimeError):
    pass


class Registry:
    def __init__(self, kind: str = "registry"):
        self.kind = kind
        self._lock = threading.RLock()
        self._items: Dict[tuple, Any] = {}
        self.version = 0

    def register(self, owner: str, name: str, impl: Any, *, replace: bool = False) -> None:
        key = (owner, name)
        with self._lock:
            if key in self._items:
                existing = self._items[key]
                if existing is impl:
                    return  # 幂等：相同实现无变化
                if not replace:
                    raise RegistryConflictError(f"{self.kind} 冲突: {owner}/{name} 已由不同实现注册")
            self._items[key] = impl
            self.version += 1

    def unregister(self, owner: str, name: str) -> bool:
        key = (owner, name)
        with self._lock:
            if key in self._items:
                del self._items[key]
                self.version += 1
                return True
            return False

    def get(self, owner: str, name: str) -> Optional[Any]:
        with self._lock:
            return self._items.get((owner, name))

    def by_owner(self, owner: str) -> Dict[str, Any]:
        with self._lock:
            return {n: v for (o, n), v in self._items.items() if o == owner}

    def names(self) -> list:
        with self._lock:
            return sorted(n for _, n in self._items)

    def snapshot(self) -> dict:
        """任务级版本快照（不可变映射）。"""
        with self._lock:
            return dict(self._items)
