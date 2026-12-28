"""桌面 UI 与控制器之间的不可变数据模型（无 Qt 依赖）。

线程间只传递这些不可变对象（经 EventBridge 的 queued Signal），
Qt 主线程独占所有 QWidget，不直接持有模型客户端或执行工具。
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Dict, Optional, Tuple
import time


@dataclass(frozen=True)
class ViewEvent:
    """UI 视图事件字段对齐指南第 7 页：event_id / task_id / seq / timestamp / type / payload。"""
    event_id: str
    task_id: str
    seq: int
    timestamp: float
    type: str
    payload: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_runtime(cls, ev: dict) -> "ViewEvent":
        """兼容 StreamRuntime 原生事件（seq/ts/type/data）与标准视图事件。"""
        data = ev.get("payload") if ev.get("payload") is not None else ev.get("data") or {}
        if not isinstance(data, dict):
            data = {}
        seq = int(ev.get("seq", 0))
        return cls(
            event_id=str(ev.get("event_id") or (f"seq-{seq}" if seq else "")),
            task_id=str(ev.get("task_id") or data.get("task_id", "")),
            seq=seq,
            timestamp=float(ev.get("timestamp") or ev.get("ts") or time.time()),
            type=str(ev.get("type", "")),
            payload=dict(data),
        )


@dataclass(frozen=True)
class AttachmentRecord:
    """附件元数据：规范路径、大小、mtime、SHA256、MIME、状态（第 11 页）。"""
    attachment_id: str
    path: str
    size: int
    mtime: float
    sha256: str
    mime: str
    status: str = "draft"          # draft | staged | rejected | expired
    reason: str = ""
    staged_path: str = ""

    def display_name(self) -> str:
        from pathlib import Path
        return Path(self.path).name

    def with_status(self, status: str, *, reason: str = "", staged_path: str = "") -> "AttachmentRecord":
        return replace(self, status=status, reason=reason, staged_path=staged_path)


@dataclass(frozen=True)
class ArtifactRef:
    """结构化附件引用（A09 / R12）：按 artifact_id 受控读取，不暴露内部路径。"""
    artifact_id: str
    task_id: str
    display_name: str
    sha256: str
    size: int
    media_type: str
    storage_ref: str = ""   # 受控存储引用（如 blob:<sha256>），禁止注入模型指令


@dataclass(frozen=True)
class TaskRequest:
    """一次任务提交的不可变结构化请求（文本 + 附件引用 + 模式）。"""
    task_id: str
    text: str
    mode: str = "auto"
    attachments: Tuple[ArtifactRef, ...] = ()

    @property
    def submittable(self) -> bool:
        return bool(self.text.strip()) or bool(self.attachments)


@dataclass(frozen=True)
class TaskDraft:
    """一次提交的输入快照：文本 + 附件记录 + 模式。"""
    text: str
    attachments: Tuple[AttachmentRecord, ...] = ()
    mode: str = "auto"

    @property
    def submittable(self) -> bool:
        return bool(self.text.strip()) or bool(self.attachments)


@dataclass(frozen=True)
class PermissionRequest:
    """审批弹窗数据：操作、目标、风险、数据范围（第 6 页）。"""
    request_id: str
    action: str
    target: str
    risk: str
    data_scope: str
    task_id: str = ""
    command_id: str = ""
    payload_hash: str = ""
    source: str = ""        # 结构化浏览器请求固定为 "browser"；像素 GUI / 其他请求为 "" 或 "gui"
    session_id: str = ""    # 浏览器 session_id；非浏览器请求为 ""
    origin: str = ""        # 目标/页面精确 origin（scheme://host:port，小写 host）
    task_scope: dict | None = None

    @property
    def summary(self) -> str:
        return f"{self.action} · {self.target}"


@dataclass(frozen=True)
class TaskSummary:
    """工作台任务列表项。"""
    task_id: str
    title: str
    status: str
    engine: str
    started_at: float
    elapsed_s: float = 0.0
    verified: bool = True
