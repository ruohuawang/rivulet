"""静态依赖图：Protocol 声明 provides/requires，graphlib.TopologicalSorter 检测缺失依赖与环。"""
from __future__ import annotations

from dataclasses import dataclass, field
import graphlib
from typing import Dict, Iterable, List


class DependencyError(RuntimeError):
    pass


@dataclass
class ComponentSpec:
    name: str
    provides: List[str] = field(default_factory=list)
    requires: List[str] = field(default_factory=list)
    owner: str = ""


def resolve_order(specs: Iterable[ComponentSpec]) -> List[str]:
    """按 provides 满足 requires 生成加载顺序；缺失依赖或环显式拒绝。"""
    specs = list(specs)
    provider_of: Dict[str, str] = {}
    for s in specs:
        for cap in s.provides:
            if cap in provider_of:
                raise DependencyError(f"能力冲突: {cap} 由 {provider_of[cap]} 与 {s.name} 同时提供")
            provider_of[cap] = s.name
    graph: Dict[str, set] = {s.name: set() for s in specs}
    for s in specs:
        for cap in s.requires:
            if cap not in provider_of:
                raise DependencyError(f"缺失依赖: {s.name} 需要 {cap}")
            dep = provider_of[cap]
            if dep != s.name:
                graph[s.name].add(dep)
    try:
        return list(graphlib.TopologicalSorter(graph).static_order())
    except graphlib.CycleError as e:
        raise DependencyError(f"依赖环: {e.args[1]}") from e
