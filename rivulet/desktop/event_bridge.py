"""线程安全事件适配：后台 worker → Qt 主线程（queued Signal），无 Qt 依赖时可降级为队列。

指南第 7 页：Qt 主线程独占所有 QWidget；后台 worker 通过 queued Signal 传递不可变事件，
不得阻塞 GUI。事件字段至少 event_id、task_id、seq、timestamp、type、payload。
"""
from __future__ import annotations

import queue
import threading
from typing import Callable, List, Optional

from rivulet.desktop.models import ViewEvent


class EventBridgeCore:
    """纯 Python 事件缓冲：去重 event_id、保序、供后台线程投递、主线程 poll。"""

    def __init__(self, *, max_queue: int = 2000):
        self._q: "queue.Queue[ViewEvent]" = queue.Queue(maxsize=max_queue)
        self._seen_ids: set = set()
        self._seen_lock = threading.Lock()
        self._dropped = 0

    def post(self, ev: ViewEvent) -> bool:
        with self._seen_lock:
            if ev.event_id and ev.event_id in self._seen_ids:
                return False
            if ev.event_id:
                self._seen_ids.add(ev.event_id)
                if len(self._seen_ids) > 10000:
                    self._seen_ids = set(list(self._seen_ids)[-5000:])
        try:
            self._q.put_nowait(ev)
            return True
        except queue.Full:
            self._dropped += 1
            return False

    def post_runtime(self, raw: dict) -> bool:
        return self.post(ViewEvent.from_runtime(raw))

    def drain(self, limit: int = 500) -> List[ViewEvent]:
        out: List[ViewEvent] = []
        while len(out) < limit:
            try:
                out.append(self._q.get_nowait())
            except queue.Empty:
                break
        return out

    @property
    def dropped(self) -> int:
        return self._dropped


EventBridge = None
try:
    from PySide6.QtCore import QObject, Signal, Slot

    class EventBridge(QObject):
        """Qt 信号桥：worker 线程调用 emit_event()，Qt 自动排队到主线程槽。

        事件为不可变 ViewEvent；UI 只在此 Signal 的槽里更新 QWidget。
        """

        eventReady = Signal(object)          # ViewEvent
        permissionRequired = Signal(object)  # PermissionRequest
        connectionChanged = Signal(str)      # "connected" | "reconnecting" | "offline"

        def __init__(self, parent=None):
            super().__init__(parent)
            self._core = EventBridgeCore()
            self._pump_timer = None

        def start_pump(self, interval_ms: int = 20, parent=None) -> None:
            """可选：把外部队列事件定时泵入 eventReady（主线程调用）。"""
            from PySide6.QtCore import QTimer
            self._pump_timer = QTimer(parent or self)
            self._pump_timer.setInterval(interval_ms)
            self._pump_timer.timeout.connect(self._pump)
            self._pump_timer.start()

        @Slot()
        def _pump(self) -> None:
            for ev in self._core.drain():
                self.eventReady.emit(ev)

        def emit_event(self, raw_or_ev) -> bool:
            """线程安全：后台线程可直接调用；去重后经 queued Signal 投递到主线程。"""
            ev = raw_or_ev if isinstance(raw_or_ev, ViewEvent) else ViewEvent.from_runtime(raw_or_ev)
            if self._pump_timer is None:
                # 直接投递模式：用 core 去重，不缓存，直接 emit（Qt 按接收者线程排队）
                with self._core._seen_lock:
                    if ev.event_id and ev.event_id in self._core._seen_ids:
                        return False
                    if ev.event_id:
                        self._core._seen_ids.add(ev.event_id)
                self.eventReady.emit(ev)
                return True
            return self._core.post(ev)

        def emit_permission(self, req) -> None:
            self.permissionRequired.emit(req)

        def emit_connection(self, status: str) -> None:
            self.connectionChanged.emit(status)
except ImportError:  # PySide6 为可选依赖
    pass
