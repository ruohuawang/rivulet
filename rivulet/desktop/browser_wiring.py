"""P0-1 Qt 接线模块：Qt 主线程 queued 审批桥 + DesktopController/app 接线辅助。

与 Qt-free 的 ``browser_task_runner.py`` 分离：
- ``QtApprovalBridge`` 通过 ``Signal(object)`` + ``Qt.ConnectionType.QueuedConnection``
  把审批请求投递到 Qt 主线程槽函数，工作线程以有界等待阻塞（默认 180s 超时返回
  ``"deny:timeout"``，取消时返回 ``"deny:cancelled"``）。
- 任务级审批在主线程调用 ``app._prompt_approval``（C 的 UI 弹窗，兼容 ``allow_task``）；
  独立确认事件在主线程转交 ``app._on_browser_event``（C 的独立审批入口）。
- 在调用 ``app._prompt_approval`` 前把 ``OwnerThreadSessionProxy`` 赋给
  ``app._browser_session`` 并同步 ``app._browser_task``，使 C 的 ``_grant_scope_for``
  与 ``_prompt_approval`` 内部的 ``session.trusted_context()`` / ``session.authorize()``
  自动转发到浏览器 owner 线程执行，不违反 Playwright 单线程 greenlet 亲和性。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Optional

from PySide6.QtCore import QObject, Qt, QThread, Signal

from rivulet.desktop.browser_task_runner import (
    BrowserTaskService, OwnerThreadSessionProxy,
)


def build_permission_request(info: dict):
    """把 runner 的审批 info 字典转换为 PermissionRequest（兼容 C 扩展字段）。"""
    from rivulet.desktop.models import PermissionRequest

    fields = getattr(PermissionRequest, "__dataclass_fields__", {})
    kwargs = {
        "request_id": str(info.get("request_id") or info.get("approval_id") or ""),
        "action": str(info.get("action") or "browser.browse"),
        "target": str(info.get("target") or info.get("origin") or ""),
        "risk": str(info.get("risk") or "浏览器任务级授权"),
        "data_scope": str(info.get("data_scope") or ""),
        "task_id": str(info.get("task_id") or ""),
        "command_id": str(info.get("command_id") or info.get("run_id") or ""),
        # C 包在 PermissionRequest 上扩展了下列字段；基线无这些字段时自动忽略
        "source": str(info.get("source") or "browser"),
        "session_id": str(info.get("session_id") or ""),
        "origin": str(info.get("origin") or info.get("target_origin") or ""),
    }
    if fields:
        kwargs = {k: v for k, v in kwargs.items() if k in fields}
    return PermissionRequest(**kwargs)


class QtApprovalBridge(QObject):
    """把浏览器审批回调安全桥接到 Qt 主线程，带超时与取消的有界等待。"""

    _task_requested = Signal(object)
    _independent_requested = Signal(object)
    _grants_changed = Signal()

    def __init__(
        self,
        app: Any = None,
        *,
        task_handler: Optional[Callable[[dict], str]] = None,
        independent_handler: Optional[Callable[[dict], str]] = None,
        default_timeout_s: float = 180.0,
        independent_timeout_s: float = 80.0,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent=parent)
        self.app = app
        self.custom_task_handler = task_handler
        self.custom_independent_handler = independent_handler
        self.default_timeout_s = float(default_timeout_s)
        self.independent_timeout_s = float(independent_timeout_s)
        self._closed = False
        # QueuedConnection 确保跨线程 emit 时在 Qt 主线程槽内执行（即使桥对象
        # 在非主线程构造，也显式用 _qt_thread 检查并把 queued 槽投递到 app 所在线程）。
        self._qt_thread: QThread = app.thread() if app is not None and hasattr(app, "thread") else self.thread()
        self._task_requested.connect(
            self._on_task_request, Qt.ConnectionType.QueuedConnection)
        self._independent_requested.connect(
            self._on_independent_request, Qt.ConnectionType.QueuedConnection)
        wb = getattr(app, "_workbench", None) if app is not None else None
        if wb is not None and callable(getattr(wb, "refresh_grants", None)):
            try:
                self._grants_changed.connect(
                    wb.refresh_grants, Qt.ConnectionType.QueuedConnection)
            except Exception:
                pass

    @property
    def task_approval_handler(self) -> Callable[[dict], str]:
        return self.handle_task_approval

    @property
    def independent_confirm_handler(self) -> Callable[[dict], str]:
        return self.handle_independent_confirm

    def make_handlers(self) -> tuple[Callable[[dict], str], Callable[[dict], str]]:
        return (self.handle_task_approval, self.handle_independent_confirm)

    def notify_grants_changed(self) -> None:
        """触发工作台授权列表刷新（queued 到主线程）。"""
        try:
            self._grants_changed.emit()
        except Exception:
            pass

    def shutdown(self) -> None:
        self._closed = True

    # ── 工作线程入口（有界等待，绝不永久阻塞）─────────────────────────
    def _wait_envelope(self, envelope: dict, timeout_s: float,
                       cancel_event=None) -> str:
        if QThread.currentThread() == self._qt_thread:
            # 已在 Qt 主线程：直接执行，避免自等死锁
            slot = self._on_task_request if envelope["kind"] == "task" else self._on_independent_request
            slot(envelope)
            return str(envelope.get("result") or "deny:empty")

        self._task_requested.emit(envelope) if envelope["kind"] == "task" \
            else self._independent_requested.emit(envelope)
        deadline = time.monotonic() + max(0.05, float(timeout_s))
        done = envelope["done"]
        while True:
            if cancel_event is not None and cancel_event.is_set():
                envelope["abandoned"] = True
                return "deny:cancelled"
            if self._closed:
                envelope["abandoned"] = True
                return "deny:bridge-closed"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                envelope["abandoned"] = True
                return "deny:timeout"
            if done.wait(min(0.05, remaining)):
                if cancel_event is not None and cancel_event.is_set():
                    return "deny:cancelled"
                return str(envelope.get("result") or "deny:empty")

    def handle_task_approval(self, info: dict) -> str:
        envelope = {
            "kind": "task", "info": dict(info or {}),
            "done": threading.Event(),
            "result": None, "abandoned": False,
        }
        cancel_event = envelope["info"].get("cancel_event")
        timeout_s = self.default_timeout_s
        return self._wait_envelope(envelope, timeout_s, cancel_event)

    def handle_independent_confirm(self, event: dict) -> str:
        ev = dict(event or {})
        envelope = {
            "kind": "independent", "event": ev,
            "done": threading.Event(),
            "result": None, "abandoned": False,
        }
        timeout_s = min(self.independent_timeout_s, 80.0)
        return self._wait_envelope(envelope, timeout_s, ev.get("cancel_event"))

    # ── Qt 主线程槽函数 ──────────────────────────────────────────────
    def _prepare_app_context(self, info: dict) -> None:
        app = self.app
        if app is None:
            return
        proxy = info.get("session_proxy")
        if proxy is not None and isinstance(proxy, OwnerThreadSessionProxy):
            try:
                app._browser_session = proxy
            except Exception:
                pass
        tid = str(info.get("task_id") or "")
        cur_task = getattr(app, "_browser_task", None) or {}
        if tid and (cur_task.get("task_id") != tid):
            try:
                app._browser_task = {
                    "goal": str(info.get("goal") or ""),
                    "origins": tuple(info.get("origins") or ()),
                    "candidate_origins": tuple(info.get("candidate_origins") or ()),
                    "confirmation_required": bool(info.get("confirmation_required")),
                    "task_id": tid,
                    "run_id": str(info.get("run_id") or ""),
                }
            except Exception:
                pass

    def _on_task_request(self, envelope: dict) -> None:
        try:
            if envelope.get("abandoned") or self._closed:
                envelope["result"] = "deny:timeout" if envelope.get("abandoned") else "deny:bridge-closed"
                return
            info = envelope["info"]
            cancel_event = info.get("cancel_event")
            if cancel_event is not None and cancel_event.is_set():
                envelope["result"] = "deny:cancelled"
                return
            self._last_session_proxy = info.get("session_proxy")
            self._prepare_app_context(info)
            if self.custom_task_handler is not None:
                choice = self.custom_task_handler(info)
            elif self.app is not None and callable(getattr(self.app, "_prompt_approval", None)):
                req = build_permission_request(info)
                choice = self.app._prompt_approval(req, independent_only=False)
            else:
                choice = "deny:no-approval-ui"
            s = str(choice or "deny")
            envelope["result"] = s if (s.startswith("allow") or s.startswith("deny")) else f"deny:{s}"
        except Exception as exc:  # noqa: BLE001
            envelope["result"] = f"deny:bridge-error:{type(exc).__name__}"
        finally:
            envelope["done"].set()

    def _on_independent_request(self, envelope: dict) -> None:
        try:
            if envelope.get("abandoned") or self._closed:
                envelope["result"] = "deny:timeout" if envelope.get("abandoned") else "deny:bridge-closed"
                return
            event = dict(envelope["event"])
            cancel_event = event.get("cancel_event")
            if cancel_event is not None and cancel_event.is_set():
                envelope["result"] = "deny:cancelled"
                return
            # 确保 app._browser_session 与独立确认事件匹配（C 会校验 session_id）
            if self.app is not None and getattr(self.app, "_browser_session", None) is None:
                proxy = getattr(self, "_last_session_proxy", None)
                if proxy is not None:
                    self.app._browser_session = proxy
            if self.custom_independent_handler is not None:
                choice = self.custom_independent_handler(event)
            elif self.app is not None and callable(getattr(self.app, "_on_browser_event", None)):
                choice = self.app._on_browser_event(event)
            else:
                choice = "deny:no-independent-ui"
            s = str(choice or "deny")
            envelope["result"] = s if (s.startswith("allow") or s.startswith("deny")) else f"deny:{s}"
        except Exception as exc:  # noqa: BLE001
            envelope["result"] = f"deny:bridge-error:{type(exc).__name__}"
        finally:
            envelope["done"].set()


def make_qt_approval_bridge(
    app: Any = None,
    *,
    task_handler: Optional[Callable[[dict], str]] = None,
    independent_handler: Optional[Callable[[dict], str]] = None,
    default_timeout_s: float = 180.0,
    parent: Optional[QObject] = None,
) -> QtApprovalBridge:
    """契约入口：构造 Signal + Qt.ConnectionType.QueuedConnection 审批桥。"""
    return QtApprovalBridge(
        app, task_handler=task_handler, independent_handler=independent_handler,
        default_timeout_s=default_timeout_s, parent=parent,
    )


def attach_browser_tasks(
    app: Any = None,
    *,
    controller=None,
    grants=None,
    session_factory=None,
    llm=None,
    llm_factory=None,
    bridge: Optional[QtApprovalBridge] = None,
    task_approval_handler: Optional[Callable[[dict], str]] = None,
    independent_confirm_handler: Optional[Callable[[dict], str]] = None,
    **service_kwargs,
) -> BrowserTaskService:
    """一站式装配 BrowserTaskService 并挂到 DesktopController / DesktopApp。

    - 共享 ``app._grant_service``（若存在），保证 UI 授权列表与运行时用同一注册表；
    - 审批默认经 QtApprovalBridge 在主线程调用 ``app._prompt_approval`` 与
      ``app._on_browser_event``；
    - 返回的 service 已绑定到 controller（若提供）。
    """
    ctrl = controller if controller is not None else getattr(app, "_controller", None)
    if grants is None and app is not None:
        grants = getattr(app, "_grant_service", None)
    if bridge is None:
        bridge = make_qt_approval_bridge(app)
    task_h = task_approval_handler or bridge.task_approval_handler
    indep_h = independent_confirm_handler or bridge.independent_confirm_handler
    runtime = getattr(ctrl, "runtime", None) if ctrl is not None else None
    service = BrowserTaskService(
        ctrl, runtime=runtime, grants=grants, session_factory=session_factory,
        task_approval_handler=task_h, independent_confirm_handler=indep_h,
        llm=llm, llm_factory=llm_factory, **service_kwargs,
    )
    if ctrl is not None:
        ctrl.set_browser_task_service(service) if hasattr(ctrl, "set_browser_task_service") \
            else service.bind_controller(ctrl)
    if app is not None:
        app._browser_task_service = service
        app._browser_approval_bridge = bridge
    return service
