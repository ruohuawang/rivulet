"""V3 Timer：once / interval / daily_local（IANA timezone）+ DST 与 misfire（第05章）。

- interval 最小 60s；默认 COALESCE，SKIP 丢弃过期触发，CATCH_UP 最多 3 次。
- 定时触发 ID 由 timer_id + scheduled_at 确定；触发记录、Inbox 插入、
  next_due_at 更新同事务。
- 夏令时不存在时刻移至下一有效时刻，重复时刻取首次；测试时钟跳变。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from rivulet.always_on import contracts as c
from rivulet.always_on.inbox import Inbox
from rivulet.always_on.store import V3Store

MISFIRE_COALESCE = "COALESCE"
MISFIRE_SKIP = "SKIP"
MISFIRE_CATCH_UP = "CATCH_UP"
MAX_CATCH_UP = 3
MIN_INTERVAL_S = 60.0


def _dt(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _resolve_local(naive: datetime, tz: ZoneInfo) -> datetime:
    """DST 不存在时刻移至下一有效时刻；重复时刻取首次（fold=0）。"""
    aware = naive.replace(tzinfo=tz, fold=0)
    # 往返 UTC 检测间隙（gap）：本地时刻映射后偏移发生变化
    utc = aware.astimezone(timezone.utc)
    back = utc.astimezone(tz)
    if back.replace(tzinfo=None) != naive:
        # 向前推进 1 分钟直到有效
        for minute in range(1, 181):
            cand = naive + timedelta(minutes=minute)
            a = cand.replace(tzinfo=tz, fold=0)
            if a.astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None) == cand:
                return a.astimezone(timezone.utc)
    return utc


def next_due(schedule: dict, after: datetime, *, now: Optional[datetime] = None) -> Optional[datetime]:
    """按 schedule 计算 after 之后的下一触发时刻（UTC）。"""
    kind = str(schedule.get("kind", "once"))
    tz = ZoneInfo(str(schedule.get("timezone", "UTC")))
    now = now or after
    if kind == "once":
        due = _dt(str(schedule.get("at", ""))) if schedule.get("at") else None
        return due if due and due > after else None
    if kind == "interval":
        secs = max(MIN_INTERVAL_S, float(schedule.get("interval_s", MIN_INTERVAL_S)))
        step = timedelta(seconds=secs)
        base = _dt(str(schedule.get("start_at", ""))) if schedule.get("start_at") else after
        if base > after:
            return base
        due = base + step
        while due <= after:
            due += step
        return due
    if kind == "daily_local":
        hh, mm = (int(x) for x in str(schedule.get("time", "09:00")).split(":")[:2])
        local_after = after.astimezone(tz)
        cursor = local_after.replace(hour=hh, minute=mm, second=0, microsecond=0, fold=0)
        if cursor <= local_after:
            cursor += timedelta(days=1)
        due = _resolve_local(cursor.replace(tzinfo=None), tz)
        return due if due > after else None
    return None


class TimerService:
    def __init__(self, store: V3Store, inbox: Inbox, *, clock: Optional[c.Clock] = None):
        self.store = store
        self.inbox = inbox
        self.clock = clock or store.clock

    def create(self, *, schedule: dict, intent_id: str = "", task_id: Optional[str] = None,
               misfire: str = MISFIRE_COALESCE, timer_id: str = "", _tx=None) -> dict:
        if str(schedule.get("kind", "once")) == "interval":
            if float(schedule.get("interval_s", MIN_INTERVAL_S)) < MIN_INTERVAL_S:
                raise c.ValidationError("interval 最小 60s")
        if misfire not in (MISFIRE_COALESCE, MISFIRE_SKIP, MISFIRE_CATCH_UP):
            raise c.ValidationError(f"非法 misfire: {misfire}")
        now = _dt(self.clock.iso())
        due = next_due(schedule, now, now=now)
        if timer_id:
            self.store.upsert_source(source_id=f"timer:{timer_id}", kind="timer.fire",
                                     enabled=True, _tx=_tx)
        return self.store.upsert_timer(
            timer_id=timer_id, intent_id=intent_id, task_id=task_id,
            schedule=schedule, next_due_at=_iso(due) if due else "",
            misfire=misfire, enabled=bool(due), _tx=_tx)

    def fire_due(self, *, now_iso: Optional[str] = None) -> List[dict]:
        """处理所有到期 timer；触发记录 + Inbox 插入 + next_due_at 更新在同一次提交中。"""
        now_text = now_iso or self.clock.iso()
        now_dt = _dt(now_text)
        fired: List[dict] = []
        for timer in self.store.list_timers():
            due_text = timer["next_due_at"]
            if not due_text:
                continue
            due_dt = _dt(due_text)
            if due_dt > now_dt:
                continue
            schedule = __import__("json").loads(timer["schedule_json"])
            misfire = timer["misfire"]
            # 计算过期触发次数（CATCH_UP 最多 3 次；COALESCE 合并为 1 次；SKIP 丢弃）
            if misfire == MISFIRE_SKIP and (now_dt - due_dt) > timedelta(seconds=60):
                due = next_due(schedule, now_dt, now=now_dt)
                self.store.upsert_timer(timer_id=timer["id"],
                                        schedule=schedule,
                                        next_due_at=_iso(due) if due else "",
                                        misfire=misfire, enabled=bool(due),
                                        expected_version=int(timer["version"]))
                continue
            misses = 1
            if misfire == MISFIRE_CATCH_UP and str(schedule.get("kind")) == "interval":
                step = timedelta(seconds=max(MIN_INTERVAL_S, float(schedule.get("interval_s", 60))))
                misses = min(MAX_CATCH_UP, max(1, int((now_dt - due_dt) // step) + 1))
            cursor = due_dt
            is_interval = str(schedule.get("kind")) == "interval"
            step = timedelta(seconds=max(MIN_INTERVAL_S, float(schedule.get("interval_s", 60)))) \
                if is_interval else timedelta(days=1)
            next_at = next_due(schedule, now_dt, now=now_dt)
            next_text = _iso(next_at) if next_at else ""
            for i in range(misses):
                sched_text = _iso(cursor)
                cur_timer = self.store.get_timer(timer["id"])
                if cur_timer is None:
                    break
                if self.store.read_one("SELECT 1 FROM v3_sources WHERE id=?",
                                       (f"timer:{timer['id']}",)) is None:
                    self.store.upsert_source(source_id=f"timer:{timer['id']}",
                                             kind="timer.fire", enabled=True)
                is_last = (i == misses - 1)
                row = self.store.fire_timer_atomic(
                    timer_id=timer["id"], scheduled_at=sched_text,
                    source_id=f"timer:{timer['id']}",
                    external_id=f"{timer['id']}@{sched_text}",
                    payload={"timer_id": timer["id"], "scheduled_at": sched_text,
                             "intent_id": timer["intent_id"], "task_id": timer["task_id"],
                             "text": str(schedule.get("text") or schedule.get("goal")
                                         or f"timer:{timer['id']} trigger {sched_text}"),
                             "occurrence": i},
                    next_due_at=(next_text if is_last else _iso(cursor + step)),
                    schedule=schedule, misfire=misfire,
                    enabled=bool(next_at) if is_last else True,
                    expected_version=int(cur_timer["version"]))
                if row is not None:
                    fired.append(row)
                cursor += step
        return fired
