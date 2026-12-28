"""任务级版本快照（指南第 12 页 / 交付门禁阶段 4）。

任务启动时固定 provider 版本与配置快照；新任务使用新版本。存在活跃依赖时
拒绝卸载或先取消并等待，确保「切换 provider 不影响在途任务版本」（T14）。
快照为不可变对象，仅记录版本与脱敏后的配置，不持有模型客户端。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple

from rivulet.kernel.journal import redact


@dataclass(frozen=True)
class ProviderVersion:
    """一个可替换能力的版本标识（如 model:deepseek-flash@cfg-3）。"""
    name: str
    version: str

    def __str__(self) -> str:
        return f"{self.name}@{self.version}"


@dataclass(frozen=True)
class ProviderHandle:
    """实际 provider 句柄：实例引用 + 版本 + 不可变配置摘要（A07 / R09）。"""
    name: str
    version: str
    instance: object = None
    config_digest: str = ""


@dataclass(frozen=True)
class TaskSnapshot:
    """任务启动瞬间固定的 provider 句柄、版本与脱敏配置快照。"""
    task_id: str
    providers: Tuple[ProviderVersion, ...]
    config: Dict[str, object] = field(default_factory=dict)
    created_at: float = 0.0
    handles: Tuple[ProviderHandle, ...] = ()

    def provider_version(self, name: str) -> Optional[str]:
        for pv in self.providers:
            if pv.name == name:
                return pv.version
        return None

    def handle(self, name: str) -> Optional[ProviderHandle]:
        for h in self.handles:
            if h.name == name:
                return h
        return None


class SnapshotRegistry:
    """维护在途任务的版本快照；活跃任务持有旧版本时拒绝卸载该版本。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._active: Dict[str, TaskSnapshot] = {}
        self._current: Tuple[ProviderVersion, ...] = ()
        self._current_handles: Tuple[ProviderHandle, ...] = ()

    def set_current(self, providers: Tuple[ProviderVersion, ...]) -> None:
        with self._lock:
            self._current = tuple(providers)
            self._current_handles = tuple(
                ProviderHandle(pv.name, pv.version) for pv in self._current)

    def set_current_handles(self, handles: Tuple[ProviderHandle, ...]) -> None:
        """设置当前实际 provider 句柄（实例引用、版本、配置摘要）。"""
        with self._lock:
            self._current_handles = tuple(handles)
            self._current = tuple(ProviderVersion(h.name, h.version)
                                  for h in self._current_handles)

    @property
    def current(self) -> Tuple[ProviderVersion, ...]:
        with self._lock:
            return self._current

    @property
    def current_handles(self) -> Tuple[ProviderHandle, ...]:
        with self._lock:
            return self._current_handles

    def pin(self, task_id: str, *, config: Optional[dict] = None,
            handles: Optional[Tuple[ProviderHandle, ...]] = None) -> TaskSnapshot:
        """任务入队前绑定实际 provider 句柄与配置快照。"""
        with self._lock:
            hs = tuple(handles) if handles is not None else self._current_handles
            pvs = tuple(ProviderVersion(h.name, h.version) for h in hs) or self._current
            snap = TaskSnapshot(
                task_id=task_id,
                providers=pvs,
                config=redact(dict(config or {})),
                created_at=time.time(),
                handles=hs,
            )
            self._active[task_id] = snap
            return snap

    def release(self, task_id: str) -> None:
        with self._lock:
            self._active.pop(task_id, None)

    def get(self, task_id: str) -> Optional[TaskSnapshot]:
        with self._lock:
            return self._active.get(task_id)

    def active_count(self) -> int:
        with self._lock:
            return len(self._active)

    def can_unload(self, name: str, version: Optional[str] = None) -> bool:
        """存在活跃任务依赖该 provider（及版本）时返回 False。"""
        with self._lock:
            for snap in self._active.values():
                for pv in snap.providers:
                    if pv.name == name and (version is None or pv.version == version):
                        return False
            return True

    def unload(self, name: str, version: Optional[str] = None) -> bool:
        """安全卸载：无活跃依赖时从当前版本集合移除并返回 True。"""
        with self._lock:
            if not self.can_unload(name, version):
                return False
            self._current = tuple(
                pv for pv in self._current
                if not (pv.name == name and (version is None or pv.version == version))
            )
            return True
