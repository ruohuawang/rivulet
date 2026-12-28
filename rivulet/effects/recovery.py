"""三种恢复语义：Replay（仅投影历史）、Resume（重新观察核实）、Fork（新任务身份继承历史）。"""
from __future__ import annotations

import json
import uuid
from typing import Any, Callable, Dict, List, Optional

from rivulet.kernel.event_bus import Event
from rivulet.kernel.journal import Journal


def replay(journal: Journal, task_id: str, after_seq: int = 0) -> List[Event]:
    """仅投影历史事件，不执行任何外部工具调用。"""
    return journal.read(task_id, after_seq=after_seq)


def resume(journal: Journal, task_id: str, verifier: Callable[[Event], bool]) -> Dict[str, Any]:
    """从检查点重新观察环境、核实未完成效应（不重放危险操作）。"""
    events = journal.read(task_id)
    pending = [e for e in events if e.type in ("effect.prepared", "effect.unknown")]
    verified = []
    for e in pending:
        verified.append({"event_id": e.event_id, "ok": bool(verifier(e))})
    return {"task_id": task_id, "events": len(events), "pending": verified}


def fork(journal: Journal, source_task_id: str, *, new_task_id: Optional[str] = None,
         inherit_limit: int = 50) -> Dict[str, Any]:
    """派生新 task_id 与独立命令身份，继承必要历史；外部操作须重新审批。"""
    ntid = new_task_id or uuid.uuid4().hex[:12]
    hist = journal.read(source_task_id)[-inherit_limit:]
    return {
        "source_task_id": source_task_id,
        "task_id": ntid,
        "inherited": [e.to_dict() for e in hist],
        "external_actions_require_reapproval": True,
        "historical_coords_valid": False,
        "historical_screenshots_valid": False,
    }
