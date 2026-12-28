"""任务作用域取消令牌（B03 + C02）：原子准入 + 取消确认。

概念区分：
- 取消请求：``cancel()`` 置位并通知等待者，禁止新的准入；
- 停止新准入：``admit()`` 在同一把锁下判定取消并登记在途动作，二者原子；
- 在途操作完成/未知：已准入的动作由 ``Admission.finish()`` 标记退出；
- 取消确认：``confirm_cancel()`` 等待所有已准入动作退出；超时说明仍有
  不可中断操作在途，其结果必须如实记录（可能为 UNKNOWN），不得宣称已撤销。
"""
from __future__ import annotations

import threading
from typing import Optional


class EffectCancelled(RuntimeError):
    """取消已确认，禁止新的外部调用。"""


class Admission:
    """已登记的在途动作凭据；退出时释放计数（幂等）。"""

    def __init__(self, token: "CancelToken"):
        self._token = token
        self._finished = False
        self._lock = threading.Lock()

    def finish(self) -> None:
        with self._lock:
            if self._finished:
                return
            self._finished = True
        self._token._exit_admission()

    def __enter__(self) -> "Admission":
        return self

    def __exit__(self, *exc) -> None:
        self.finish()


class CancelToken:
    def __init__(self, event: Optional[threading.Event] = None):
        self._cv = threading.Condition(threading.Lock())
        self._cancelled = False
        self._inflight = 0
        self._admitted = 0
        self._callbacks = []
        self._cb_lock = threading.Lock()
        if event is not None and event.is_set():
            self._cancelled = True

    @property
    def cancelled(self) -> bool:
        with self._cv:
            return self._cancelled

    @property
    def inflight(self) -> int:
        with self._cv:
            return self._inflight

    @property
    def admitted_total(self) -> int:
        with self._cv:
            return self._admitted

    def cancel(self) -> None:
        with self._cv:
            self._cancelled = True
            self._cv.notify_all()
        with self._cb_lock:
            cbs = list(self._callbacks)
        for cb in cbs:
            try:
                cb()
            except Exception:
                pass

    def add_callback(self, cb) -> None:
        with self._cb_lock:
            if self.cancelled:
                try:
                    cb()
                except Exception:
                    pass
            else:
                self._callbacks.append(cb)

    def admit(self) -> Admission:
        """原子准入：未取消则登记在途动作；已取消抛 :class:`EffectCancelled`。

        取消与登记在同一把锁下判定，消除「检查后调用前」的 TOCTOU 窗口（C02）。
        """
        with self._cv:
            if self._cancelled:
                raise EffectCancelled("任务已取消，禁止新准入")
            self._inflight += 1
            self._admitted += 1
        return Admission(self)

    def _exit_admission(self) -> None:
        with self._cv:
            if self._inflight > 0:
                self._inflight -= 1
            self._cv.notify_all()

    def confirm_cancel(self, timeout: Optional[float] = None) -> bool:
        """取消确认：等待所有已准入动作退出；返回 False 表示仍有在途操作。"""
        with self._cv:
            return self._cv.wait_for(lambda: self._inflight == 0, timeout=timeout)

    def check(self) -> None:
        if self.cancelled:
            raise EffectCancelled("任务已取消")

    def wait(self, timeout: Optional[float] = None) -> bool:
        with self._cv:
            return self._cv.wait_for(lambda: self._cancelled, timeout=timeout)
