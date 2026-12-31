"""桌面控制器：把用户意图转换为任务命令，把运行时事件转换为视图状态（指南第 7 页）。

UI 不直接执行工具或持有模型客户端；本控制器持有 StreamRuntime（或 CLI 执行器），
并通过 EventBridge 把不可变事件推送到 Qt 主线程。提交/停止/取消语义对齐 P1：
- 停止即取消请求，收到终态后才显示「已停止」；
- 终态只发布一次；
- 停止后不得启动新动作。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from typing import Callable, Dict, List, Optional, Tuple

from rivulet.desktop.attachments import (
    ArtifactStore,
    AttachmentValidationError,
    cleanup_staging,
    revalidate_before_submit,
    stage_attachment,
)
from rivulet.desktop.models import (
    ArtifactRef, AttachmentRecord, PermissionRequest, TaskDraft, TaskRequest,
    TaskSummary, ViewEvent,
)
from rivulet.desktop.browser_task_runner import should_route_browser_task
from rivulet.kernel.permissions import Decision, PermissionPolicy
from rivulet.paths import resolve_workspace_dir

TERMINAL_TYPES = frozenset({"task.done", "task.stopped", "task.unverified", "task.error"})


class DesktopController:
    """线程安全的任务控制与事件适配（不继承 QWidget）。"""

    def __init__(self, runtime, *, bridge=None,
                 policy: Optional[PermissionPolicy] = None,
                 effects=None,
                 staging_dir=None,
                 snapshots=None,
                 artifact_store: Optional[ArtifactStore] = None,
                 on_permission: Optional[Callable[[PermissionRequest], str]] = None,
                 browser_task_service=None,
                 cua_adapter=None):
        self.runtime = runtime
        self.browser_task_service = None
        self.cua_adapter = cua_adapter
        self.bridge = bridge
        self.policy = policy or PermissionPolicy(resolve_workspace_dir())
        self.effects = effects
        self.staging_dir = staging_dir
        self.snapshots = snapshots
        self.artifact_store = artifact_store or ArtifactStore(
            resolve_workspace_dir() / "desktop" / "artifacts")
        # C06：资源终态清理由运行时所有者执行；未注入时由控制器补齐所有权
        if runtime is not None:
            if getattr(runtime, "artifact_store", None) is None:
                runtime.artifact_store = self.artifact_store
            if snapshots is not None and getattr(runtime, "snapshots", None) is None:
                runtime.snapshots = snapshots
        self.on_permission = on_permission
        self._lock = threading.Lock()
        self._sub: Optional[Callable[[], None]] = None
        self._tasks: Dict[str, TaskSummary] = {}
        self._terminal: set = set()
        self._active_task: Optional[str] = None
        self._staged: List[AttachmentRecord] = []
        self._route_metadata: Dict[str, dict] = {}
        self._replaying = False
        if browser_task_service is not None:
            self.set_browser_task_service(browser_task_service)

    def set_cua_adapter(self, adapter) -> None:
        """Attach the shared CUA Core native adapter; legacy StreamRuntime is
        then explicitly marked as a compatibility backend."""
        self.cua_adapter = adapter

    def set_browser_task_service(self, service) -> None:
        """挂载受控浏览器任务服务（仅承接明确浏览入口，普通 CUA 任务不受影响）。"""
        self.browser_task_service = service
        if service is not None and hasattr(service, "bind_controller"):
            service.bind_controller(self)
            if getattr(service, "runtime", None) is None:
                service.runtime = self.runtime

    def attach(self) -> None:
        """重建投影后接增量（B06 + C06）。

        优先加载持久投影快照（任务列表 + last_seq）做增量补齐；无快照或快照失效
        时从 Journal seq=0 分页全量重建。回放事件显式带 ``replay=True``，回放全程
        抑制审批弹窗/GUI 通知等实时副作用；资源终态清理由运行时所有者执行。
        """
        if self._sub is not None:
            return
        j = getattr(self.runtime, "_journal", None)
        after_seq = 0
        if j is not None:
            snap = self._load_projection_snapshot(j)
            if snap is not None:
                after_seq = int(snap.get("last_seq") or 0)
                if after_seq > j.max_seq():
                    after_seq = 0
                    snap = None
            if snap is not None:
                self._restore_projection(snap)
            self._replaying = True
            try:
                self._sub = self.runtime.subscribe_from(
                    after_seq, self._on_runtime_event)
                if snap is None:
                    j.advance_projection("desktop", "_", j.max_seq())
            finally:
                self._replaying = False
        else:
            self._replaying = True
            try:
                for raw in self.runtime.recent_events(200):
                    raw = dict(raw)
                    raw.setdefault("replay", True)
                    self._on_runtime_event(raw)
            finally:
                self._replaying = False
            self._sub = self.runtime.subscribe(self._on_runtime_event)

    # ── 持久投影快照（避免无限全量重建）─────────────────────────────
    _SNAP_KEY = "desktop.projection.v1"

    def _save_projection_snapshot(self) -> None:
        j = getattr(self.runtime, "_journal", None)
        if j is None:
            return
        try:
            from dataclasses import asdict
            with self._lock:
                data = {
                    "last_seq": int(j.max_seq()),
                    "tasks": [asdict(t) for t in self._tasks.values()],
                    "terminal": sorted(self._terminal),
                    "active_task": self._active_task,
                }
            j.set_state(self._SNAP_KEY, data)
        except Exception:
            pass

    def _load_projection_snapshot(self, j):
        try:
            raw = j.get_state(self._SNAP_KEY)
            if isinstance(raw, dict):
                return raw
        except Exception:
            pass
        return None

    def _restore_projection(self, snap: dict) -> None:
        with self._lock:
            self._tasks = {}
            for d in snap.get("tasks") or []:
                try:
                    t = TaskSummary(**d)
                    self._tasks[t.task_id] = t
                except Exception:
                    continue
            self._terminal = set(snap.get("terminal") or [])
            self._active_task = snap.get("active_task")

    def rebuild_projection(self) -> List[TaskSummary]:
        """显式重建投影（GUI 重连入口）：返回当前任务视图。"""
        self.detach()
        self.attach()
        return self.tasks()

    def detach(self) -> None:
        if self._sub is not None:
            self._save_projection_snapshot()
            self._sub()
            self._sub = None

    def close(self) -> None:
        self.stop_browser_tasks(reason="controller_close")
        svc = self.browser_task_service
        if svc is not None and callable(getattr(svc, "close", None)):
            try:
                svc.close()
            except Exception:
                pass
        self.detach()
        j = getattr(self, "_journal", None)
        if j is not None:
            try:
                j.close()
            except Exception:
                pass
        cleanup_staging(self._staged, self.staging_dir if self.staging_dir is not None else None)
        self.artifact_store.cleanup_orphans()

    # ── 事件映射 ──────────────────────────────────────────────────
    def _on_runtime_event(self, raw: dict) -> None:
        ev = ViewEvent.from_runtime(raw)
        tid = ev.task_id
        # C06：回放/实时显式区分（由 subscribe_from 标记，缺省回退旧标志）
        is_replay = bool(raw.get("replay", self._replaying))
        with self._lock:
            if ev.type in ("task.queued", "task.submitted", "task.started"):
                if tid not in self._tasks:
                    self._tasks[tid] = TaskSummary(
                        task_id=tid, title=ev.payload.get("task", ""),
                        status="running", engine=ev.payload.get("engine", "stream"),
                        started_at=ev.timestamp,
                    )
                self._active_task = tid
            elif ev.type in ("task.done", "task.error", "task.unverified", "task.stopped") and tid not in self._terminal:
                self._terminal.add(tid)
                # C06：资源终态清理由运行时所有者执行（runtime._release_task_handles），
                # Controller 不再依赖 GUI 投影释放附件/快照。
                if self._active_task == tid:
                    self._active_task = None
                rec = self._tasks.get(tid)
                if rec is not None:
                    status = {
                        "task.done": "done",
                        "task.stopped": "stopped",
                        "task.unverified": "unverified",
                        "task.error": "error",
                    }.get(ev.type, "done")
                    if ev.type == "task.done":
                        s = str(ev.payload.get("status", ""))
                        if s == "unverified":
                            status = "unverified"
                        elif s == "stopped":
                            status = "stopped"
                        elif s == "error":
                            status = "error"
                    self._tasks[tid] = TaskSummary(
                        task_id=rec.task_id, title=rec.title, status=status,
                        engine=rec.engine, started_at=rec.started_at,
                        elapsed_s=max(0.0, ev.timestamp - rec.started_at),
                        verified=status not in ("unverified", "error"),
                    )
            elif ev.type == "state" and tid:
                rec = self._tasks.get(tid)
                if rec is not None and ev.payload.get("state") == "stopping":
                    self._tasks[tid] = TaskSummary(
                        rec.task_id, rec.title, "stopping", rec.engine,
                        rec.started_at, max(0.0, ev.timestamp - rec.started_at), rec.verified,
                    )
            elif ev.type == "permission.required":
                req = PermissionRequest(
                    request_id=str(ev.payload.get("request_id") or uuid.uuid4().hex),
                    action=str(ev.payload.get("action", "")),
                    target=str(ev.payload.get("target", "")),
                    risk=str(ev.payload.get("risk", "")),
                    data_scope=str(ev.payload.get("data_scope", "")),
                    task_id=tid,
                )
                if not is_replay:
                    if self.bridge is not None and getattr(self.bridge, "emit_permission", None):
                        self.bridge.emit_permission(req)
                    elif self.on_permission is not None:
                        self.on_permission(req)
        # 回放期间不向 GUI 推送事件（避免重复通知与审批弹窗），仅恢复内存投影
        if self.bridge is not None and not is_replay:
            self.bridge.emit_event(ev)
        j = getattr(self.runtime, "_journal", None)
        if j is not None and ev.seq and not is_replay:
            j.advance_projection("desktop", "_", ev.seq)
        if is_replay is False and ev.type in ("task.done", "task.error",
                                              "task.unverified", "task.stopped"):
            self._save_projection_snapshot()

    # ── 任务控制 ──────────────────────────────────────────────────
    def submit(self, draft: TaskDraft, *, source: str = "desktop",
               browser: Optional[bool] = None,
               browser_options: Optional[dict] = None,
               task_id: Optional[str] = None) -> Optional[str]:
        """提交结构化 TaskRequest：预分配 task_id、暂存附件、按 artifact_id 引用。

        内部路径不注入模型文本；附件暂存失败回滚本次创建的文件，提交失败释放引用。
        工作台始终提交桌面视觉任务。浏览器工具由普通对话的工具配置启用。
        兼容调用仍可通过 submit_browser_task 显式访问旧版服务。
        """
        if not draft.submittable:
            return None
        # 工作台始终使用桌面视觉执行器，网址和浏览关键词不改变执行方式。
        route_reason = "工作台使用桌面视觉操作"
        tid = task_id or self.runtime.next_task_id()
        refs: Tuple[ArtifactRef, ...] = ()
        if draft.attachments:
            ok, rejected = revalidate_before_submit(draft.attachments)
            if rejected:
                self._report_rejections(rejected)
                return None
            # 尝试给失败回调标注具体附件（若第二个失败，store.stage 已回滚本次文件）
            try:
                refs = self.artifact_store.stage(tid, ok)
            except (AttachmentValidationError, OSError) as e:
                self._report_rejections([(draft.attachments[-1].display_name(), str(e))])
                return None
            if self.staging_dir is not None:
                staged = []
                for rec in ok:
                    try:
                        staged.append(stage_attachment(rec, self.staging_dir))
                    except (AttachmentValidationError, OSError):
                        break
                self._staged = staged
        # 仅传递纯文本与结构化 ArtifactRef；附件清单由运行时构建（不注入内部路径）
        text = draft.text.strip()
        # 工作台统一使用 StreamRuntime 的桌面视觉执行器。
        runtime_mode = "stream"
        request = TaskRequest(task_id=tid, text=text, mode=runtime_mode, attachments=refs)
        self._last_request = request
        try:
            # B05：传递结构化 TaskRequest（含不可变 ArtifactRef 与 mode），
            # 而非仅纯文本；运行时绑定 task_id，模型按 artifact_id 受控读取。
            self.runtime.submit(request, source=source, task_id=tid)
        except Exception:
            self.artifact_store.release(tid)
            raise
        self._record_route(
            task_id=tid, route="shared_cua_core" if self.cua_adapter is not None else "desktop_cua",
            reason=("共享 CUA Core 原生适配器" if self.cua_adapter is not None
                    else "desktop_cua_compat: 旧 StreamRuntime 兼容后端（未接入共享 Core）"),
            backend="shared_cua_core" if self.cua_adapter is not None else "desktop_cua_compat",
            run_id=self._runtime_run_id(tid))
        # A07：运行时已在入队前绑定实际 provider 句柄；此处仅在没有运行时快照时兜底。
        if self.snapshots is not None and getattr(self.runtime, "snapshots", None) is None:
            self.snapshots.pin(tid, config={"source": source, "mode": draft.mode,
                                            "attachments": len(refs)})
        return tid

    def read_artifact(self, artifact_id: str, task_id: str) -> bytes:
        """按 artifact_id 受控读取附件内容（结构化附件工具，A09）。"""
        from rivulet.effects.contracts import EffectSpec

        ref = next((r for r in self.artifact_store.refs_for(task_id)
                    if r.artifact_id == artifact_id), None)
        if ref is None:
            raise AttachmentValidationError("附件不属于该任务或不存在")
        blob = self.artifact_store.blobs / ref.sha256
        eff = self.effects
        if eff is not None:
            spec = EffectSpec(action="read", target=str(blob),
                              read_only=True, approval_required=False,
                              verification_required=False)
            cid = f"artifact-read:{task_id}:{artifact_id}"
            rec = eff.prepare(task_id, spec, payload={"artifact_id": artifact_id},
                              command_id=cid)
            from rivulet.effects.results import SUCCESS, ToolResult

            def _read_bytes():
                return ToolResult(SUCCESS, "", self.artifact_store.read(artifact_id, task_id))

            rec = eff.execute(rec, _read_bytes, verify=None, owner=rec.command_id)
            if rec.state != "COMMITTED":
                raise AttachmentValidationError(f"附件读取未通过门禁: {rec.state}")
        return self.artifact_store.read(artifact_id, task_id)

    def _report_rejections(self, rejected) -> None:
        if self.bridge is None:
            return
        for name, reason in rejected:
            self.bridge.emit_event(ViewEvent(
                event_id=uuid.uuid4().hex, task_id="", seq=0,
                timestamp=time.time(), type="attachment.rejected",
                payload={"name": name, "reason": reason},
            ))

    # ── 真实路由元数据（不改动 runtime.submit 参数契约）─────────────
    def _emit_controller_event(self, etype: str, payload: dict) -> None:
        """把控制器级事件投放到真实 runtime 事件总线或桥接器。"""
        rt = self.runtime
        if rt is not None and callable(getattr(rt, "_emit", None)):
            try:
                rt._emit(etype, **dict(payload))
                return
            except Exception:
                pass
        if self.bridge is not None:
            self.bridge.emit_event(ViewEvent(
                event_id=uuid.uuid4().hex,
                task_id=str(payload.get("task_id") or ""), seq=0,
                timestamp=time.time(), type=etype, payload=dict(payload),
            ))

    def _record_route(self, *, task_id: str, route: str, reason: str,
                      backend: str, run_id: str = "", **extra) -> dict:
        meta = {
            "route": str(route), "reason": str(reason), "backend": str(backend),
            "task_id": str(task_id), "run_id": str(run_id or task_id),
        }
        meta.update({k: v for k, v in extra.items() if v not in (None, "", ())})
        with self._lock:
            self._route_metadata[str(task_id)] = dict(meta)
        self._emit_controller_event("task.route", meta)
        return meta

    def route_metadata(self, task_id: str = "") -> dict:
        """读取真实提交路由元数据（browser / explicit_browser / desktop_cua）。"""
        with self._lock:
            if not task_id:
                return {tid: dict(m) for tid, m in self._route_metadata.items()}
            return dict(self._route_metadata.get(task_id, {}))

    @staticmethod
    def _browser_route_for(draft: TaskDraft, source: str, browser: Optional[bool]) -> str:
        """与 should_route_browser_task 共用判据：显式浏览入口记 explicit_browser。"""
        _, reason = should_route_browser_task(
            draft.text, mode=draft.mode, source=source, browser=browser,
            has_attachments=bool(draft.attachments))
        return "explicit_browser" if reason.startswith("explicit ") else "browser"

    def _runtime_run_id(self, task_id: str) -> str:
        rt = self.runtime
        return str(getattr(rt, "run_id", "") or getattr(rt, "current_run_id", "") or task_id)

    def _submit_browser_draft(self, draft: TaskDraft, *, source: str,
                              options: Optional[dict], reason: str = "",
                              browser: Optional[bool] = None) -> Optional[str]:
        svc = self.browser_task_service
        opts = dict(options or {})
        tid = str(opts.pop("task_id", "") or self.runtime.next_task_id())
        rid = str(opts.pop("run_id", "") or "")
        route_val = str(opts.pop("route", "") or self._browser_route_for(draft, source, browser))
        reason_val = str(opts.pop("reason", "") or reason or "browser task route")
        result = svc.start_browser_task(
            draft.text.strip(),
            origins=tuple(opts.pop("origins", ()) or ()),
            engine=str(opts.pop("engine", "firefox") or "firefox"),
            task_id=tid,
            run_id=rid,
            llm=opts.pop("llm", None),
            source=source,
            confirmed_origins=opts.pop("confirmed_origins", None),
            session_kwargs=opts.pop("session_kwargs", None),
            agent=opts.pop("agent", None),
            tool_registry=opts.pop("tool_registry", None),
            route=route_val,
            reason=reason_val,
        )
        result_run_id = str(result.get("run_id") or rid or "")
        if not result.get("started"):
            meta = self._record_route(
                task_id=tid, route=route_val, reason=reason_val,
                backend="browser", run_id=result_run_id or tid)
            if hasattr(svc, "_emit_runtime"):
                svc._emit_runtime("task.error", {
                    "task_id": tid, "error": str(result.get("reason") or "浏览器任务启动失败"),
                    "source": source, "mode": "browser", **meta,
                })
            return None
        out_tid = str(result["task_id"])
        self._record_route(
            task_id=out_tid, route=route_val, reason=reason_val,
            backend="browser", run_id=result_run_id or out_tid,
            candidate_origins=tuple(result.get("candidate_origins") or ()),
            confirmation_required=bool(result.get("confirmation_required")))
        self._last_request = TaskRequest(
            task_id=out_tid, text=draft.text.strip(),
            mode="browser", attachments=())
        return out_tid

    def submit_browser_task(self, goal: str, origins: Tuple[str, ...] = (),
                            engine: str = "firefox", task_id: str = "",
                            run_id: str = "", **kwargs) -> Optional[str]:
        """显式提交受控浏览器任务（供 app.start_browser_task / 主 Agent 接线调用）。"""
        if self.browser_task_service is None:
            raise RuntimeError("BrowserTaskService 未挂载到 DesktopController")
        return self._submit_browser_draft(
            TaskDraft(text=goal, mode="browser"), source="browser",
            options={"origins": origins, "engine": engine, "task_id": task_id,
                     "run_id": run_id, **kwargs})

    def start_browser_task(self, goal: str, origins: Tuple[str, ...] = (),
                           engine: str = "firefox", task_id: str = "",
                           run_id: str = "", **kwargs) -> dict:
        """供 app.py 委托的非阻塞浏览器入口，返回含 task_id/session_id 的启动字典。"""
        if self.browser_task_service is None:
            raise RuntimeError("BrowserTaskService 未挂载到 DesktopController")
        return self.browser_task_service.start_browser_task(
            goal, origins=origins, engine=engine, task_id=task_id,
            run_id=run_id, **kwargs)

    def stop_browser_tasks(self, reason: str = "desktop_stop") -> dict:
        svc = self.browser_task_service
        if svc is not None and callable(getattr(svc, "stop", None)):
            try:
                return svc.stop(reason=reason)
            except Exception as exc:
                return {"error": str(exc)}
        return {}

    def stop(self, reason: str = "desktop_stop") -> None:
        """取消请求；等终态到达后界面才显示已停止。"""
        self.stop_browser_tasks(reason=reason)
        self.runtime.cancel(reason)

    def check_permission(self, action: str, target: str = "") -> Decision:
        return self.policy.check(action, target)

    def request_approval(self, action: str, target: str, *,
                         risk: str = "", data_scope: str = "", task_id: str = "") -> bool:
        """需要审批的操作：交由回调/审批弹窗；允许一次返回 True。"""
        req = PermissionRequest(uuid.uuid4().hex, action, target, risk, data_scope, task_id)
        if self.on_permission is not None:
            return self.on_permission(req) == "allow_once"
        if self.bridge is not None and getattr(self.bridge, "emit_permission", None):
            self.bridge.emit_permission(req)
        return False  # 未接入审批 UI 时默认拒绝，安全优先

    def execute_effect(self, task_id: str, spec, fn: Callable[[], object],
                       *, verify: Optional[Callable[[], bool]] = None,
                       payload: Optional[dict] = None, owner: str = "",
                       command_id: Optional[str] = None) -> str:
        """经 EffectRuntime 执行一次受控外部效应；审批/权限/资源锁/验证全链路。

        返回 EffectRecord.state（COMMITTED / UNKNOWN / FAILED / DENIED）。
        审批展示内容与实际执行参数（task_id/command_id/payload_hash）一致；
        权限 check 纯查询，reserve/consume 在 EffectRuntime 内原子完成。
        """
        from rivulet.effects.contracts import EffectSpec
        from rivulet.effects.executor import EffectDenied, EffectRuntime

        effects = self.effects or EffectRuntime(self._get_journal(), self.policy)
        es = spec if isinstance(spec, EffectSpec) else EffectSpec(**spec)
        payload = dict(payload or {})
        cid = command_id or effects._stable_command_id(
            task_id, es, effects._payload_hash(es, payload))
        ph = effects._payload_hash(es, payload)
        approval_id = ""
        dec = self.policy.check(es.action, es.target, task_id=task_id,
                                command_id=cid, payload_hash=ph)
        if dec.effect != "allow":
            req = PermissionRequest(
                uuid.uuid4().hex, es.action, es.target,
                "高风险外部操作" if es.risky else "工作区外操作",
                "仅本次操作所需", task_id, command_id=cid, payload_hash=ph,
            )
            allowed = False
            if self.on_permission is not None:
                allowed = self.on_permission(req) == "allow_once"
            elif self.bridge is not None and getattr(self.bridge, "emit_permission", None):
                self.bridge.emit_permission(req)
            if not allowed:
                return "DENIED"
            approval_id = self.policy.approve(
                es.action, es.target, once=True, ttl_s=60,
                task_id=task_id, command_id=cid, payload_hash=ph)
        try:
            rec = effects.prepare(task_id, es, payload=payload,
                                  command_id=cid, approval_id=approval_id)
            if rec.state != "PREPARED":
                return rec.state
            from rivulet.effects.results import SUCCESS, ToolResult, tool_result_from

            def _call():
                # C04：适配器显式返回 ToolResult（副作用回调返回 None/True 视为执行成功）
                r = fn()
                if isinstance(r, ToolResult):
                    return r
                if isinstance(r, dict):
                    return tool_result_from(r)
                if r is None or r is True:
                    return ToolResult(SUCCESS, "控制器副作用已执行")
                return tool_result_from(r)

            rec = effects.execute(rec, _call, verify=verify, owner=owner or None)
            return rec.state
        except EffectDenied:
            return "DENIED"

    def _get_journal(self):
        from rivulet.kernel.journal import Journal
        if not hasattr(self, "_journal"):
            ws = resolve_workspace_dir() / "desktop"
            ws.mkdir(parents=True, exist_ok=True)
            self._journal = Journal(ws / "effects.db")
        return self._journal

    def tasks(self) -> List[TaskSummary]:
        with self._lock:
            return list(self._tasks.values())

    @property
    def active_task(self) -> Optional[str]:
        with self._lock:
            return self._active_task

    @property
    def is_running(self) -> bool:
        return self.active_task is not None
