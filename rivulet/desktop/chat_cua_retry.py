"""Bound computer-task calls in one chat turn using authoritative outcomes.

Unknown, stopped, denied and potentially dispatched tasks cannot be replayed.
The visual runtime normally recovers within the original task first.
"""
from __future__ import annotations


class ComputerCallGate:
    def __init__(self, max_retries: int = 1):
        self.max_retries = max(0, int(max_retries))
        self.calls = 0
        self.goal = ""
        self.last = None

    @staticmethod
    def _goal_key(goal: str) -> str:
        return " ".join(str(goal or "").split())

    def may_call(self, goal: str, *, cancelled: bool = False) -> tuple[bool, str]:
        key = self._goal_key(goal)
        if cancelled:
            return False, "用户已停止任务，不能继续操作"
        if not key:
            return False, "电脑任务目标为空"
        if self.calls == 0:
            self.goal = key
            self.calls = 1
            return True, ""
        if key != self.goal:
            return False, "本轮已执行电脑任务，不能扩大原任务范围"
        result = self.last or {}
        if (result.get("status") == "incomplete" and
                result.get("stop_reason") == "recoverable_retry_limit" and
                result.get("retry_safe") is True and result.get("dispatched") is False and
                self.calls <= self.max_retries):
            self.calls += 1
            self.last = None
            return True, ""
        return False, "电脑任务已结束或无法安全重试，请依据已有结果回复用户"

    def record(self, result: dict) -> None:
        self.last = dict(result) if isinstance(result, dict) else {}
