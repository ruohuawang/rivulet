"""V3 Scheduler：持久待运行队列 + 单协调器 + 有界 Run worker（第02/05/06章，H08/H09/H10）。

- 默认两个 Run worker（workers 上限 2），CUA 全局最多一个；跨进程桌面操作沿用 OS 互斥。
- Inbox → Admission Decision → Task → Queue → Inbox ACK 在同一 Store 事务原子提交，
  崩溃或 ACK 失败整体回滚不丢事件；持久队列 v3_task_queue 跨重启保留并在启动时扫描。
- 任务入队前固定 ProviderHandle 快照；运行中不读取可变全局 provider。
- H08：cancel 通过 CancelToken 线性化取消并关闭旧活跃 Run；pause 保存 checkpoint 并
  挂起旧 Run 释放 worker；resume 创建新 Run 并真实调度；终态不可逆（完成后绝不覆盖 DB 终态）。
- H09：RUNNING / DRAINING / STOPPED；stop 后拒绝新派发；join 超时返回 DRAINING 且保留
  Store/Journal/租约；worker finally 在停止时不拉起新 pending 任务。
"""
from __future__ import annotations

import json
import threading
import time
from typing import Callable, Dict, List, Optional

from rivulet.always_on import contracts as c
from rivulet.always_on.admission import Admission
from rivulet.always_on.checkpoint import CheckpointService
from rivulet.always_on.inbox import Inbox
from rivulet.always_on.store import V3Store
from rivulet.always_on.timers import TimerService
from rivulet.effects.cancel import CancelToken


class TaskControl:
    """单个运行中 Task 的取消/暂停控制句柄（跨线程线程安全）。"""

    def __init__(self):
        self.cancel_token = CancelToken()
        self._lock = threading.Lock()
        self._pause = False
        self.pause_event = threading.Event()

    @property
    def pause_requested(self) -> bool:
        with self._lock:
            return self._pause

    def request_pause(self) -> None:
        with self._lock:
            self._pause = True
            self.pause_event.set()

    def request_cancel(self) -> None:
        self.cancel_token.cancel()


class Scheduler:
    def __init__(self, *, store: V3Store, inbox: Inbox, timers: TimerService,
                 admission: Admission, checkpoints: CheckpointService,
                 provider_snapshot: Optional[dict] = None,
                 execute_run: Optional[Callable[[dict], dict]] = None,
                 workers: int = 2, poll_interval_s: float = 0.2,
                 reconcile_pending=None, budget=None, workflow=None):
        self.store = store
        self.inbox = inbox
        self.timers = timers
        self.admission = admission
        self.checkpoints = checkpoints
        self.workflow = workflow
        self.provider_snapshot = dict(provider_snapshot or {})
        self.budget = budget or c.Budget()
        self.execute_run = execute_run
        self.workers = max(1, min(2, int(workers)))
        self.poll_interval_s = float(poll_interval_s)
        self.reconcile_pending = reconcile_pending  # 可选：恢复前 Effect reconcile 回调
        self.owner_id = f"sched-{c.new_id()[:8]}"
        self._cond = threading.Condition()
        self._tick_lock = threading.Lock()
        self._lifecycle = "NEW"  # NEW -> RUNNING -> DRAINING -> STOPPED
        self._stop = threading.Event()
        self._coord_thread: Optional[threading.Thread] = None
        self._cua_lock = threading.Lock()
        self._active_runs: Dict[str, threading.Thread] = {}
        self._sync_runs: Dict[str, threading.Thread] = {}
        self._pending: List[str] = []
        self._controls: Dict[str, TaskControl] = {}
        self._task_locks: Dict[str, threading.Lock] = {}
        self._task_locks_lock = threading.Lock()
        self.processed_events = 0
        self.idle_model_calls = 0
        self.last_error: str = ""

    # ── 生命周期（H09）─────────────────────────────────────────────
    @property
    def state(self) -> str:
        with self._cond:
            return self._lifecycle

    @property
    def lifecycle(self) -> str:
        return self.state

    def notify(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def recover(self) -> int:
        """重启恢复：旧活跃 Run 标记 INTERRUPTED；非终态任务回 QUEUED 入持久队列。"""
        if self.reconcile_pending is not None:
            try:
                self.reconcile_pending()
            except Exception as e:
                self.last_error = f"reconcile_pending: {type(e).__name__}: {e}"
        rows = self.store.interrupt_running_runs()
        now = self.store.clock.iso()
        # 过期队列租约回收到 QUEUED
        with self.store.transaction() as tx:
            tx.execute(
                "UPDATE v3_task_queue SET state='QUEUED',lease_owner='',lease_until='',"
                "updated_at=?,version=version+1 WHERE state='CLAIMED' AND lease_until!='' AND lease_until<?",
                (now, now))
        for r in rows:
            tid = r["task_id"]
            t = self.store.get_task(tid)
            if t is not None and t["state"] not in c.TASK_TERMINAL:
                if t["state"] in (c.TASK_RUNNING, c.TASK_QUEUED):
                    self.store.update_task(tid, state=c.TASK_QUEUED)
                    self.store.enqueue_task_queue(tid, priority=int(t["priority"]))
        # H10：启动扫描所有可运行 Task（覆盖已建 Task 但尚未创建 Run 即崩溃的窗口）
        for t in self.store.list_tasks(limit=5000):
            if t["state"] == c.TASK_QUEUED:
                self.store.enqueue_task_queue(t["id"], priority=int(t["priority"]))
        self.notify()
        return len(rows)

    def start(self) -> None:
        with self._cond:
            if self._lifecycle == "RUNNING" and self._coord_thread is not None and self._coord_thread.is_alive():
                return
            if self._lifecycle in ("DRAINING", "STOPPED"):
                raise RuntimeError(f"Scheduler 已停止（{self._lifecycle}），不可重启同一实例")
            self._lifecycle = "RUNNING"
            self._stop.clear()
        self.recover()
        # 启动扫描持久待运行队列
        self._pump_persistent_queue()
        self._coord_thread = threading.Thread(target=self._coordinate, name="v3-scheduler", daemon=True)
        self._coord_thread.start()
        self.notify()

    def stop(self, *, timeout: float = 5.0) -> str:
        """进入 DRAINING，停止新准入/新派发并等待 worker 退出；超时保留资源返回 DRAINING。"""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            if self._lifecycle == "STOPPED":
                return "STOPPED"
            first = self._lifecycle != "DRAINING"
            self._lifecycle = "DRAINING"
            self._stop.set()
            # 尚未启动的 pending 线程不再拉起；正在运行的 worker 协作完成/检查 cancel
            self._pending.clear()
            self._cond.notify_all()
        if first:
            # 通知在途 worker 检查点收尾（不强制打断不可中断外部调用，由 join 超时体现 DRAINING）
            with self._task_locks_lock:
                controls = list(self._controls.values())
            for ctrl in controls:
                try:
                    ctrl.request_pause()
                except Exception:
                    pass
        coord = self._coord_thread
        if coord is not None and coord is not threading.current_thread():
            coord.join(max(0.0, deadline - time.monotonic()))
            if not coord.is_alive():
                self._coord_thread = None
        self._join_workers(max(0.0, deadline - time.monotonic()))
        with self._cond:
            alive = [t for t in self._active_runs.values() if t.is_alive()]
            alive += [t for t in self._sync_runs.values() if t.is_alive()]
            if self._coord_thread is None and not alive:
                self._lifecycle = "STOPPED"
            else:
                self._lifecycle = "DRAINING"
            return self._lifecycle

    def _join_workers(self, timeout: float) -> None:
        deadline = time.monotonic() + max(0.0, timeout)
        cur = threading.current_thread()
        threads = list(self._active_runs.values()) + list(self._sync_runs.values())
        for t in threads:
            if t is cur or not t.is_alive():
                continue
            t.join(max(0.0, deadline - time.monotonic()))

    def join(self, timeout: float = 5.0) -> str:
        """等待运行线程退出（不改变准入状态）；超时返回 DRAINING 且不关闭资源。"""
        deadline = time.monotonic() + max(0.0, float(timeout))
        coord = self._coord_thread
        if coord is not None and coord is not threading.current_thread() and self._stop.is_set():
            coord.join(max(0.0, deadline - time.monotonic()))
            if not coord.is_alive():
                self._coord_thread = None
        self._join_workers(max(0.0, deadline - time.monotonic()))
        with self._cond:
            alive = [t for t in self._active_runs.values() if t.is_alive()]
            alive += [t for t in self._sync_runs.values() if t.is_alive()]
            if not alive and (self._coord_thread is None or not self._coord_thread.is_alive()):
                if self._lifecycle == "DRAINING":
                    self._lifecycle = "STOPPED"
            elif time.monotonic() >= deadline:
                return "DRAINING"
            return self._lifecycle if self._lifecycle != "NEW" else "RUNNING"

    def _next_due_wait(self) -> float:
        timers = self.store.list_timers()
        if not timers:
            return self.poll_interval_s
        now = self.store.clock.epoch()
        due = min((c.epoch_from_iso(t["next_due_at"]) for t in timers if t["next_due_at"]), default=now)
        return max(0.01, min(self.poll_interval_s, max(0.0, due - now)))

    def _coordinate(self) -> None:
        while not self._stop.is_set():
            with self._cond:
                self._cond.wait(timeout=self._next_due_wait())
            if self._stop.is_set():
                break
            try:
                self.tick()
                self._pump_persistent_queue()
            except Exception as e:
                self.last_error = f"{type(e).__name__}: {e}"

    # ── 事件准入（原子 Decision+Task+Queue+ACK）────────────────────
    def tick(self) -> dict:
        with self._tick_lock:
            return self._tick_locked()

    def reserve_idle_shutdown(self) -> bool:
        """Fence scheduler admission if there is no active or queued work."""
        if not self._tick_lock.acquire(blocking=False):
            return False
        try:
            with self._cond:
                if (self._lifecycle != "RUNNING" or self._pending
                        or any(t.is_alive() for t in self._active_runs.values())
                        or any(t.is_alive() for t in self._sync_runs.values())):
                    return False
                if self.store.list_task_queue(states=("QUEUED", "RUNNING")):
                    return False
                self._lifecycle = "DRAINING"
                self._stop.set()
                self._cond.notify_all()
                return True
        finally:
            self._tick_lock.release()

    def _tick_locked(self) -> dict:
        """单步协调：触发到期 Timer → 领取公平 Inbox → 准入 → 原子落库 ACK → 分派 Run。"""
        with self._cond:
            if self._lifecycle in ("DRAINING", "STOPPED"):
                return {"fired": 0, "claimed": 0, "admitted": 0, "state": self._lifecycle}
        fired = self.timers.fire_due()
        claimed = self.inbox.claim()
        admitted = 0
        for ev in claimed:
            tid = ""
            ok_commit = False
            try:
                payload = ev.get("payload") or {}
                intent_id = str(payload.get("intent_id") or "")
                if not intent_id:
                    # H11：显式订阅绑定 StandingIntent（来源自己不携带授权）
                    active_subs = [
                        s for s in self.store.list_subscriptions(
                            source_id=str(ev.get("source_id") or ""))
                        if int(s["context_only"]) == 0 and s.get("intent_id")]
                    if active_subs:
                        intent_id = str(active_subs[0]["intent_id"])
                ev_id = str(ev["id"])
                with self.store.transaction() as tx:
                    # H10：崩溃发生在 Task 已提交但 ACK 之前 → 通过 origin_inbox_id 复用原 Task
                    # 并补 ACK + 入队，绝不重复创建第二个 Task
                    existing = tx.one("SELECT id,priority FROM v3_tasks WHERE origin_inbox_id=?",
                                      (ev_id,)) if ev_id else None
                    if existing is not None:
                        tid = existing["id"]
                        self.store.enqueue_task_queue(tid, priority=int(existing["priority"]), _tx=tx)
                        self.inbox.ack(ev_id, _tx=tx)
                    else:
                        dec = self.admission.evaluate(event=ev, intent_id=intent_id, _tx=tx)
                        if dec["outcome"] == c.ADMISSION_ACCEPT:
                            auth = dec.get("authorization") or {}
                            mand = (c.Mandate.from_dict(auth.get("mandate"))
                                    if auth.get("mandate") else c.Mandate())
                            task = self.store.create_task(
                                goal=str(payload.get("text") or payload.get("goal") or ""),
                                priority=int(ev.get("priority", c.PRIORITY_OBSERVATION)),
                                thread_key=str(payload.get("thread_key", "")),
                                intent_id=(intent_id or None), mandate=mand,
                                origin_inbox_id=ev_id,
                                mandate_id=str(auth.get("snapshot_id") or ""), _tx=tx)
                            tid = task["id"]
                            self.store.enqueue_task_queue(tid, priority=int(task["priority"]), _tx=tx)
                        self.inbox.ack(ev["id"], _tx=tx)
                    ok_commit = True
            except Exception as e:
                self.last_error = f"{type(e).__name__}: {e}"
                try:
                    self.inbox.fail(ev["id"])
                except Exception:
                    pass
            if ok_commit:
                self.processed_events += 1
                if tid:
                    self._dispatch(tid)
                    admitted += 1
        self._pump_pending()
        return {"fired": len(fired), "claimed": len(claimed), "admitted": admitted}

    def _pump_persistent_queue(self) -> None:
        """从持久队列恢复/补充排队任务（进程重启或新入队）。"""
        with self._cond:
            if self._lifecycle in ("DRAINING", "STOPPED"):
                return
        try:
            rows = self.store.list_task_queue(states=("QUEUED",))
        except Exception:
            return
        for r in rows:
            if r.get("task_state") in (c.TASK_QUEUED, c.TASK_RUNNING):
                self._dispatch(r["task_id"])

    # ── 提交、派发、执行 ────────────────────────────────────────────
    def submit_task(self, *, goal: str, mandate: Optional[c.Mandate] = None,
                    priority: int = c.PRIORITY_USER, intent_id: Optional[str] = None,
                    wait: bool = False, timeout: float = 10.0, _tx=None) -> dict:
        if _tx is not None:
            auth = self.admission.build_user_authorization(mandate=mandate, _tx=_tx)
            task = self.store.create_task(
                goal=goal, mandate=mandate, priority=priority, intent_id=intent_id,
                mandate_id=auth["snapshot_id"], _tx=_tx)
            self.store.enqueue_task_queue(task["id"], priority=priority, _tx=_tx)
            # 外层事务提交后由调用方 after_commit 派发（回滚绝不产生幽灵派发）
            return task
        with self.store.transaction() as tx:
            auth = self.admission.build_user_authorization(mandate=mandate, _tx=tx)
            task = self.store.create_task(goal=goal, mandate=mandate, priority=priority,
                                          intent_id=intent_id, mandate_id=auth["snapshot_id"], _tx=tx)
            self.store.enqueue_task_queue(task["id"], priority=priority, _tx=tx)
        if wait:
            self._run_task_and_wait(task["id"], timeout=timeout)
        else:
            self._dispatch(task["id"])
        return self.store.get_task(task["id"])

    def _task_lock(self, task_id: str) -> threading.Lock:
        with self._task_locks_lock:
            return self._task_locks.setdefault(task_id, threading.Lock())

    def _run_task_and_wait(self, task_id: str, *, timeout: float = 10.0) -> None:
        lock = self._task_lock(task_id)
        got = lock.acquire(timeout=max(0.1, timeout))
        if got:
            try:
                # 若已被后台线程执行至终态，_run_task 会直接返回
                if not self._task_terminal(task_id):
                    self._run_task_locked(task_id)
            finally:
                lock.release()
        else:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline and not self._task_terminal(task_id):
                time.sleep(0.02)

    def _task_terminal(self, task_id: str) -> bool:
        t = self.store.get_task(task_id)
        return bool(t and t["state"] in c.TASK_TERMINAL)

    def _dispatch(self, task_id: str, run_id: str = "") -> None:
        """在不超过 workers 且单 Task 无并行 Run 的前提下启动 worker；其余排队。"""
        with self._cond:
            if self._lifecycle in ("DRAINING", "STOPPED"):
                return
            if task_id in self._sync_runs:
                return
            existing = self._active_runs.get(task_id)
            if existing is not None and existing.is_alive():
                return
            active = [t for t in self._active_runs.values() if t.is_alive()]
            active += [t for t in self._sync_runs.values() if t.is_alive()]
            if len(active) >= self.workers:
                if task_id not in self._pending:
                    self._pending.append(task_id)
                return
            t = threading.Thread(target=self._run_task, args=(task_id, run_id),
                                 name=f"v3-run-{task_id[:8]}", daemon=True)
            self._active_runs[task_id] = t
            t.start()

    def _pump_pending(self) -> None:
        while True:
            with self._cond:
                if self._lifecycle in ("DRAINING", "STOPPED"):
                    self._pending.clear()
                    return
                active = [t for t in self._active_runs.values() if t.is_alive()]
                active += [t for t in self._sync_runs.values() if t.is_alive()]
                if len(active) >= self.workers or not self._pending:
                    return
                nxt = self._pending.pop(0)
            t = self.store.get_task(nxt)
            if t is None or t["state"] in c.TASK_TERMINAL or t["state"] in (c.TASK_PAUSED, c.TASK_WAITING_APPROVAL, c.TASK_WAITING_EVENT):
                continue
            self._dispatch(nxt)

    def run_workflow_sync(self, task_id: str, *, workflow_args: Optional[dict] = None) -> dict:
        """HTTP workflow.run 统一调度入口：同 Task 串行、占用 workers 槽位、绑定可信控制与 Run。"""
        if self.workflow is None:
            raise RuntimeError("workflow service unavailable")
        wf_args = dict(workflow_args or {})
        wf_args.pop("task_id", None)
        with self._cond:
            if self._lifecycle in ("DRAINING", "STOPPED"):
                raise RuntimeError(f"Scheduler 处于 {self._lifecycle}，拒绝 workflow.run")
        # 运行前只读校验冻结绑定/版本/inputs；失败不创建 Run、不改变任务状态
        self.workflow.precheck_run(
            task_id, workflow_id=wf_args.get("workflow_id"),
            revision=wf_args.get("revision"),
            inputs=(wf_args.get("inputs") if "inputs" in wf_args else None))
        task = self.store.get_task(task_id)
        if task is None:
            raise c.ValidationError(f"未知 task: {task_id}")
        if task["state"] in c.TASK_TERMINAL:
            # 终态任务幂等重放：不创建新 Run/控制令牌
            return self.workflow.run(task_id=task_id, **wf_args)

        lock = self._task_lock(task_id)
        lock.acquire()
        try:
            task = self.store.get_task(task_id)
            if task is None:
                raise c.ValidationError(f"未知 task: {task_id}")
            if task["state"] in c.TASK_TERMINAL:
                return self.workflow.run(task_id=task_id, **wf_args)
            control = TaskControl()
            with self._cond:
                while True:
                    if self._lifecycle in ("DRAINING", "STOPPED"):
                        raise RuntimeError(f"Scheduler 处于 {self._lifecycle}，拒绝 workflow.run")
                    if task_id in self._sync_runs:
                        raise c.ConflictError(f"task {task_id} 已有并发 workflow 执行")
                    active = [t for t in self._active_runs.values() if t.is_alive()]
                    active += [t for t in self._sync_runs.values() if t.is_alive()]
                    if len(active) < self.workers:
                        self._sync_runs[task_id] = threading.current_thread()
                        self._controls[task_id] = control
                        break
                    self._cond.wait(timeout=0.05)
            run = None
            try:
                # H03：Run 启动前重新校验授权
                cur_task = self.store.get_task(task_id)
                if cur_task is None:
                    raise c.ValidationError(f"未知 task: {task_id}")
                ok, reason = (self.admission.check_task_authorization(cur_task)
                              if self.admission is not None else (True, "ok"))
                if not ok:
                    with self.store.transaction() as tx:
                        cur = tx.one("SELECT state FROM v3_tasks WHERE id=?", (task_id,))
                        if cur is not None and cur["state"] not in c.TASK_TERMINAL:
                            self.store.update_task(
                                task_id, state=c.TASK_FAILED,
                                completion={"error": reason, "authorization_denied": True}, _tx=tx)
                            self.store.update_task_queue(task_id, state="DONE", _tx=tx)
                    return {"status": "FAILED", "error": reason, "authorization_denied": True,
                            "task_state": self.store.get_task(task_id)["state"]}
                run = self.store.create_run(
                    task_id=task_id, provider_snapshot=self.provider_snapshot,
                    budget=self.budget.to_dict(), trigger_id=f"workflow.run:{task_id}")
                run = self.store.update_run(run["id"], state=c.RUN_RUNNING)
                self.store.update_task_queue(task_id, state="RUNNING", run_id=run["id"])
                cp = self.store.latest_checkpoint(task_id)
                cp_state = {}
                if cp is not None:
                    try:
                        cp_state = json.loads(cp["state_json"] or "{}")
                    except Exception:
                        cp_state = {}
                ctx = {"task": self.store.get_task(task_id), "run": run,
                       "provider_snapshot": self.provider_snapshot,
                       "cancel_token": control.cancel_token, "control": control,
                       "checkpoint_state": cp_state, "workflow_args": wf_args}
                try:
                    if self.execute_run is None:
                        out = {"state": c.TASK_FAILED, "summary": "no RunExecutor configured (H02)"}
                    else:
                        out = self.execute_run(ctx)
                    if not isinstance(out, dict):
                        out = {"state": c.TASK_FAILED,
                               "summary": f"executor returned non-dict {type(out).__name__}"}
                except BaseException as e:
                    try:
                        cur_run = self.store.get_run(run["id"])
                        if cur_run is not None and cur_run["state"] not in c.RUN_TERMINAL:
                            if isinstance(e, Exception):
                                self._finalize_run_tx(task_id, run["id"], c.TASK_FAILED,
                                                      {"summary": f"{type(e).__name__}: {e}"})
                            else:
                                now = self.store.clock.iso()
                                self.store.update_run(run["id"], state="INTERRUPTED",
                                                      outcome="interrupted", ended_at=now)
                    except Exception:
                        pass
                    raise
                raw_state = str(out.get("state") or "")
                if raw_state not in c.TASK_STATES:
                    state = c.TASK_FAILED
                    out = dict(out, summary=f"unrecognized executor state {raw_state!r}; treated as FAILED")
                else:
                    state = raw_state
                # 取消线性化：令牌已取消或 DB 已 CANCELLED 时不得报告 COMPLETED
                db_task = self.store.get_task(task_id)
                if ((control.cancel_token.cancelled
                     or (db_task is not None and db_task["state"] == c.TASK_CANCELLED))
                        and state != c.TASK_CANCELLED):
                    state = c.TASK_CANCELLED
                self._finalize_run_tx(task_id, run["id"], state, out)
                res = out.get("workflow_result")
                if not isinstance(res, dict):
                    res = {"status": state, "summary": str(out.get("summary", ""))}
                return res
            finally:
                with self._cond:
                    self._sync_runs.pop(task_id, None)
                    self._controls.pop(task_id, None)
                    self._cond.notify_all()
                if not self._stop.is_set() and self.state not in ("DRAINING", "STOPPED"):
                    self._pump_pending()
        finally:
            lock.release()

    def _run_task(self, task_id: str, run_id: str = "") -> dict:
        lock = self._task_lock(task_id)
        if not lock.acquire(blocking=False):
            # 已有线程在执行该 Task（单 Task 不并行 Run）
            return self.store.get_task(task_id) or {}
        try:
            return self._run_task_locked(task_id, run_id=run_id)
        finally:
            lock.release()

    def _run_task_locked(self, task_id: str, run_id: str = "") -> dict:
        cur_thread = threading.current_thread()
        control = TaskControl()
        task = self.store.get_task(task_id)
        if task is None:
            self._cleanup_active(task_id, cur_thread)
            return {}
        if task["state"] in c.TASK_TERMINAL:
            self.store.update_task_queue(task_id, state="CANCELLED" if task["state"] == c.TASK_CANCELLED else "DONE")
            self._cleanup_active(task_id, cur_thread)
            return task
        with self._cond:
            self._controls[task_id] = control

        run = None
        try:
            # 显式暂停的任务不被自动 worker 拉起（resume_task 会先把状态改为 QUEUED）
            if task["state"] == c.TASK_PAUSED and not run_id:
                self.store.update_task_queue(task_id, state="PAUSED")
                return task
            # H09：停止/排水中不启动新的 Run（未开始运行的任务保留 QUEUED 到下次启动）
            if self._lifecycle in ("DRAINING", "STOPPED"):
                self.store.update_task_queue(task_id, state="QUEUED")
                return self.store.get_task(task_id)

            # H03：Run 启动前重新校验授权
            ok, reason = self.admission.check_task_authorization(task)
            if not ok:
                with self.store.transaction() as tx:
                    cur = tx.one("SELECT state FROM v3_tasks WHERE id=?", (task_id,))
                    if cur and cur["state"] not in c.TASK_TERMINAL:
                        self.store.update_task(task_id, state=c.TASK_FAILED,
                                               completion={"error": reason, "authorization_denied": True}, _tx=tx)
                        self.store.update_task_queue(task_id, state="DONE", _tx=tx)
                return self.store.get_task(task_id) or {}

            # H10：租约/CAS 领取持久队列行（配合单 Task 锁与活跃 Run 唯一索引保证单 Run）
            try:
                self.store.enqueue_task_queue(task_id, priority=int(task.get("priority") or 0))
                self.store.claim_task_queue(task_id, owner=self.owner_id)
            except Exception:
                pass

            # 复用已预创建的 CREATED Run（resume_task / checkpoints.resume）或创建新 Run
            if run_id:
                run = self.store.get_run(run_id)
            if run is None:
                run = self.store.read_one(
                    "SELECT * FROM v3_runs WHERE task_id=? AND state='CREATED' ORDER BY ordinal DESC LIMIT 1",
                    (task_id,))
            if run is None:
                try:
                    run = self.store.create_run(task_id=task_id,
                                                provider_snapshot=self.provider_snapshot,
                                                budget=self.budget.to_dict())
                except c.ConflictError:
                    return self.store.get_task(task_id) or {}
            if run["state"] == c.RUN_CREATED:
                run = self.store.update_run(run["id"], state=c.RUN_RUNNING)
            self.store.update_task_queue(task_id, state="RUNNING", run_id=run["id"])

            cp = self.store.latest_checkpoint(task_id)
            cp_state = {}
            if cp is not None:
                try:
                    cp_state = json.loads(cp["state_json"] or "{}")
                except Exception:
                    cp_state = {}

            try:
                if self.execute_run is None:
                    out = {"state": c.TASK_FAILED, "summary": "no RunExecutor configured (H02)"}
                else:
                    out = self.execute_run({"task": task, "run": run,
                                            "provider_snapshot": self.provider_snapshot,
                                            "cancel_token": control.cancel_token,
                                            "control": control, "checkpoint_state": cp_state})
                if not isinstance(out, dict):
                    out = {"state": c.TASK_FAILED, "summary": f"executor returned non-dict {type(out).__name__}"}
            except Exception as e:
                out = {"state": c.TASK_FAILED, "summary": f"{type(e).__name__}: {e}"}

            raw_state = str(out.get("state") or "")
            if raw_state not in c.TASK_STATES:
                state = c.TASK_FAILED
                out = dict(out, summary=f"unrecognized executor state {raw_state!r}; treated as FAILED")
            else:
                state = raw_state
            # 取消信号线性化：已请求取消则不得报告 COMPLETED
            if control.cancel_token.cancelled and state != c.TASK_CANCELLED:
                state = c.TASK_CANCELLED

            self._finalize_run_tx(task_id, run["id"], state, out)
        except Exception as e:
            self.last_error = f"run {task_id}: {type(e).__name__}: {e}"
            try:
                self._finalize_run_tx(task_id, run["id"] if run else "", c.TASK_FAILED,
                                      {"summary": f"{type(e).__name__}: {e}"})
            except Exception:
                pass
        finally:
            with self._cond:
                self._controls.pop(task_id, None)
            self._cleanup_active(task_id, cur_thread)

        return self.store.get_task(task_id) or {}

    def _cleanup_active(self, task_id: str, thread: threading.Thread) -> None:
        with self._cond:
            entry = self._active_runs.get(task_id)
            if entry is None or entry is thread or not entry.is_alive():
                self._active_runs.pop(task_id, None)
        self.notify()
        # 非停止状态下继续调度 _pending；停止时绝不拉起 pending（H09）
        if not self._stop.is_set() and self.state not in ("DRAINING", "STOPPED"):
            self._pump_pending()

    def _finalize_run_tx(self, task_id: str, run_id: str, state: str, out: dict) -> None:
        run_state = (c.RUN_SUCCEEDED if state == c.TASK_COMPLETED else
                     c.RUN_CANCELLED if state == c.TASK_CANCELLED else
                     c.RUN_SUSPENDED if state in (c.TASK_WAITING_APPROVAL, c.TASK_PAUSED, c.TASK_WAITING_EVENT) else
                     c.RUN_FAILED)
        with self.store.transaction() as tx:
            cur_task = tx.one("SELECT * FROM v3_tasks WHERE id=?", (task_id,))
            cur_run = tx.one("SELECT * FROM v3_runs WHERE id=?", (run_id,)) if run_id else None
            now = self.store.clock.iso()
            # 1) Run 终态：若并发 cancel_task 已关闭则不改写
            if cur_run is not None and cur_run["state"] not in c.RUN_TERMINAL:
                bu = out.get("budget_used")
                tx.execute(
                    "UPDATE v3_runs SET state=?,outcome=?,budget_used_json=?,started_at=?,"
                    "ended_at=?,updated_at=?,version=version+1 WHERE id=? AND state NOT IN "
                    "('SUCCEEDED','SUSPENDED','FAILED','CANCELLED','INTERRUPTED')",
                    (run_state, str(out.get("summary", ""))[:4000],
                     c.canonical_json(bu) if bu is not None else (cur_run["budget_used_json"] or "{}"),
                     cur_run["started_at"] or now, now, now, run_id))
            # 2) Task 状态：DB 已终态绝不覆盖（H08）
            if cur_task is None or cur_task["state"] in c.TASK_TERMINAL:
                self.store.update_task_queue(
                    task_id, state="CANCELLED" if (cur_task and cur_task["state"] == c.TASK_CANCELLED) else "DONE",
                    _tx=tx)
                tx.emit("task.run_closed", task_id=task_id, run_id=run_id, state=state)
                return

            budget_used = out.get("budget_used")
            cp_state = out.get("checkpoint") if isinstance(out.get("checkpoint"), dict) else {
                "summary": str(out.get("summary", ""))[:2000],
                "state": state,
            }
            if state in (c.TASK_PAUSED, c.TASK_WAITING_APPROVAL):
                if run_id:
                    self.checkpoints.suspend(
                        task_id=task_id, run_id=run_id,
                        next_step=str(out.get("next_step") or "resume"),
                        state=cp_state, waiting=state, _tx=tx)
                else:
                    self.store.update_task(task_id, state=state, _tx=tx)
                if budget_used is not None:
                    self.store.update_task(task_id, budget_used=budget_used, _tx=tx)
                self.store.update_task_queue(task_id, state="PAUSED", run_id=run_id, _tx=tx)
            elif state in (c.TASK_QUEUED, c.TASK_WAITING_EVENT):
                self.store.update_task(task_id, state=state, budget_used=budget_used, _tx=tx)
                self.store.update_task_queue(task_id, state=("QUEUED" if state == c.TASK_QUEUED else "PAUSED"),
                                             run_id=run_id, _tx=tx)
            else:
                comp = dict(out) if state in c.TASK_TERMINAL else None
                comp.pop("checkpoint", None) if comp else None
                self.store.update_task(task_id, state=state, completion=comp,
                                       budget_used=budget_used, _tx=tx)
                self.store.update_task_queue(
                    task_id, state="CANCELLED" if state == c.TASK_CANCELLED else "DONE",
                    run_id=run_id, _tx=tx)
                # 事务边界：Task 终态 + Run 终态 + Outbox 入队同一事务（第04章）
                severity = "ACTION_REQUIRED" if state in (c.TASK_FAILED, c.TASK_WAITING_APPROVAL) else "INFO"
                due = now if severity == "ACTION_REQUIRED" else c.iso_from_epoch(self.store.clock.epoch() + 30 * 60)
                self.store.enqueue_outbox(
                    task_id=task_id, dedup_key=f"{task_id}:task.{state.lower()}:{int(cur_task['version']) + 1}",
                    channel="local_qt", severity=severity,
                    payload={"event_type": f"task.{state.lower()}", "logical_revision": int(cur_task["version"]) + 1,
                             "state": state, "summary": str(out.get("summary", ""))[:1000]},
                    next_due_at=due, _tx=tx)
            tx.emit("task.terminal" if state in c.TASK_TERMINAL else "task.state.changed",
                    task_id=task_id, run_id=run_id, state=state)

    # ── H08：Pause / Cancel / Resume ────────────────────────────────
    def pause_task(self, task_id: str, *, expected_version: Optional[int] = None, _tx=None) -> dict:
        with self.store._use_tx(_tx) as tx:
            cur = tx.one("SELECT * FROM v3_tasks WHERE id=?", (task_id,))
            if cur is None:
                raise c.ValidationError(f"未知 task: {task_id}")
            if cur["state"] in c.TASK_TERMINAL:
                raise c.ConflictError("终态不可逆，不能暂停已终态任务")
            if expected_version is not None:
                c.check_version(expected_version, int(cur["version"]))
            with self._cond:
                ctrl = self._controls.get(task_id)
            if ctrl is not None:
                if _tx is None:
                    ctrl.request_pause()
                # worker 在下一协作边界写 checkpoint 并 SUSPEND 旧 Run
                self.store.update_task_queue(task_id, state="PAUSED", _tx=tx)
                if cur["state"] == c.TASK_QUEUED:
                    self.store.update_task(task_id, state=c.TASK_PAUSED,
                                           expected_version=expected_version, _tx=tx)
            else:
                self.store.update_task(task_id, state=c.TASK_PAUSED,
                                       expected_version=expected_version, _tx=tx)
                self.store.update_task_queue(task_id, state="PAUSED", _tx=tx)
        return self.store.get_task(task_id)

    def cancel_task(self, task_id: str, *, expected_version: Optional[int] = None, _tx=None) -> dict:
        with self.store._use_tx(_tx) as tx:
            cur = tx.one("SELECT * FROM v3_tasks WHERE id=?", (task_id,))
            if cur is None:
                raise c.ValidationError(f"未知 task: {task_id}")
            if expected_version is not None:
                c.check_version(expected_version, int(cur["version"]))
            if cur["state"] == c.TASK_CANCELLED:
                return self.store.get_task(task_id)
            if cur["state"] in c.TASK_TERMINAL:
                raise c.ConflictError("终态不可逆；已终态任务不可再取消")
            with self._cond:
                ctrl = self._controls.get(task_id)
            if ctrl is not None and _tx is None:
                ctrl.request_cancel()  # 先信号取消令牌，再持久终态（_tx 模式由外层 after_commit 信号）
            now = self.store.clock.iso()
            latest = tx.one("SELECT id FROM v3_runs WHERE task_id=? ORDER BY ordinal DESC LIMIT 1",
                            (task_id,))
            latest_id = (latest or {}).get("id") or ""
            tx.execute(
                "UPDATE v3_runs SET state='CANCELLED',outcome='cancelled',ended_at=?,"
                "updated_at=?,version=version+1 WHERE task_id=? AND (state IN ('CREATED','RUNNING') "
                "OR (state='SUSPENDED' AND id=?))",
                (now, now, task_id, latest_id))
            self.store.update_task(task_id, state=c.TASK_CANCELLED, expected_version=int(cur["version"]), _tx=tx)
            self.store.update_task_queue(task_id, state="CANCELLED", _tx=tx)
            tx.emit("task.cancelled", task_id=task_id)
        return self.store.get_task(task_id)

    def resume_task(self, task_id: str, *, expected_version: Optional[int] = None, _tx=None) -> dict:
        """H08：创建新 Run 并真实调度执行（_tx 模式只落库，由 after_commit 调度）。"""
        if _tx is None and self._lifecycle in ("DRAINING", "STOPPED"):
            raise RuntimeError(f"Scheduler 处于 {self._lifecycle}，拒绝恢复新 Run")
        with self.store._use_tx(_tx) as tx:
            cur = tx.one("SELECT * FROM v3_tasks WHERE id=?", (task_id,))
            if cur is None:
                raise c.ValidationError(f"未知 task: {task_id}")
            if expected_version is not None:
                c.check_version(expected_version, int(cur["version"]))
            if cur["state"] in c.TASK_TERMINAL:
                raise c.ConflictError("终态不可逆")
            now = self.store.clock.iso()
            tx.execute(
                "UPDATE v3_runs SET state='SUSPENDED',ended_at=?,updated_at=?,version=version+1 "
                "WHERE task_id=? AND state IN ('CREATED','RUNNING')", (now, now, task_id))
            row = tx.one("SELECT COALESCE(MAX(ordinal),0) AS m FROM v3_runs WHERE task_id=?", (task_id,))
            ordinal = int(row["m"]) + 1
            rid = c.new_id()
            tx.execute(
                "INSERT INTO v3_runs (id,task_id,ordinal,trigger_id,state,"
                "provider_snapshot_json,budget_json,budget_used_json,started_at,ended_at,"
                "outcome,created_at,updated_at,version) VALUES (?,?,?,?,'CREATED',?,?,'{}','','','',?,?,1)",
                (rid, task_id, ordinal, f"resume:{task_id}",
                 c.canonical_json(self.provider_snapshot),
                 c.canonical_json(self.budget.to_dict()), now, now))
            self.store.update_task(task_id, state=c.TASK_QUEUED, expected_version=int(cur["version"]), _tx=tx)
            self.store.enqueue_task_queue(task_id, priority=int(cur["priority"]), run_id=rid, _tx=tx)
            tx.emit("task.resume.requested", task_id=task_id, run_id=rid, ordinal=ordinal)
        if _tx is None:
            self._dispatch(task_id, run_id=rid)
        return self.store.get_task(task_id)
