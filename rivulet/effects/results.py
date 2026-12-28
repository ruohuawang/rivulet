"""受控工具结果契约（B01 + C04）：区分执行成功、目标达成、部分成功与未知。

生产 adapter 必须显式返回 :class:`ToolResult`；无法识别的返回值一律按
``UNKNOWN`` 处理，绝不当成成功。``EffectRuntime`` 据此决定持久状态：
- SUCCESS：外部调用正常返回（是否达成目标由独立验证字段表达）；
- PARTIAL：部分成功（进入 EXECUTED_UNVERIFIED，等待核实，不宣称达成）；
- REJECTED：无副作用的拒绝（映射 DENIED）；
- FAILED：明确失败（映射 FAILED，绝不落盘 COMMITTED）；
- UNKNOWN：异常、无法核实（映射 UNKNOWN，不盲目重试）。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

SUCCESS = "SUCCESS"
PARTIAL = "PARTIAL"
REJECTED = "REJECTED"
FAILED = "FAILED"
UNKNOWN = "UNKNOWN"

VALID_STATUSES = frozenset({SUCCESS, PARTIAL, REJECTED, FAILED, UNKNOWN})

# 目标验证三值：已达成 / 明确未达成 / 无法判断
GOAL_ACHIEVED = "ACHIEVED"
GOAL_NOT_ACHIEVED = "NOT_ACHIEVED"
GOAL_UNVERIFIED = "UNVERIFIED"
GOAL_UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class ToolResult:
    status: str
    evidence: str = ""
    data: Any = None

    def __post_init__(self):
        if self.status not in VALID_STATUSES:
            raise ValueError(f"无效 ToolResult.status: {self.status}")

    @property
    def ok(self) -> bool:
        return self.status == SUCCESS


def tri_value(value: Any) -> Optional[bool]:
    """把验证器返回值归一化为三值：True=已达成，False=明确未达成，None=无法判断。"""
    if value is True or value is False:
        return value
    if value is None:
        return None
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("achieved", "done", "ok", "true", "已达成"):
            return True
        if s in ("not_achieved", "failed", "false", "未达成", "明确未达成"):
            return False
        return None
    return None


def tool_result_from(obj: Any) -> ToolResult:
    """把底层返回值显式转换为 ToolResult；未知类型默认 UNKNOWN（C04）。"""
    if isinstance(obj, ToolResult):
        return obj
    if isinstance(obj, dict):
        detail = str(obj.get("detail") or obj.get("error") or obj.get("reason") or "")
        ok = obj.get("ok")
        if ok is False or obj.get("error"):
            if obj.get("denied") or obj.get("rejected"):
                return ToolResult(REJECTED, detail or "底层拒绝执行", obj)
            if "unknown" in str(obj.get("effect_state", "")).lower() or "未知" in detail:
                return ToolResult(UNKNOWN, detail or "结果未知", obj)
            return ToolResult(FAILED, detail or "底层执行失败", obj)
        if obj.get("partial") is True:
            return ToolResult(PARTIAL, detail or "部分成功，目标未验证", obj)
        if ok is True:
            return ToolResult(SUCCESS, detail or "底层执行成功", obj)
        return ToolResult(UNKNOWN, detail or "未知结果结构（缺少 ok 字段）", obj)
    if obj is None:
        return ToolResult(UNKNOWN, "工具无返回值，无法确认执行结果", None)
    return ToolResult(UNKNOWN, f"未知返回类型: {type(obj).__name__}", obj)
