"""目标状态工具：ensure_checkbox / ensure_file_content —— 观察目标状态，已满足则跳过。

经过 EffectRuntime 同一权限与效应执行入口；低置信度或窗口变化时拒绝。
"""
from __future__ import annotations

from typing import Callable, Optional

from rivulet.effects.contracts import COMMITTED, EffectSpec
from rivulet.effects.executor import EffectRuntime
from rivulet.effects.results import SUCCESS, ToolResult


def ensure_checkbox(runtime: EffectRuntime, task_id: str, *,
                    target: str, checked: bool = True,
                    observe: Callable[[], Optional[bool]],
                    set_state: Callable[[], None],
                    confidence: float = 1.0) -> dict:
    """观察窗口身份与控件状态；已满足则返回 skipped；否则执行一次并重新验证。"""
    if confidence < 0.6:
        return {"ok": False, "skipped": False, "reason": "低置信度，拒绝执行"}
    current = observe()
    if current is None:
        return {"ok": False, "skipped": False, "reason": "窗口身份变化，拒绝执行"}
    if current == checked:
        return {"ok": True, "skipped": True, "reason": "目标已满足"}
    spec = EffectSpec(action="write", target=target, idempotency="idempotent",
                      verification_required=True, resource_keys=["keyboard", "mouse", target])
    rec = runtime.prepare(task_id, spec, {"target": target, "checked": checked})

    def _do() -> ToolResult:
        # C04：生产 adapter 显式返回 ToolResult，避免 None 被当作未知结果
        set_state()
        return ToolResult(SUCCESS, "已发送状态变更")

    rec = runtime.execute(rec, _do, verify=lambda: observe() == checked)
    return {"ok": rec.state == COMMITTED, "skipped": False, "state": rec.state,
            "evidence": rec.evidence}
