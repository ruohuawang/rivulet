"""V3 Inbox：durable inbox、领用租约、过期/DEAD 与公平调度（第05章）。

- 状态 PENDING→CLAIMED→ACKED；异常回 PENDING，过期 EXPIRED，超过 3 次 DEAD。
- 领取使用 BEGIN IMMEDIATE + CAS，租约 60s，每 15s 续租，过期回收。
- 优先级 0 用户/审批，1 已授权任务，2 观察建议；每处理 10 个高优先事件至少
  处理一个低优先事件（若存在）。批量 32，队列上限 10000，满时拒绝低优先并记录。
"""
from __future__ import annotations

import json
import threading
from typing import Callable, Dict, List, Optional

from rivulet.always_on import contracts as c
from rivulet.always_on.store import V3Store

MAX_QUEUE = 10000


class InboxFullError(RuntimeError):
    """队列满（用户命令返回 429）。"""


class Inbox:
    def __init__(self, store: V3Store, *, owner: str = "", clock: Optional[c.Clock] = None):
        self.store = store
        self.clock = clock or store.clock
        self.owner = owner or c.new_id()
        self._high_since_low = 0
        self._lock = threading.RLock()
        self.rejected: List[dict] = []

    def receive(self, *, source_id: str, external_id: str, kind: str = "event",
                payload: Optional[dict] = None, priority: int = c.PRIORITY_OBSERVATION,
                available_at: str = "", expires_at: str = "",
                occurred_at: str = "", _tx=None) -> Optional[dict]:
        priority = max(0, min(2, int(priority)))
        if self.store.inbox_count() >= MAX_QUEUE and priority >= c.PRIORITY_OBSERVATION:
            self.rejected.append({"source_id": source_id, "external_id": external_id,
                                  "reason": "queue_full", "priority": priority})
            return None
        row = self.store.insert_inbox(
            source_id=source_id, external_id=external_id, kind=kind, payload=payload,
            priority=priority, available_at=available_at, expires_at=expires_at,
            occurred_at=occurred_at, _tx=_tx)
        if row is None:
            self.rejected.append({"source_id": source_id, "external_id": external_id,
                                  "reason": "duplicate", "priority": priority})
        return row

    def claim(self, *, now_epoch: Optional[float] = None, limit: int = 32) -> List[dict]:
        """按公平轮转领取：连续 10 个高优先后强制先取低优先（若存在）。"""
        epoch = now_epoch if now_epoch is not None else self.clock.epoch()
        with self._lock:
            rows = self.store.claim_inbox(owner=self.owner, now_epoch=epoch, limit=limit)
            if not rows:
                return []
            high = [r for r in rows if int(r["priority"]) <= c.PRIORITY_AUTHORIZED]
            low = [r for r in rows if int(r["priority"]) == c.PRIORITY_OBSERVATION]
            if self._high_since_low >= 10 and low:
                ordered = low + high
                self._high_since_low = 0
            else:
                ordered = high + low
                self._high_since_low += len(high)
            for r in ordered:
                try:
                    r["payload"] = json.loads(r.get("payload_json") or "{}")
                except Exception:
                    r["payload"] = {}
            return ordered

    def ack(self, inbox_id: str, *, _tx=None) -> None:
        self.store.ack_inbox(inbox_id, owner=self.owner, _tx=_tx)

    def fail(self, inbox_id: str, *, now_epoch: Optional[float] = None) -> str:
        return self.store.fail_inbox(inbox_id, owner=self.owner, now_epoch=now_epoch)

    def renew(self, inbox_id: str, *, lease_s: float = 60.0) -> None:
        self.store.renew_inbox_lease(inbox_id, owner=self.owner, lease_s=lease_s)

    def drain(self, handler: Callable[[dict], str], *, now_epoch: Optional[float] = None,
              max_batches: int = 100) -> dict:
        """有界排空：handler 返回 'ack' 或 'fail'。"""
        acked = 0
        failed = 0
        for _ in range(max_batches):
            rows = self.claim(now_epoch=now_epoch)
            if not rows:
                break
            for row in rows:
                try:
                    result = handler(row)
                except Exception:
                    result = "fail"
                if result == "ack":
                    self.ack(row["id"])
                    acked += 1
                else:
                    self.fail(row["id"], now_epoch=now_epoch)
                    failed += 1
        return {"acked": acked, "failed": failed, "rejected": len(self.rejected)}
