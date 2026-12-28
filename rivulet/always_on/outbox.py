"""V3 Outbox：与任务状态同事务入队、去重、静默时段、退避与 UNKNOWN（第07章）。

dedup_key = task_id + event_type + logical_revision；默认仅本地 Qt 通知和工作台；
INFO 聚合每 30 分钟，ACTION_REQUIRED / CRITICAL 立即；普通通知每小时最多 5 条，
静默时段 22:00–08:00（审批可见但不重复弹窗）；外部渠道默认关闭；失败退避
5/30/120s，超过 3 次 FAILED；外部未知结果标记 UNKNOWN，不盲目重发。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Callable, List, Optional

from rivulet.always_on import contracts as c
from rivulet.always_on.store import V3Store

INFO = "INFO"
ACTION_REQUIRED = "ACTION_REQUIRED"
CRITICAL = "CRITICAL"
BACKOFF_S = (5.0, 30.0, 120.0)
QUIET_START_H = 22
QUIET_END_H = 8


class OutboxService:
    def __init__(self, store: V3Store, *, sink: Optional[Callable[[dict], object]] = None,
                 clock: Optional[c.Clock] = None):
        self.store = store
        self.sink = sink
        self.clock = clock or store.clock

    @staticmethod
    def dedup_key(task_id: str, event_type: str, logical_revision: int) -> str:
        return f"{task_id}:{event_type}:{int(logical_revision)}"

    def enqueue(self, *, task_id: str, event_type: str,
                logical_revision: int, severity: str = INFO,
                payload: Optional[dict] = None, channel: str = "local_qt") -> Optional[dict]:
        if channel != "local_qt" and not self.store.read_one(
                "SELECT 1 FROM v3_sources WHERE id='external_outbox_enabled' AND enabled=1"):
            channel = "local_qt"  # 外部渠道默认关闭
        key = self.dedup_key(task_id, event_type, logical_revision)
        now = self.clock.iso()
        due = now
        if severity == INFO:
            due = c.iso_from_epoch(self.clock.epoch() + 30 * 60)
        row = self.store.enqueue_outbox(
            task_id=task_id, dedup_key=key, channel=channel, severity=severity,
            payload={"event_type": event_type, "logical_revision": logical_revision,
                     **(payload or {})}, next_due_at=due)
        return row

    def is_quiet(self, *, now: Optional[datetime] = None) -> bool:
        dt = now or datetime.now(timezone.utc)
        h = dt.hour
        return h >= QUIET_START_H or h < QUIET_END_H

    def deliver(self, *, now_iso: Optional[str] = None,
                sink: Optional[Callable[[dict], object]] = None,
                should_stop: Optional[Callable[[], bool]] = None) -> dict:
        fn = sink or self.sink
        now = now_iso or self.clock.iso()
        dt = datetime.fromisoformat(now.replace("Z", "+00:00"))
        rows = self.store.list_outbox(states=("PENDING", "FAILED"), limit=200)
        delivered, deferred, failed, unknown, suppressed = 0, 0, 0, 0, 0
        hour_prefix = now[:13]
        hourly = [r for r in self.store.list_outbox(states=("SENT",), limit=1000)
                  if r["updated_at"].startswith(hour_prefix)]
        for r in rows:
            if should_stop is not None and should_stop():
                break
            if r["next_due_at"] and r["next_due_at"] > now:
                deferred += 1
                continue
            severity = r["severity"]
            if severity == INFO and self.is_quiet(now=dt):
                deferred += 1
                continue
            if severity == INFO and len(hourly) >= 5:
                suppressed += 1
                continue
            attempts = int(r["attempts"])
            if attempts >= 3:
                self.store.update_outbox(r["id"], state="FAILED")
                failed += 1
                continue
            if fn is None:
                deferred += 1
                continue
            if should_stop is not None and should_stop():
                break
            try:
                result = fn(r)
            except Exception:
                result = None
            if result == "unknown":
                self.store.update_outbox(r["id"], state="UNKNOWN",
                                         attempts=attempts + 1)
                unknown += 1
            elif result is None or result is False:
                backoff = BACKOFF_S[min(attempts, len(BACKOFF_S) - 1)]
                nxt = c.iso_from_epoch(self.clock.epoch() + backoff)
                self.store.update_outbox(r["id"], state="FAILED",
                                         attempts=attempts + 1, next_due_at=nxt)
                failed += 1
            else:
                self.store.update_outbox(r["id"], state="SENT",
                                         attempts=attempts + 1, next_due_at="")
                hourly.append(r)
                delivered += 1
        return {"delivered": delivered, "deferred": deferred, "failed": failed,
                "unknown": unknown, "suppressed": suppressed}
