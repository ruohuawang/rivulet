"""V3 always-on 服务装配（适配器层）：Store + 领域服务 + V3API（H01/H02/H09/H11）。

依赖方向：contracts → store → 领域服务 → 本装配 → UI / HTTP。
每个 workspace 单一 V3Store 写者；事件写入独立权威 Journal（v3/events.db），
与 V2 runtime 的 effects.db 分离，避免 seq 争用。
H01/H09：start 属于 Daemon 启动事务；stop 先排干 Scheduler，只有 Scheduler 达到
STOPPED（全部 worker 退出）后才关闭 Store/Journal；未 start 时 stop 同样安全幂等。
"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Callable, Optional

from rivulet.always_on import contracts as c
from rivulet.always_on.admission import Admission
from rivulet.always_on.api import V3API
from rivulet.always_on.checkpoint import CheckpointService
from rivulet.always_on.graph import GraphService
from rivulet.always_on.inbox import Inbox
from rivulet.always_on.memory import MemoryService
from rivulet.always_on.outbox import OutboxService
from rivulet.always_on.scheduler import Scheduler
from rivulet.always_on.store import V3Store
from rivulet.always_on.timers import TimerService
from rivulet.always_on.workflow import WorkflowService
from rivulet.kernel.journal import Journal


class AlwaysOnService:
    """将 V3 领域服务与真实 RunExecutor 装配为单一生命周期对象。"""

    def __init__(self, workspace: str | Path, *, approvals=None, clock=None,
                 execute_run=None, sink=None, workflow_executor=None,
                 model=None, effects=None, permissions=None, egress_guard=None,
                 approval_broker=None, provider_snapshot=None, graph=None,
                 enable_sources: bool = False, use_default_executor: bool = True,
                 source_http_get: Optional[Callable] = None, budget=None):
        self.workspace = Path(workspace)
        self.dir = self.workspace / "v3"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.clock = clock or c.Clock()
        self.journal = Journal(self.dir / "events.db")
        self.store = V3Store(self.dir / "always_on.db", clock=self.clock,
                             journal=self.journal)
        self.inbox = Inbox(self.store, clock=self.clock)
        self.timers = TimerService(self.store, self.inbox, clock=self.clock)
        self.admission = Admission(self.store, clock=self.clock)
        self.checkpoints = CheckpointService(self.store)
        self.memory = MemoryService(self.store)
        self.outbox = OutboxService(self.store, sink=sink)
        self.runner = None
        if execute_run is None and use_default_executor:
            from rivulet.always_on.runner import ProductionRunExecutor
            self.runner = ProductionRunExecutor(
                workspace=self.workspace, store=self.store, admission=self.admission,
                model=model, effects=effects, permissions=permissions,
                egress_guard=egress_guard, approval_broker=approval_broker,
                budget=budget)
            execute_run = self.runner
        if workflow_executor is None and self.runner is not None:
            workflow_executor = self.runner.execute_node
        self.workflow = WorkflowService(
            self.store, executor=workflow_executor, admission=self.admission,
            reconciler=(self.runner.reconcile_node if self.runner is not None else None))
        if self.runner is not None:
            from rivulet.always_on.workflow import DEFAULT_REGISTERED_TOOLS
            self.workflow.registered_tools = (
                set(DEFAULT_REGISTERED_TOOLS) | set(self.runner._handlers.keys()))
        self.graph = graph or GraphService(self.store, journal=self.journal)
        self._base_execute_run = execute_run
        self.scheduler = Scheduler(
            store=self.store, inbox=self.inbox, timers=self.timers,
            admission=self.admission, checkpoints=self.checkpoints,
            execute_run=self._execute_v3_run,
            reconcile_pending=(self.runner.reconcile_unresolved
                               if self.runner is not None else None),
            budget=(self.runner.budget if self.runner is not None else c.Budget()),
            provider_snapshot=(provider_snapshot or
                               ({"model": getattr(model, "model_label", "injected")}
                                if model is not None else {})),
            workflow=self.workflow)
        # H11：通知经 EffectRuntime 准入/执行/验证；默认离线、观察关闭、无订阅不启
        self.effects_for_notifications = effects
        self._own_notify_journal = None
        if self.runner is not None:
            self.effects_for_notifications = self.runner.effects
        if self.effects_for_notifications is None:
            from rivulet.effects.executor import EffectRuntime
            from rivulet.kernel.journal import Journal as EffectsJournal
            from rivulet.kernel.permissions import PermissionPolicy
            self._own_notify_journal = EffectsJournal(self.dir / "notify_effects.db")
            self.effects_for_notifications = EffectRuntime(
                self._own_notify_journal, PermissionPolicy(self.workspace), recover=True)
        from rivulet.always_on.runtime_loops import OutboxDispatcher, SourceRuntime
        self.source_runtime = SourceRuntime(
            self.store, self.inbox, clock=self.clock, enabled=bool(enable_sources),
            on_events=self.scheduler.notify, http_get=source_http_get)
        self.outbox_dispatcher = OutboxDispatcher(
            self.outbox, self.effects_for_notifications, sink=sink, clock=self.clock)
        self._lock = threading.RLock()
        self._started = False
        self._resources_closed = False
        self.enable_sources = bool(enable_sources)
        self.rollback_timeout_s = 1.0
        self.last_error = ""
        self.close_errors: list = []
        try:
            from rivulet import canvas as canvas_pkg
            canvas_pkg_available = canvas_pkg.available()
        except Exception:
            canvas_pkg_available = False
        self.api = V3API(
            store=self.store, scheduler=self.scheduler, admission=self.admission,
            memory=self.memory, outbox=self.outbox, checkpoints=self.checkpoints,
            timers=self.timers, workflow=self.workflow, graph=self.graph,
            canvas=(canvas_pkg if canvas_pkg_available else None),
            approvals=approvals, inbox=self.inbox, clock=self.clock,
            source_runtime=self.source_runtime,
            outbox_dispatcher=self.outbox_dispatcher,
        )

    def _execute_v3_run(self, ctx: dict) -> dict:
        """统一 Run 执行入口：绑定 Workflow 的 Task 走冻结 Workflow 定义，其余走 RunExecutor。"""
        task = ctx.get("task") or {}
        tid = str(task.get("id") or "")
        if tid and self.workflow is not None and self.workflow.binding(tid) is not None:
            control = ctx.get("control")
            cancel_token = ctx.get("cancel_token") or getattr(control, "cancel_token", None)
            run = ctx.get("run") or {}
            wargs = dict(ctx.get("workflow_args") or {})
            wargs.pop("task_id", None)
            budget = (self.runner.budget if self.runner is not None else self.scheduler.budget)
            try:
                res = self.workflow.run(
                    task_id=tid, control=control, cancel_token=cancel_token,
                    run_id=str(run.get("id") or ""), budget=budget, task=task, **wargs)
            except Exception as e:
                return {"state": c.TASK_FAILED, "summary": f"{type(e).__name__}: {e}"}
            st = str(res.get("status") or "")
            mapped = {
                "COMPLETED": c.TASK_COMPLETED,
                "WAITING_APPROVAL": c.TASK_WAITING_APPROVAL,
                "UNKNOWN": c.TASK_PAUSED,
                "PAUSED": c.TASK_PAUSED,
                "WAITING": c.TASK_PAUSED,
                "CANCELLED": c.TASK_CANCELLED,
                "FAILED": c.TASK_FAILED,
            }.get(st, c.TASK_PAUSED)
            return {"state": mapped, "summary": f"workflow {st}",
                    "workflow_result": res, "completion": res,
                    "checkpoint": {"workflow_status": st}}
        if self._base_execute_run is None:
            return {"state": c.TASK_FAILED, "summary": "no RunExecutor configured (H02)"}
        return self._base_execute_run(ctx)

    @property
    def draining(self) -> bool:
        return (self.scheduler.state == "DRAINING"
                or self.source_runtime.state == "DRAINING"
                or self.outbox_dispatcher.state == "DRAINING")

    def start(self) -> None:
        """启动 V3 调度（若缺少 RunExecutor 适配器则启动失败抛异常，绝不空假成功）。"""
        with self._lock:
            if self._resources_closed:
                raise RuntimeError("AlwaysOnService 资源已关闭，不可重新启动")
            if self.draining:
                raise RuntimeError("AlwaysOnService 正在 DRAINING，拒绝启动")
            if self._started:
                return
            if self._base_execute_run is None or self.scheduler.execute_run is None:
                raise RuntimeError("V3 启动失败：缺少 RunExecutor 适配器（禁止默认假成功）")
            started: list = []
            try:
                self.scheduler.start()
                started.append("scheduler")
                self.source_runtime.start()
                started.append("source_runtime")
                self.outbox_dispatcher.start()
                started.append("outbox_dispatcher")
            except Exception as e:
                self.last_error = f"start failed: {type(e).__name__}: {e}"
                deadline = time.monotonic() + max(0.0, float(self.rollback_timeout_s))

                def remaining() -> float:
                    return max(0.0, deadline - time.monotonic())

                # 先向全部已启动/部分启动服务发出停止信号，再按逆序等待退出
                self.outbox_dispatcher.request_stop()
                self.source_runtime.request_stop()
                try:
                    self.scheduler.stop(timeout=0.0)
                except Exception as se:
                    self.last_error += f"; rollback signal scheduler: {se}"
                states: dict = {}
                for name, was_started, wait_fn in (
                    ("outbox_dispatcher", "outbox_dispatcher" in started,
                     lambda: self.outbox_dispatcher.wait_stopped(timeout=remaining())),
                    ("source_runtime", "source_runtime" in started,
                     lambda: self.source_runtime.wait_stopped(timeout=remaining())),
                    ("scheduler", "scheduler" in started,
                     lambda: self.scheduler.stop(timeout=remaining())),
                ):
                    try:
                        states[name] = wait_fn()
                    except Exception as se:
                        states[name] = f"ERROR:{type(se).__name__}:{se}"
                        self.last_error += f"; rollback {name}: {se}"
                if any(st != "STOPPED" for st in states.values()):
                    detail = ", ".join(f"{k}={v}" for k, v in states.items())
                    self.last_error += f"; rollback DRAINING: {detail}"
                    raise RuntimeError(f"V3 启动回滚未完成（DRAINING）: {detail}") from e
                try:
                    closed = self.close_resources()
                except Exception as ce:
                    self.last_error += f"; rollback close error: {ce}"
                    raise RuntimeError(f"V3 启动失败且回滚清理异常: {ce}") from e
                if not closed:
                    self.last_error += "; rollback DRAINING: close_resources refused"
                    raise RuntimeError("V3 启动回滚未完成（DRAINING）") from e
                raise
            self._started = True

    def stop(self, *, timeout: float = 5.0) -> bool:
        """排干 V3 并在全部服务 STOPPED 后释放 Store/Journal；未完成返回 False 且保留资源。"""
        with self._lock:
            if self._resources_closed:
                self._started = False
                return True
            deadline = time.monotonic() + max(0.0, float(timeout))

            def remaining() -> float:
                return max(0.0, deadline - time.monotonic())

            # 先关闭新准入并向所有后台服务发出停止信号，再等待全部线程退出
            try:
                self.scheduler.stop(timeout=0.0)
            except Exception as e:
                self.last_error = f"stop signal scheduler: {type(e).__name__}: {e}"
            self.source_runtime.request_stop()
            self.outbox_dispatcher.request_stop()
            states: dict = {}
            for name, wait_fn in (
                ("scheduler", lambda: self.scheduler.stop(timeout=remaining())),
                ("source_runtime", lambda: self.source_runtime.wait_stopped(timeout=remaining())),
                ("outbox_dispatcher", lambda: self.outbox_dispatcher.wait_stopped(timeout=remaining())),
            ):
                try:
                    states[name] = wait_fn()
                except Exception as e:
                    states[name] = f"ERROR:{type(e).__name__}:{e}"
                    self.last_error = f"stop {name}: {type(e).__name__}: {e}"
            if any(st != "STOPPED" for st in states.values()):
                detail = ", ".join(f"{k}={v}" for k, v in states.items())
                self.last_error = f"stop DRAINING: {detail}"
                return False
            if not self.close_resources():
                self._started = False
                return False
            self._started = False
            return True

    def close_resources(self) -> bool:
        """检查全部服务已停止后幂等关闭 runner 租约、Store 与 Journal；异常必记录。"""
        with self._lock:
            if self._resources_closed:
                return True
            sched_state = self.scheduler.state
            sched_alive = (any(t.is_alive() for t in self.scheduler._active_runs.values())
                           or any(t.is_alive() for t in self.scheduler._sync_runs.values())
                           or (self.scheduler._coord_thread is not None
                               and self.scheduler._coord_thread.is_alive()))
            source_state = self.source_runtime.state
            source_alive = self.source_runtime.thread_alive
            outbox_state = self.outbox_dispatcher.state
            outbox_alive = self.outbox_dispatcher.thread_alive
            problems = []
            if sched_state not in ("NEW", "STOPPED") or sched_alive:
                problems.append(f"scheduler={sched_state} alive={sched_alive}")
            if source_state != "STOPPED" or source_alive:
                problems.append(f"source_runtime={source_state} alive={source_alive}")
            if outbox_state != "STOPPED" or outbox_alive:
                problems.append(f"outbox_dispatcher={outbox_state} alive={outbox_alive}")
            if problems:
                msg = "close_resources refused: " + ", ".join(problems)
                self.last_error = msg
                self.close_errors.append(msg)
                return False
            if sched_state == "NEW":
                try:
                    st = self.scheduler.stop(timeout=0.0)
                except Exception as e:
                    msg = f"close_resources scheduler stop: {type(e).__name__}: {e}"
                    self.last_error = msg
                    self.close_errors.append(msg)
                    return False
                if st != "STOPPED":
                    msg = f"close_resources refused: scheduler={st}"
                    self.last_error = msg
                    self.close_errors.append(msg)
                    return False
            # 清理未启动但手工 refresh 过的 source 实例
            try:
                self.source_runtime.wait_stopped(timeout=0.0)
            except Exception as e:
                self.close_errors.append(f"close source_runtime: {type(e).__name__}: {e}")
            self._resources_closed = True
            errors = []

            def attempt(name: str, fn) -> None:
                try:
                    fn()
                except Exception as e:
                    msg = f"close {name}: {type(e).__name__}: {e}"
                    errors.append(msg)
                    self.last_error = msg

            if self.runner is not None:
                attempt("runner", self.runner.close)
            if self._own_notify_journal is not None:
                attempt("notify_journal", self._own_notify_journal._force_close)
            attempt("store", self.store.close)
            attempt("journal", self.journal._force_close)
            self.close_errors.extend(errors)
            if errors:
                raise RuntimeError("V3 资源关闭异常: " + "; ".join(errors))
            return True

    def close(self) -> None:
        self.stop()
