"""任务级 RunContext（B07）：统一绑定 model / vision / executor / tools / effects / config。

每个任务在入队前从当前活跃 provider 实例快照构建不可变 RunContext；
运行期所有外部访问均通过该上下文，禁止重新读取全局 active provider，
保证切换 provider 时旧任务只落到旧实例、新任务只落到新实例。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Tuple

from rivulet.desktop.models import ArtifactRef


@dataclass(frozen=True)
class RunContext:
    task_id: str
    mode: str = "auto"
    model: Any = None
    vision: Any = None
    executor: Any = None
    tools: Any = None
    effects: Any = None
    artifact_reader: Any = None
    config: Any = None
    attachments: Tuple[ArtifactRef, ...] = ()

    def by_id(self, artifact_id: str):
        for ref in self.attachments:
            if ref.artifact_id == artifact_id:
                return ref
        return None
