"""V3 扩展注册表（第12章 / V331）：SourceAdapter、RunExecutor、ToolAdapter、
Renderer、SurfaceComponent。

- 每个注册需 schema、版本、权限声明、生命周期（load/unload）和测试；
- 仅本地受信任安装的插件可注册（trusted=True 且本地路径），模型不能安装插件；
- 协议不兼容明确拒绝；插件卸载后核心可独立运行；
- 提供两个真实扩展示例（示例 Source + 自定义节点），无需修改核心代码。
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

PROTOCOL_VERSION = "rivulet.ext.v1"
REGISTRY_KINDS = frozenset(("SourceAdapter", "RunExecutor", "ToolAdapter",
                            "Renderer", "SurfaceComponent"))


class ExtensionError(RuntimeError):
    pass


class ExtensionRecord:
    def __init__(self, *, name: str, kind: str, version: str,
                 schema: dict, permissions: list,
                 load: Callable[[], Any], unload: Optional[Callable[[], None]] = None,
                 protocol: str = PROTOCOL_VERSION, origin: str = "local"):
        self.name = name
        self.kind = kind
        self.version = version
        self.schema = dict(schema or {})
        self.permissions = list(permissions or [])
        self.load = load
        self.unload = unload
        self.protocol = protocol
        self.origin = origin
        self.instance: Any = None
        self.loaded = False


class ExtensionRegistry:
    """线程安全的本地受信任扩展注册表。"""

    def __init__(self, *, trusted_roots: Optional[List[str]] = None):
        self._lock = threading.RLock()
        self._records: Dict[str, ExtensionRecord] = {}
        self._trusted_roots = [str(Path(r).resolve()) for r in (trusted_roots or [])]

    @staticmethod
    def _trusted_local(origin: str, roots: List[str]) -> bool:
        """仅允许本地受信任路径；拒绝远程/模型来源。"""
        o = str(origin or "").lower()
        if o in ("model", "remote", "network", "http", "https", "untrusted"):
            return False
        if not roots:
            return o.startswith("local")
        try:
            p = Path(origin).resolve()
            return any(str(p).startswith(root) for root in roots)
        except OSError:
            return False

    def register(self, rec: ExtensionRecord, *, trusted: bool = False) -> None:
        if not trusted:
            raise ExtensionError("仅本地受信任安装的插件可注册")
        if rec.kind not in REGISTRY_KINDS:
            raise ExtensionError(f"未知扩展类型: {rec.kind}")
        if rec.protocol != PROTOCOL_VERSION:
            raise ExtensionError(f"协议不兼容: {rec.protocol} != {PROTOCOL_VERSION}")
        if not rec.name or not rec.version or not isinstance(rec.schema, dict):
            raise ExtensionError("schema/version/name 必填")
        if not self._trusted_local(rec.origin, self._trusted_roots):
            raise ExtensionError(f"非本地受信任来源: {rec.origin}")
        with self._lock:
            if rec.name in self._records:
                raise ExtensionError(f"扩展已注册: {rec.name}")
            self._records[rec.name] = rec

    def activate(self, name: str) -> Any:
        with self._lock:
            rec = self._records.get(name)
            if rec is None:
                raise ExtensionError(f"未知扩展: {name}")
            if not rec.loaded:
                rec.instance = rec.load()
                rec.loaded = True
            return rec.instance

    def unregister(self, name: str) -> bool:
        with self._lock:
            rec = self._records.pop(name, None)
            if rec is None:
                return False
            if rec.loaded and rec.unload is not None:
                try:
                    rec.unload()
                except Exception:
                    pass
            rec.loaded = False
            rec.instance = None
            return True

    def get(self, name: str) -> Optional[ExtensionRecord]:
        with self._lock:
            return self._records.get(name)

    def list(self, *, kind: Optional[str] = None) -> List[dict]:
        with self._lock:
            return [{"name": r.name, "kind": r.kind, "version": r.version,
                     "permissions": r.permissions, "protocol": r.protocol,
                     "loaded": r.loaded}
                    for r in self._records.values()
                    if kind is None or r.kind == kind]

    def clear(self) -> None:
        with self._lock:
            for name in list(self._records):
                self.unregister(name)
