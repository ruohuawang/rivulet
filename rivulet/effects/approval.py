"""审批协调器（A01 / 审计 3.1.6）：Qt queued signal 传递 + 工作线程有界等待。

- GUI 主线程发出 queued signal，由主线程弹窗并调用 resolve()；主线程永不阻塞
  等待自己发出的事件；
- 工作线程 request() 在 threading.Event 上有界等待；取消、超时、窗口关闭均默认拒绝；
- 无审批 UI（CLI / HTTP / 测试）时可注入同步 callback，否则默认拒绝。
- G1.1 C：新增 ``allow_task`` 选项（任务级授权）。用户选择后由调用方
  （``rivulet.kernel.task_grants``）派生一个**限时、限范围**的任务级授权；
  旧的 ``allow_once`` / ``allow`` / ``deny`` 行为完全不变。
"""
from __future__ import annotations

import threading
import time
import uuid
from typing import Callable, Optional

from rivulet.kernel.permissions import PermissionRequest

# 审批可选结果：allow_once（一次性）/ allow（兼容旧入口）/ allow_task（任务级）/ deny
ALLOW_ONCE = "allow_once"
ALLOW = "allow"
ALLOW_TASK = "allow_task"
DENY = "deny"
VALID_CHOICES = (ALLOW_ONCE, ALLOW, ALLOW_TASK, DENY)
# 视为「同意执行」的旧选项（保持向后兼容）
_POSITIVE_CHOICES = (ALLOW_ONCE, ALLOW, ALLOW_TASK)


class ApprovalBroker:
    def __init__(self, *, timeout_s: float = 30.0,
                 signal=None, callback: Optional[Callable[[PermissionRequest], str]] = None):
        self.timeout_s = max(0.1, float(timeout_s))
        self.signal = signal
        self.callback = callback
        self._pending: dict = {}
        self._choices: dict = {}
        self._closed = threading.Event()
        self._lock = threading.Lock()
        self._main_thread = threading.current_thread()
        self.last_reason = ""

    def request(self, req: PermissionRequest, *, cancel_token=None) -> str:
        """工作线程发起审批并返回 'allow_once' | 'allow' | 'allow_task' | 'deny'。

        取消/超时/关闭默认 deny；'allow_task' 由调用方派生出限时限范围的任务级
        授权（见 ``rivulet.kernel.task_grants``），旧的 allow_once/deny 行为不变。
        """
        if self._closed.is_set() or (cancel_token is not None and cancel_token.cancelled):
            return "deny"
        # 主线程不得阻塞等待自身 queued signal
        if self.signal is not None and threading.current_thread() is self._main_thread:
            return "deny"
        rid = req.request_id or uuid.uuid4().hex
        ev = threading.Event()
        with self._lock:
            self._pending[rid] = ev
        if cancel_token is not None:
            cancel_token.add_callback(lambda: self.resolve(rid, "deny"))
        try:
            if self.signal is not None:
                # signal 为 Qt Signal(object)，携带带 request_id 的 PermissionRequest，
                # 跨线程 AutoConnection 自动排队到 GUI 主线程，不阻塞工作线程。
                self.signal.emit(req)
                deadline = time.monotonic() + self.timeout_s
                while not ev.is_set():
                    if cancel_token is not None and cancel_token.cancelled:
                        return "deny"
                    left = deadline - time.monotonic()
                    if left <= 0:
                        return "deny"
                    ev.wait(min(0.02, left))
                with self._lock:
                    return self._choices.get(rid, "deny")
            if self.callback is not None:
                # 有界等待回调：交互提示 Hung 住时也能超时默认拒绝（B04）
                done = threading.Event()
                box: dict = {}

                def _invoke():
                    try:
                        box["choice"] = self.callback(req)
                    except BaseException as e:
                        box["choice"] = "deny"
                        box["error"] = f"{type(e).__name__}: {e}"
                    finally:
                        done.set()

                th = threading.Thread(target=_invoke, daemon=True)
                th.start()
                deadline = time.monotonic() + self.timeout_s
                while not done.is_set():
                    if cancel_token is not None and cancel_token.cancelled:
                        self.last_reason = "审批等待期间已取消"
                        return "deny"
                    left = deadline - time.monotonic()
                    if left <= 0:
                        self.last_reason = "审批超时"
                        return "deny"
                    done.wait(min(0.02, left))
                if cancel_token is not None and cancel_token.cancelled:
                    self.last_reason = "审批等待期间已取消"
                    return "deny"
                choice = box.get("choice", "deny")
                if choice in _POSITIVE_CHOICES:
                    self.last_reason = ""
                    return choice
                # 回调可用 "deny:<原因>" 传递可诊断拒绝原因（B04）
                reason = box.get("error") or ""
                if not reason and isinstance(choice, str) and choice.startswith("deny:"):
                    reason = choice[5:]
                self.last_reason = reason or "审批拒绝"
                return "deny"
            self.last_reason = "无审批通道，默认拒绝"
            return "deny"
        finally:
            with self._lock:
                self._pending.pop(rid, None)
                self._choices.pop(rid, None)

    def resolve(self, request_id: str, choice: str = "deny") -> None:
        """主线程回写审批决定（queued signal 的接收端调用）。"""
        if choice not in VALID_CHOICES:
            choice = "deny"
        with self._lock:
            ev = self._pending.get(request_id)
            if ev is None:
                return
            self._choices[request_id] = choice
        ev.set()

    def close(self) -> None:
        """关闭审批通道（窗口关闭 / 应用退出），唤醒所有等待并默认拒绝。"""
        self._closed.set()
        with self._lock:
            for ev in self._pending.values():
                ev.set()
