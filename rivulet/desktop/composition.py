"""静态组合根（V2.1 A06 / R07 / R08）：真实工厂按拓扑顺序装配与逆序释放。

- 可替换能力：Model / Vision / Tools / Memory / UI / Workflow；
- 静态注册，禁止为热插拔引入复杂框架；
- 工厂从显式依赖字典 ``deps``（按 capability 名称索引）取得已装配对象；
- 启动顺序由 ``resolve_order`` 决定，与注册顺序无关；缺失依赖/能力冲突/环在启动前失败；
- 部分启动失败时 Lifecycle 逆序释放已获取资源；
- 每个任务在入队前绑定实际 provider 句柄快照（A07）。
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable, Dict, List, Optional

from rivulet.kernel.dependency import ComponentSpec, resolve_order
from rivulet.kernel.lifecycle import Lifecycle
from rivulet.kernel.scope import ScopeManager
from rivulet.kernel.snapshot import ProviderHandle, ProviderVersion, SnapshotRegistry


CAPABILITY_SPECS: List[ComponentSpec] = [
    ComponentSpec("config", provides=["config"], owner="kernel"),
    ComponentSpec("journal", provides=["journal"], requires=["config"], owner="kernel"),
    ComponentSpec("permission", provides=["permission"], requires=["config"], owner="kernel"),
    ComponentSpec("model", provides=["model"], requires=["config"], owner="provider"),
    ComponentSpec("vision", provides=["vision"], requires=["config"], owner="provider"),
    ComponentSpec("tools", provides=["tools"], requires=["permission"], owner="provider"),
    ComponentSpec("effects", provides=["effects"], requires=["journal", "permission", "tools"], owner="kernel"),
    ComponentSpec("memory", provides=["memory"], requires=["journal"], owner="provider"),
    ComponentSpec("runtime", provides=["runtime"], requires=["model", "vision", "tools", "effects", "memory"], owner="workflow"),
    ComponentSpec("ui", provides=["ui"], requires=["runtime", "journal", "permission"], owner="ui"),
]


class Composition:
    """静态依赖图 + 生命周期 + 作用域 + 任务级句柄快照的组合根。"""

    def __init__(self, specs: Optional[List[ComponentSpec]] = None):
        self.specs = list(specs if specs is not None else CAPABILITY_SPECS)
        self.order = resolve_order(self.specs)   # 构造即校验依赖/冲突/环
        self._specs_by_name = {s.name: s for s in self.specs}
        self._provider_of = {cap: s.name for s in self.specs for cap in s.provides}
        self.lifecycle = Lifecycle()
        self.scopes = ScopeManager()
        self.snapshots = SnapshotRegistry()
        self._components: Dict[str, object] = {}
        self._factories: Dict[str, Callable[[dict], object]] = {}
        self._start_hooks: Dict[str, Callable[[object], object]] = {}
        self._stop_hooks: Dict[str, Callable[[object], None]] = {}

    def register(self, name: str, factory: Callable[[dict], object], *,
                 start: Optional[Callable[[object], object]] = None,
                 stop: Optional[Callable[[object], None]] = None) -> None:
        """静态注册组件（name 必须在静态依赖图中；factory 接收显式依赖字典 deps）。"""
        if name not in self.order:
            raise KeyError(f"组件不在静态依赖图: {name}")
        self._factories[name] = factory
        if start is not None:
            self._start_hooks[name] = start
        if stop is not None:
            self._stop_hooks[name] = stop

    def _validate_registered(self) -> None:
        """启动前校验所有已注册组件的依赖均可由已注册组件提供。"""
        missing = []
        for name in self._factories:
            for cap in self._specs_by_name[name].requires:
                provider = self._provider_of[cap]
                if provider not in self._factories:
                    missing.append(f"{name} 需要 {cap}（由 {provider} 提供，但未注册）")
        if missing:
            raise RuntimeError("组合根依赖缺失: " + "; ".join(missing))

    def component(self, name: str):
        return self._components.get(name)

    def start(self) -> "Composition":
        """按拓扑顺序实例化真实组件；工厂通过 deps 显式取得依赖。"""
        self._validate_registered()
        self.lifecycle = Lifecycle()
        self._components = {}
        deps: Dict[str, object] = {}
        for name in self.order:
            if name not in self._factories:
                continue
            spec = self._specs_by_name[name]

            def _make(_name=name, _spec=spec):
                import inspect
                fn = self._factories[_name]
                try:
                    params = list(inspect.signature(fn).parameters.values())
                    positional = any(p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD,
                                                p.VAR_POSITIONAL) for p in params)
                except (TypeError, ValueError):
                    positional = True
                obj = fn(dict(deps)) if positional else fn()
                start = self._start_hooks.get(_name)
                if start is not None:
                    obj = start(obj)
                self._components[_name] = obj
                for cap in _spec.provides:
                    deps[cap] = obj
                return obj

            def _release(_name=name, _spec=spec):
                obj = self._components.pop(_name, None)
                stop = self._stop_hooks.get(_name)
                if stop is not None and obj is not None:
                    stop(obj)
                for cap in _spec.provides:
                    deps.pop(cap, None)

            self.lifecycle.add(name, _make, _release)
        # 发布实际 provider 句柄，供入队前 pin
        self.snapshots.set_current_handles(tuple(
            ProviderHandle(name=cap, version="active", instance=self._components.get(name))
            for cap, name in self._provider_of.items()
            if name in self._components
        ))
        self.lifecycle.start()
        return self

    def stop(self) -> None:
        self.lifecycle.stop()
        self.scopes.close_all()

    def pin_task(self, task_id: str, *, config: Optional[dict] = None):
        return self.snapshots.pin(task_id, config=config)

    def release_task(self, task_id: str) -> None:
        self.snapshots.release(task_id)

    def set_versions(self, versions: Dict[str, str]) -> None:
        self.snapshots.set_current(
            tuple(ProviderVersion(name, version) for name, version in versions.items())
        )


def register_real_factories(comp: Composition, *, workspace: Optional[str | Path] = None,
                            runtime=None, ui=None, llm=None, screen_source=None,
                            approval=None):
    """向组合根注册真实生产工厂（可注入 fake 以离线端到端验证）。"""
    from rivulet.conf import load_cfg
    from rivulet.effects.bootstrap import acquire_effects
    from rivulet.effects.executor import EffectRuntime
    from rivulet.kernel.permissions import PermissionPolicy
    from rivulet.paths import resolve_workspace_dir

    ws = Path(workspace) if workspace is not None else resolve_workspace_dir()
    ws.mkdir(parents=True, exist_ok=True)
    lease_box = {"lease": None}

    def _config(_deps):
        return load_cfg()

    def _journal(_deps):
        if runtime is not None and getattr(runtime, "effects", None) is not None:
            return runtime.effects.journal
        # C01：组合根同样通过 BundleLease 共享工作区 bundle，不另开 Journal
        if lease_box["lease"] is None:
            lease_box["lease"] = acquire_effects(ws)
        return lease_box["lease"].journal

    def _permission(_deps):
        if runtime is not None and getattr(runtime, "effects", None) is not None:
            return runtime.effects.permissions
        return PermissionPolicy(ws)

    def _model(_deps):
        return getattr(runtime, "llm", None) or llm

    def _vision(_deps):
        return getattr(runtime, "_screen_source", None) or screen_source

    def _tools(_deps):
        return getattr(runtime, "_raw_executor", None) or getattr(runtime, "executor", None)

    def _effects(deps):
        if runtime is not None and getattr(runtime, "effects", None) is not None:
            return runtime.effects
        lease = lease_box.get("lease")
        if lease is not None:
            return lease.effects
        return EffectRuntime(deps["journal"], deps["permission"])

    def _stop_journal(j):
        lease = lease_box.pop("lease", None)
        if lease is not None:
            lease.release()
        elif not getattr(j, "managed", False):
            j.close()

    def _memory(_deps):
        from rivulet.core import MemoryStore
        return MemoryStore()

    def _runtime(deps):
        return runtime or deps.get("runtime")

    def _ui(deps):
        return ui or deps.get("ui")

    comp.register("config", _config)
    comp.register("journal", _journal, stop=_stop_journal)
    comp.register("permission", _permission)
    comp.register("model", _model)
    comp.register("vision", _vision)
    comp.register("tools", _tools)
    comp.register("effects", _effects)
    comp.register("memory", _memory)
    comp.register("runtime", _runtime)
    comp.register("ui", _ui)
    return comp
