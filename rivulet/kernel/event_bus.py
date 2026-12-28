"""事件协议与总线：Event / Command 不可变结构 + 每任务单调 seq + 订阅管理。"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

SCHEMA_VERSION = 1


@dataclass(frozen=True)
class Event:
    event_id: str
    task_id: str
    seq: int
    type: str
    source: str
    timestamp: float
    payload: Dict[str, Any] = field(default_factory=dict)
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict:
        return {
            "event_id": self.event_id, "task_id": self.task_id, "seq": self.seq,
            "type": self.type, "source": self.source, "timestamp": self.timestamp,
            "payload": dict(self.payload), "schema_version": self.schema_version,
        }


@dataclass(frozen=True)
class Command:
    command_id: str
    task_id: str
    payload_hash: str
    expected_version: int = 0
    payload: Dict[str, Any] = field(default_factory=dict)


def make_event(task_id: str, seq: int, etype: str, payload: Optional[dict] = None,
               source: str = "kernel", *, event_id: Optional[str] = None) -> Event:
    return Event(event_id=event_id or uuid.uuid4().hex, task_id=task_id, seq=seq,
                 type=etype, source=source, timestamp=time.time(),
                 payload=dict(payload or {}))


class EventBus:
    """线程安全事件总线；每任务单调 seq，重复 event_id 去重。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._subs: set = set()
        self._seq: Dict[str, int] = {}
        self._seen: set = set()
        self._history: List[Event] = []

    def subscribe(self, cb: Callable[[Event], None]) -> Callable[[], None]:
        with self._lock:
            self._subs.add(cb)

        def _unsub():
            with self._lock:
                self._subs.discard(cb)
        return _unsub

    def publish(self, task_id: str, etype: str, payload: Optional[dict] = None,
                source: str = "kernel", *, event_id: Optional[str] = None) -> Optional[Event]:
        with self._lock:
            eid = event_id or uuid.uuid4().hex
            if eid in self._seen:
                return None  # 幂等去重
            self._seen.add(eid)
            seq = self._seq.get(task_id, 0) + 1
            self._seq[task_id] = seq
            ev = make_event(task_id, seq, etype, payload, source, event_id=eid)
            self._history.append(ev)
            subs = list(self._subs)
        for cb in subs:
            try:
                cb(ev)
            except Exception:
                pass
        return ev

    def next_seq(self, task_id: str) -> int:
        with self._lock:
            return self._seq.get(task_id, 0) + 1

    def history(self, task_id: Optional[str] = None, after_seq: int = 0) -> List[Event]:
        with self._lock:
            return [e for e in self._history
                    if (task_id is None or e.task_id == task_id) and e.seq > after_seq]
