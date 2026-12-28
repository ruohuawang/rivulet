"""扩展示例 1：自定义 SourceAdapter（无需修改核心代码）。

通过 ExtensionRegistry 注册一个本地受信任的事件源，产生带唯一 external_id 的
结构化事件，可直接交由 Inbox / Admission 处理。卸载后核心仍可运行。
"""
from __future__ import annotations

from pathlib import Path
from typing import Iterator

from rivulet.always_on.extensions import (
    PROTOCOL_VERSION, ExtensionRecord, ExtensionRegistry,
)
from rivulet.always_on.sources import Source


class SampleFileDropSource(Source):
    """轮询本地 drop 目录中的 .txt 文件，生成只读观察事件（不授予执行权限）。"""

    def __init__(self, source_id: str = "ext.sample_file_drop", config=None):
        super().__init__(source_id, config)
        self.drop_dir = Path((config or {}).get("drop_dir") or ".")

    def poll(self) -> Iterator[dict]:
        if not self.drop_dir.is_dir():
            return
        for p in sorted(self.drop_dir.glob("*.txt")):
            yield {"source_id": self.source_id,
                   "external_id": f"file:{p.name}:{p.stat().st_size}",
                   "kind": "observation",
                   "payload": {"text": f"观察到本地文件 {p.name}", "path": str(p)}}


def register(registry: ExtensionRegistry, *, origin: str) -> ExtensionRecord:
    """注册需要 trusted=True 且本地来源；模型无法调用此接口。"""
    rec = ExtensionRecord(
        name="sample_file_drop", kind="SourceAdapter", version="1.0.0",
        schema={"source_id": "string", "drop_dir": "string"},
        permissions=["local.read:drop_dir"],
        load=lambda: SampleFileDropSource(
            config={"drop_dir": str(Path(origin).resolve())}),
        unload=lambda: None,
        protocol=PROTOCOL_VERSION, origin=str(Path(origin).resolve()),
    )
    registry.register(rec, trusted=True)
    return rec
