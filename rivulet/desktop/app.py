"""Qt 桌面入口与生命周期（Organic Flow 默认桌面入口）。

- 默认启用 Qt AmbientWindow（独立流体角色 56×56，悬停展开 144×56 胶囊）；
- ``RIVULET_DESKTOP_QT`` / ``--legacy`` / ``pet.main`` 等旧开关统一转发到 Qt，不回退卡通角色；
- PySide6 放入 desktop 可选依赖；缺失时给出清晰安装提示（退出码 2），不回退卡通角色。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Optional

from rivulet.desktop.attachments import ArtifactStore
from rivulet.desktop.controller import DesktopController
from rivulet.desktop.event_bridge import EventBridge
from rivulet.desktop.theme import build_qss
from rivulet.kernel.lifecycle import Lifecycle
from rivulet.kernel.permissions import PermissionPolicy
from rivulet.paths import resolve_workspace_dir


def qt_enabled(cfg: Optional[dict] = None) -> bool:
    """feature flag：默认开启 Qt；环境变量显式 0/1 优先，其次配置项 desktop.qt。"""
    env = os.environ.get("RIVULET_DESKTOP_QT", "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    if env in ("0", "false", "no", "off"):
        return False
    if cfg is not None:
        desk = cfg.get("desktop") or {}
        if "qt" in desk:
            return bool(desk.get("qt"))
    # 读取用户配置（不读取密钥）
    try:
        from rivulet.conf import load_cfg
        desk = (load_cfg().get("desktop") or {})
        if "qt" in desk:
            return bool(desk.get("qt"))
    except Exception:
        pass
    return True


def qt_available() -> bool:
    try:
        import PySide6  # noqa: F401
        return True
    except ImportError:
        return False


class DesktopApp:
    """组合 Lifecycle + QApplication + Controller + AmbientWindow/Workbench/Settings。"""

    def __init__(self, *, theme: str = "light", runtime=None,
                 always_on_top: bool = True, hotkey: str = "ctrl+space",
                 state_file: Optional[Path] = None,
                 detach_on_close: bool = False,
                 daemon_mode: bool = False,
                 daemon_connector=None, daemon_client=None):
        self.theme = theme
        self._lc = Lifecycle()
        # B06 / D05：GUI 关闭仅解绑，不关闭后台 daemon
        self._detach_on_close = bool(detach_on_close) or bool(daemon_mode)
        self._daemon_mode = bool(daemon_mode)
        self._daemon_connector = daemon_connector
        self._daemon_client = daemon_client
        self._approval_poll_timer = None
        self._v3_poll_timer = None
        self._v3_workbench = None
        self._seen_approvals: set = set()
        self._runtime = runtime
        self._always_on_top = always_on_top
        self._hotkey_combo = hotkey
        self._state_file = state_file or (resolve_workspace_dir() / "desktop" / "qt_state.json")
        # 读取已保存的非敏感 UI 偏好（不恢复主动观察，安全默认关闭）
        try:
            import json
            if self._state_file.exists():
                saved = json.loads(self._state_file.read_text(encoding="utf-8"))
                # Older releases could persist the initial dark theme without
                # an explicit choice. Start those installations in light mode.
                if saved.get("theme_preferences_version") == 1 and saved.get("theme") in ("dark", "light"):
                    self.theme = saved["theme"]
                if isinstance(saved.get("always_on_top"), bool):
                    self._always_on_top = saved["always_on_top"]
                if saved.get("hotkey"):
                    self._hotkey_combo = str(saved["hotkey"])
        except Exception:
            pass
        self._qapp = None
        self._bridge = None
        self._controller = None
        self._composition = None
        self._ambient = None
        self._workbench = None
        self._chat_window = None
        self._chat_service = None
        self._chat_stop_timer = None
        self._settings = None
        self._tray = None
        self._hotkey = None
        self._hotkey_timer = None
        self._hotkey_filter = None
        self._approval = None
        self._last_active_state = "idle"
        self._chrome_reports: list[dict] = []
        self._browser_session = None
        self._browser_grant = None
        self._browser_task: dict = {}
        # G1.1-R3：统一授权（后端无关）与 Windows UIA 可信上下文
        self._unified_grants = None

    def _on_grant_revoked(self, grant_id: str) -> None:
        """授权撤销落地后的状态刷新（真实撤销由工作台调用服务完成）。"""
        self._poll_daemon_approvals()

    def _build_chrome(self):
        """G1.1-R：统一自绘窗口框架控制器（圆角 chrome + 原生拖动/缩放）。"""
        try:
            from rivulet.desktop.windows.window_chrome import WindowChromeController
            return WindowChromeController(theme_provider=lambda: self.theme)
        except Exception:
            return None

    def _install_window_chrome(self, window, role: str) -> dict:
        """为应用自有顶层窗口安装统一自绘 chrome；返回诊断供验收汇总。"""
        info: dict = {"applied": False, "role": role, "reason": "chrome unavailable"}
        try:
            from rivulet.desktop.windows.window_chrome import install_chrome

            info = install_chrome(window, role, self.theme) or info
        except Exception as exc:  # pragma: no cover - 不阻断窗口启动
            info = {"applied": False, "role": role, "reason": f"{type(exc).__name__}: {exc}"}
        if not info.get("applied") and self._chrome is not None:
            try:
                legacy = self._chrome.apply(window, self.theme, role)
                info["legacy_fallback"] = legacy
            except Exception:
                pass
        self._chrome_reports.append(info)
        return info

    def _install_all_window_chrome(self) -> None:
        """批量安装：覆盖 ChatWindow、Workbench、SettingsWindow 等应用自有窗口。"""
        for window, role in (
            (self._workbench, "workbench"),
            (self._chat_window, "ide"),
            (self._settings, "settings"),
        ):
            if window is not None:
                self._install_window_chrome(window, role)

    def _wire_unified_grants(self, policy=None):
        """装配浏览器与通用授权服务。桌面授权由 daemon 管理。"""
        try:
            from rivulet.kernel.task_grants import TaskGrantService
            from rivulet.kernel.unified_scope import UnifiedGrantService

            delegate = TaskGrantService(policy=policy)
            unified = UnifiedGrantService(delegate)
            self._grant_service = delegate
            self._unified_grants = unified
            return unified
        except Exception:
            self._unified_grants = None
            return None

    def _wire_grant_service(self):
        """G1.1 U02/U05：把真实 TaskGrantService 接到工作台授权状态条。

        授权数据一律来自统一授权服务委托（UI 不自行判定有效性）；
        拿不到服务时保持工作台的 fixture 样板，不伪造授权状态。
        """
        if self._unified_grants is None:
            self._wire_unified_grants(getattr(self._controller, "policy", None))
        service = getattr(self, "_grant_service", None)
        if service is None:
            try:
                from rivulet.kernel.task_grants import TaskGrantService
                service = TaskGrantService(policy=getattr(self._controller, "policy", None))
                self._grant_service = service
                if self._unified_grants is not None:
                    self._unified_grants.delegate = service
            except Exception:
                service = None
        try:
            view = service
            if getattr(self, "_daemon_client", None) is not None:
                from rivulet.desktop.daemon_bridge import DesktopGrantView
                view = DesktopGrantView(service, self._daemon_client)
            self._workbench.set_grant_service(view)
        except Exception:
            pass
        return service

    def _wire_browser_session(self):
        """G1.1-R：加载真实受控浏览器适配器（不预先启动浏览器）。"""
        try:
            from rivulet.vision.browser_adapter import ControlledBrowserSession
            self._browser_session_factory = ControlledBrowserSession
            return ControlledBrowserSession
        except Exception:
            self._browser_session_factory = None
            return None

    def start_browser_task(self, goal: str, origins: tuple[str, ...] = (),
                           engine: str = "firefox", task_id: str = "",
                           run_id: str = "") -> dict:
        """P0-1：明确浏览入口委托真实 controller → runtime → 结构化工具调度。

        不再自建 QApplication/审批回调或直接调用会话动作；FakeModel 仅可替换外部
        模型，生产路由、审批、工具注册与生命周期全部走真实路径。
        """
        ctrl = getattr(self, "_controller", None)
        if ctrl is None or getattr(ctrl, "browser_task_service", None) is None:
            return {"started": False, "status": "NOT RUN",
                    "reason": "受控浏览器任务服务未挂载到生产控制器"}
        info = ctrl.start_browser_task(
            goal, origins=origins, engine=engine,
            task_id=task_id, run_id=run_id)
        if info.get("started") and isinstance(getattr(self, "_browser_task", None), dict) \
                and not self._browser_task:
            self._browser_task = {
                "goal": goal,
                "origins": tuple(origins or info.get("origins") or ()),
                "candidate_origins": tuple(info.get("candidate_origins") or ()),
                "confirmation_required": bool(info.get("confirmation_required")),
                "task_id": info.get("task_id", ""),
                "run_id": info.get("run_id", ""),
            }
        return info

    _BROWSER_EVENT_NOTIFY_TYPES = frozenset({
        "task_approval", "session_start", "session_close", "grant_revoke",
        "audit", "blocked", "pre_gate_deny", "info",
    })
    _BROWSER_EVENT_APPROVAL_TYPES = frozenset({
        "sensitive_confirm", "cross_origin_navigate", "popup",
        "download", "file_chooser", "write_request",
    })

    def _on_browser_event(self, event: dict):
        """受控浏览器事件回调：严格白名单、session 隔离与 approval_id 去重；绝不静默放行。"""
        import logging
        import uuid
        from collections import OrderedDict

        log = logging.getLogger(__name__)
        if not isinstance(event, dict):
            return "deny:invalid-event"
        event_type = str(event.get("type") or "")
        # 通知/审计白名单：立即返回 None，即使携带 kind 字段也绝不弹窗。
        if event_type in self._BROWSER_EVENT_NOTIFY_TYPES:
            return None
        # 未知事件类型：记审计（不含 url/detail 等敏感值），默认拒绝且不弹窗。
        if event_type not in self._BROWSER_EVENT_APPROVAL_TYPES:
            log.warning("controlled browser unknown event type rejected: %s", event_type[:64])
            return "deny:unknown-event-type"

        session = getattr(self, "_browser_session", None)
        event_session_id = str(event.get("session_id") or "")
        active_session_id = str(getattr(session, "session_id", "") or "") if session is not None else ""
        if event_session_id and (session is None or event_session_id != active_session_id):
            log.info("controlled browser stale session event rejected: %s", event_type)
            return "deny:stale-session"
        if session is not None and getattr(session, "_closed", False):
            return "deny:stale-session"

        cache = getattr(self, "_browser_approval_cache", None)
        if cache is None:
            cache = OrderedDict()
            self._browser_approval_cache = cache
        approval_id = str(event.get("approval_id") or "")
        if approval_id and approval_id in cache:
            cache.move_to_end(approval_id)
            return cache[approval_id]

        from rivulet.desktop.models import PermissionRequest
        req = PermissionRequest(
            request_id=approval_id or ("breq-" + uuid.uuid4().hex),
            action=str(event.get("kind") or event_type),
            target=str(event.get("detail") or event.get("kind") or event_type),
            risk="敏感或不确定浏览器副作用，需独立确认",
            data_scope=str(event.get("data_scope") or "受控浏览器会话内（仅本次独立确认）"),
            task_id=str(event.get("task_id")
                      or (getattr(session, "task_id", "") if session is not None else "") or ""),
            command_id=str(event.get("run_id")
                         or (getattr(session, "run_id", "") if session is not None else "") or ""),
            source="browser",
            session_id=event_session_id or active_session_id,
            origin=str(event.get("origin") or event.get("target_origin") or ""),
        )
        choice = self._prompt_approval(req, independent_only=True)
        choice_text = str(choice or "deny")
        if choice_text == "allow_once":
            decision = "allow_once"
        elif choice_text.startswith("deny"):
            decision = choice_text
        else:
            decision = f"deny:{choice_text}"
        if approval_id:
            cache[approval_id] = decision
            cache.move_to_end(approval_id)
            while len(cache) > 1024:
                cache.popitem(last=False)
        return decision

    def _on_revoke_requested(self, grant_id: str) -> None:
        """用户在任务授权弹窗中撤销授权：立即失效并落审计。"""
        if str(grant_id).startswith("desktop-") and getattr(self, "_daemon_client", None):
            client = self._daemon_client
            def revoked(ok, error, _):
                if error or not ok:
                    self._settings.set_status("撤销授权失败，请重试")
                self._poll_daemon_approvals()
            self._ipc.submit(("revoke", grant_id), lambda: client.revoke_desktop_grant(grant_id),
                             revoked, control=True)
            return
        if self._browser_session is not None and grant_id:
            try:
                self._browser_session.revoke(grant_id, "用户主动撤销")
            except Exception:
                pass
        service = getattr(self, "_grant_service", None)
        if service is not None and grant_id:
            try:
                service.revoke(grant_id, "用户主动撤销")
            except Exception:
                pass
        if self._browser_grant and getattr(self._browser_grant, "grant_id", "") == grant_id:
            self._browser_grant = None
        try:
            self._workbench.refresh_grants()
        except Exception:
            pass

    def _build_runtime(self):
        if self._runtime is not None:
            return self._runtime
        from rivulet.desktop.attachments import ArtifactStore
        from rivulet.effects.artifact_tool import ControlledArtifactReader
        from rivulet.effects.bootstrap import build_guarded_stream_runtime
        from rivulet.stream.llm import StreamLLM
        from rivulet.stream.runtime import StreamConfig
        from rivulet.stream.screen import capture_frame
        stream_config = StreamConfig()
        llm = StreamLLM()
        screen_source = capture_frame
        executor = None
        if os.environ.get("RIVULET_DAEMON_FAKE") == "1":
            # 仅离线验收开关：不调用真实模型、不操作真实桌面
            from tests.fakes.desktop import FakeExecutor, FakeScreen
            from tests.fakes.model import FakeStreamLLM
            raw_script = os.environ.get("RIVULET_DAEMON_FAKE_SCRIPT", json.dumps(['done "ok"\n']))
            try:
                parsed = json.loads(raw_script)
                script = parsed if isinstance(parsed, list) else [parsed]
            except Exception:
                script = [raw_script]
            llm = FakeStreamLLM(script=script)
            screen_source = FakeScreen()
            executor = FakeExecutor()
            stream_config.reflect = False
            stream_config.save_frames = False
            stream_config.auto_watch = False
        if self._unified_grants is None:
            self._wire_unified_grants()
        rt = build_guarded_stream_runtime(
            stream_config=stream_config,
            llm=llm,
            executor=executor,
            screen_source=screen_source,
            auto_watch=False,
            approval=self._approval,
        )
        # B05：模型可调用的受控附件读取器；与 Controller 共享 ArtifactStore
        self._artifact_store = ArtifactStore(
            resolve_workspace_dir() / "desktop" / "artifacts")
        rt.artifact_reader = ControlledArtifactReader(
            self._artifact_store, rt.effects, self._approval)
        # C06：运行时所有者负责任务终态附件资源清理
        rt.artifact_store = self._artifact_store
        return rt.start()

    def _setup_daemon(self):
        """D05：正式 Qt 产品路径——连接已有 daemon 或安全启动一个，不创建本地执行器。"""
        from rivulet.desktop.daemon_bridge import (
            DaemonConnector, DaemonRuntimeProxy, require_desktop_cua_protocol,
        )
        from rivulet.desktop.composition import Composition
        ws = self._state_file.parent.parent if self._state_file else None
        connector = self._daemon_connector or DaemonConnector(workspace=ws)
        self._daemon_connector = connector
        self._daemon_client = self._daemon_client or connector.connect()
        status = self._daemon_client.status()
        self._emergency_hotkey_status = status.get("emergency_hotkey_status", "unavailable")
        require_desktop_cua_protocol(status)
        self._artifact_store = ArtifactStore(
            connector.workspace / "desktop" / "artifacts")
        cursor_file = connector.workspace / "desktop" / "daemon_cursor.json"
        self._runtime = DaemonRuntimeProxy(self._daemon_client, cursor_file=cursor_file)
        self._composition = Composition()
        self._runtime.snapshots = self._composition.snapshots
        self._approval = None  # 审批经 daemon 队列轮询，GUI 不做本地 EffectRuntime 授权
        return PermissionPolicy(connector.workspace)

    def _setup(self):
        from PySide6.QtCore import QLibraryInfo, QTimer, QTranslator
        from PySide6.QtWidgets import QApplication

        # Qt requires custom WebEngine schemes to be registered before the
        # application object is created. Keep WebEngine optional for the legacy UI.
        if QApplication.instance() is None:
            from rivulet.desktop.workspace_host import register_workspace_scheme
            register_workspace_scheme()
        self._qapp = QApplication.instance() or QApplication(sys.argv)
        from rivulet.desktop.qt_ipc import QtIpc
        self._ipc = QtIpc(self._qapp)
        self._last_workbench_task = None
        # Qt's file picker and standard controls follow the desktop UI language.
        self._qt_translator = QTranslator(self._qapp)
        translations = QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
        if self._qt_translator.load("qtbase_zh_CN", translations):
            self._qapp.installTranslator(self._qt_translator)
        from rivulet.desktop.app_fonts import register_app_fonts
        register_app_fonts()
        self._qapp.setStyleSheet(build_qss(self.theme))
        # P1-6：窗口/任务栏/托盘统一经唯一品牌资源解析器设置 Organic Flow 流体图标
        from rivulet.desktop.icon import generate_assets
        from rivulet.desktop.brand import apply_brand_icon, brand_icon_paths, write_brand_diagnostic
        paths = brand_icon_paths()
        if not paths.get("ok"):
            generate_assets(force=False)
        apply_brand_icon(self._qapp)
        write_brand_diagnostic("desktop_start", extra={
            "icon_sha256": brand_icon_paths().get("ico_sha256", ""),
            "daemon_mode": bool(self._daemon_mode),
        })
        from rivulet.desktop.composition import Composition, register_real_factories
        self._composition = Composition()
        self._bridge = EventBridge()
        if self._daemon_mode:
            pol = self._setup_daemon()
            eff = None
        else:
            # 审批通过 Qt queued signal 传给主线程；工作线程有界等待 resolve()（审计 3.1.6）
            from rivulet.effects.approval import ApprovalBroker
            self._approval = ApprovalBroker(signal=self._bridge.permissionRequired)
            self._runtime = self._build_runtime()
            if not hasattr(self, "_artifact_store"):
                self._artifact_store = ArtifactStore(
                    resolve_workspace_dir() / "desktop" / "artifacts")
            # A06：真实工厂按依赖图拓扑实例化并由 Composition 管理逆序释放
            register_real_factories(self._composition, runtime=self._runtime,
                                    ui=self, approval=self._approval)
            self._composition.start()
            self._runtime.snapshots = self._composition.snapshots
            eff = self._composition.component("effects") or getattr(self._runtime, "effects", None)
            pol = self._composition.component("permission") or (
                eff.permissions if eff is not None else PermissionPolicy(resolve_workspace_dir()))
        self._bridge.permissionRequired.connect(self._on_approval_request)
        self._controller = DesktopController(
            self._runtime, bridge=self._bridge,
            policy=pol, effects=eff,
            staging_dir=resolve_workspace_dir() / "desktop" / "staging",
            snapshots=self._composition.snapshots,
            artifact_store=self._artifact_store,
        )
        # T1：单一组合根创建共享 CUA 服务（窗口提供器、授权 UI 回调、lease、
        # 技能库、浏览器会话管理器、Teach 服务），注入控制器与对话服务。
        from rivulet.desktop.native_composition import get_native_composition
        try:
            self._cua_composition = get_native_composition()
            self._controller.set_cua_adapter(self._cua_composition.adapter,
                                             self._cua_composition)
        except Exception as exc:
            self._cua_composition = None
            try:
                write_brand_diagnostic("cua_composition_failed",
                                       extra={"error": str(exc)[:200]})
            except Exception:
                pass
        self._controller.attach()

        from rivulet.desktop.windows.ambient import AmbientWindow
        from rivulet.desktop.windows.workspace import Workbench
        from rivulet.desktop.windows.settings import SettingsWindow
        from rivulet.desktop.windows.approval import ApprovalDialog

        self._ambient = AmbientWindow(
            theme=self.theme, state_file=self._state_file,
            always_on_top=self._always_on_top,
        )
        from rivulet.desktop.windows.agent_bubble import AgentBubble
        self._agent_bubble = AgentBubble(self.theme)
        self._bubble_task = ""
        self._workbench = Workbench(theme=self.theme)
        from rivulet.desktop.chat import ChatStore
        from rivulet.desktop.chat import ChatService
        from rivulet.desktop.chat_computer import ChatComputer
        from rivulet.desktop.windows.chat_window import ChatWindow
        chat_store = ChatStore(self._state_file.parent / "chat.sqlite3")
        self._chat_service = ChatService(
            chat_store, computer=ChatComputer(self._controller),
            cua_composition=getattr(self, "_cua_composition", None))
        self._chat_window = ChatWindow(
            chat_store, theme=self.theme, service=self._chat_service)
        self._chat_window.taskWorkbenchRequested.connect(self._open_v3_workbench)
        self._chat_window.automationRequested.connect(self._open_automation_workspace)
        self._chat_window.quickInputRequested.connect(self._open_quick_input)
        self._settings = SettingsWindow(
            theme=self.theme, always_on_top=self._always_on_top,
            hotkey=self._hotkey_combo, policy=self._controller.policy,
        )
        # G1.1-R：应用自有顶层窗口统一自绘圆角 chrome（不再回退白色系统标题栏）
        self._chrome = self._build_chrome()
        self._install_all_window_chrome()
        # G1.1 U02/U04：真实授权服务注入工作台授权状态条；品牌标识绑定真实活动
        self._wire_grant_service()
        self._wire_browser_session()
        # P0-1：挂载真实浏览器任务服务与 Qt queued 审批桥（worker → 主线程有界等待）
        from rivulet.desktop.browser_wiring import attach_browser_tasks
        attach_browser_tasks(self, controller=self._controller, grants=self._grant_service)
        # 审批弹窗回调接入控制器：EffectRuntime / 权限门禁经此获得「允许一次/拒绝」
        self._controller.on_permission = self._prompt_approval

        # 常驻入口菜单 → Action（以 Signal 连接，不覆盖私有方法）
        self._chat_window.settingsRequested.connect(self._open_settings)
        self._ambient.openWorkbenchRequested.connect(self._open_chat)
        self._ambient.openSettingsRequested.connect(self._open_settings)
        self._ambient.observeToggleRequested.connect(self._toggle_observe)
        self._ambient.quitRequested.connect(self.stop)

        # 事件 → 视图（queued Signal，主线程槽）
        self._bridge.eventReady.connect(self._on_view_event)
        self._ambient.quick.submitted.connect(self._on_submit)
        self._ambient.quick.rejectionNotified.connect(self._on_rejections)
        self._workbench.submitted.connect(lambda draft: self._on_submit(draft, from_workbench=True))
        self._workbench.navRequested.connect(self._on_workbench_nav)
        self._workbench.stopRequested.connect(self._on_stop)
        self._workbench.rejectionNotified.connect(self._on_rejections)
        self._workbench.v3WorkbenchRequested.connect(self._open_v3_workbench)
        # G1.1 U02：撤销授权必须经服务落审计（UI 已调用服务并等待确认，此处只做审计落库）
        self._workbench.grantRevokeRequested.connect(self._on_grant_revoked)
        from rivulet.cua_preferences import read_cua_preferences
        self._settings.set_cua_preferences(read_cua_preferences(self._state_file.parent.parent))
        self._settings.set_emergency_hotkey_status(getattr(self, "_emergency_hotkey_status", "unavailable"))
        self._settings.cuaPreferencesChanged.connect(self._save_cua_preferences)
        self._settings.blockedCombosChanged.connect(self._save_blocked_combos)
        self._settings.observationToggled.connect(self._on_observe_toggled)
        self._settings.alwaysOnTopToggled.connect(self._set_always_on_top)
        self._settings.themeChanged.connect(self._set_theme)
        self._settings.hotkeyChanged.connect(self._set_hotkey)
        self._settings.reduceMotionChanged.connect(self._set_reduce_motion)
        self._settings.revokeGrantsRequested.connect(self._revoke_grants)
        self._settings.clearHistoryRequested.connect(self._clear_history)

        # 托盘
        from rivulet.desktop.platform.tray import TrayIcon
        self._tray = TrayIcon()
        apply_brand_icon(self, tray_icon=self._tray)
        self._tray.act_quick.triggered.connect(self._ambient.toggle_quick_command)
        self._tray.act_workbench.triggered.connect(self._open_chat)
        self._tray.act_quit.triggered.connect(self.stop)
        self._tray.show()

        # 全局快捷键（冲突时提示并允许改绑，不阻塞启动）
        from rivulet.desktop.platform.hotkey import GlobalHotkey, install_qt_hotkey_filter
        self._hotkey = GlobalHotkey(self._hotkey_combo)
        if not self._hotkey.register():
            self._settings.set_status(self._hotkey.reason or "快捷键冲突，可在上方改绑")
        self._hotkey_filter = install_qt_hotkey_filter(
            self._qapp, self._ambient.toggle_quick_command, lambda: self._hotkey)

        # D05：daemon 侧审批轮询 → 审批弹窗 → 经鉴权 IPC 回写结果
        if self._daemon_mode:
            self._approval_poll_timer = QTimer(self._ambient)
            self._approval_poll_timer.setInterval(400)
            self._approval_poll_timer.timeout.connect(self._poll_daemon_approvals)
            self._approval_poll_timer.start()
            # V3.3：长期任务工作台 IPC 投影轮询（仅 daemon 模式）
            self._v3_poll_timer = QTimer(self._ambient)
            self._v3_poll_timer.setInterval(800)
            self._v3_poll_timer.timeout.connect(self._poll_v3_state)
            self._v3_poll_timer.start()

        self._ambient.show()

    def _poll_hotkey(self):
        if self._hotkey and self._hotkey.poll():
            self._ambient.toggle_quick_command()

    def _open_quick_input(self):
        if not self._ambient.quick.isVisible():
            self._ambient.toggle_quick_command()
        self._ambient.quick.raise_()
        self._ambient.quick.activateWindow()

    def _on_view_event(self, ev):
        # 真实业务事件 → 七态流体角色映射；未验证/停止不伪造完成
        t = ev.type
        bubble = getattr(self, "_agent_bubble", None)
        if bubble is not None and ev.task_id:
            from rivulet.desktop.windows.agent_bubble import execution_status
            if t in ("task.queued", "task.submitted", "task.started"):
                if self._bubble_task != ev.task_id:
                    self._bubble_problem = ""
                self._bubble_task = ev.task_id
                self._bubble_observation = ""
                bubble.show_status(self._ambient, "正在观察屏幕…")
            elif ev.task_id == self._bubble_task:
                if t == "say":
                    self._bubble_observation = ev.payload.get("text", "")
                    bubble.show_status(self._ambient, self._bubble_observation)
                elif t in ("state", "action", "action.result"):
                    label = execution_status(t, ev.payload)
                    if label:
                        if t == "action.result" and not ev.payload.get("ok"):
                            self._bubble_problem = label
                        elif t == "action.result" and ev.payload.get("ok"):
                            self._bubble_problem = ""
                        observation = getattr(self, "_bubble_observation", "") if t == "action" else ""
                        bubble.show_status(self._ambient, f"{observation} · {label}" if observation else label)
                        if t == "action":
                            self._bubble_observation = ""
                elif t in ("task.done", "task.error", "task.stopped", "task.unverified"):
                    status = ev.payload.get("status")
                    if t == "task.done" and status == "completed":
                        message = "任务已完成"
                    elif t == "task.stopped":
                        message = "任务已停止"
                    else:
                        message = getattr(self, "_bubble_problem", "") or "任务尚未完成，请查看对话详情"
                    bubble.show_status(self._ambient, message, duration_ms=8000)
                    self._bubble_task = ""
        state = None
        status_label = ""
        if t in ("task.queued", "task.submitted", "task.started"):
            state = "thinking"
        elif t == "action":
            state = "acting"
        elif t == "state":
            sub = ev.payload.get("state")
            # 运行时观测/思考子状态驱动真实 observing/thinking；不覆盖审批或终态保持
            if sub in ("observing", "thinking") and self._ambient.state() not in (
                    "approval", "completed", "error", "acting"):
                state = sub
        elif t == "approval.requested":
            # permission.required 已由 permissionRequired 信号触发阻塞审批并在结束后恢复，
            # 此处不再于弹窗结束后重入 approval，避免审批完成残留橙色状态。
            state = "approval"
        elif t == "task.done":
            status = ev.payload.get("status")
            state = ("error" if status == "error" else
                     "idle" if status in ("incomplete", "unverified", "max_steps", "stopped")
                     else "completed")
            if state == "idle":
                status_label = "任务未完成"
        elif t == "task.unverified":
            state, status_label = "idle", "未验证"
        elif t == "task.stopped":
            state, status_label = "idle", "已停止"
        elif t == "task.error":
            state = "error"
        if state:
            self._ambient.set_state(state, status_label)
            if state not in ("approval", "completed", "error"):
                self._last_active_state = state
        self._workbench.on_event(ev)
        self._workbench.set_tasks(self._controller.tasks())
        self._ambient.quick.set_recent([x.title for x in self._controller.tasks()])

    _BROWSER_ORDINARY_GRANT_ACTIONS = frozenset({
        "navigate", "read", "click", "scroll", "fill", "browse", "browser_action",
    })

    def _grant_scope_for(self, req, *, independent_only: bool = False) -> dict | None:
        """为已核验归属当前任务/会话的普通动作生成后端无关的任务级 scope。

        - 浏览器：必须核验受控会话、task/run/session 与精确 origin；
        桌面授权由 daemon 的任务会话处理。
        """
        if independent_only:
            return None
        if getattr(req, "source", "") != "browser":
            return None
        session = getattr(self, "_browser_session", None)
        if session is None or getattr(session, "_closed", False):
            return None
        session_id = str(getattr(session, "session_id", "") or "")
        req_session_id = str(getattr(req, "session_id", "") or "")
        if not session_id or not req_session_id or req_session_id != session_id:
            return None
        session_task_id = str(getattr(session, "task_id", "") or "")
        req_task_id = str(getattr(req, "task_id", "") or "")
        if not req_task_id or not session_task_id or req_task_id != session_task_id:
            return None
        task = getattr(self, "_browser_task", None)
        task = task if isinstance(task, dict) else {}
        task_id = str(task.get("task_id") or "")
        if task_id and req_task_id != task_id:
            return None
        session_run_id = str(getattr(session, "run_id", "") or "")
        req_run_id = str(getattr(req, "command_id", "") or "")
        if req_run_id and (not session_run_id or req_run_id != session_run_id):
            return None
        task_run_id = str(task.get("run_id") or "")
        if task_run_id and (not session_run_id or task_run_id != session_run_id):
            return None
        req_run_attr = str(getattr(req, "run_id", "") or "")
        if req_run_attr and req_run_attr != session_run_id:
            return None

        action = str(getattr(req, "action", "") or "").strip().lower()
        if action.startswith("browser."):
            action = action[len("browser."):]
        if action not in self._BROWSER_ORDINARY_GRANT_ACTIONS:
            return None
        target_text = str(getattr(req, "target", "") or "").lower()
        combined = f"{action} {target_text}"
        if getattr(req, "sensitive", False) or any(
            marker in combined
            for marker in ("submit", "sensitive", "cross_origin", "cross-origin", "password", "payment")
        ):
            return None

        try:
            ctx = session.trusted_context()
            origins = tuple(str(o) for o in (task.get("origins") or ()) if str(o or "").strip())
            if not origins:
                ctx_origin = str(getattr(ctx, "origin", "") or "")
                if ctx_origin:
                    origins = (ctx_origin,)
                elif str(getattr(req, "origin", "") or ""):
                    origins = (str(getattr(req, "origin", "")),)
            if not origins:
                return None
            scope = session.prepare_scope(
                str(task.get("goal") or getattr(session, "goal", "") or "浏览网页"),
                origins,
                ("navigate", "read", "click", "scroll", "fill"),
                req_task_id,
                session_run_id or task_run_id or req_run_id,
            )
            scope_resources = list(getattr(scope, "resources", ()) or ())
            scope_actions = sorted(getattr(scope, "actions", ()) or ())
            if not scope_resources or not scope_actions:
                return None
            app_identity = (str(getattr(ctx, "app_identity", "") or "")
                            or str(getattr(session, "app_identity", "") or "")
                            or str(getattr(scope, "app_identity", "") or ""))
            return {
                "app_identity": app_identity,
                "window_identity": session_id,
                "actions": scope_actions,
                "resources": scope_resources,
                "goal_category": getattr(scope, "goal_category", "") or "browser",
                "backend": "browser",
                "candidate_origins": list(task.get("candidate_origins") or ()),
                "confirmation_required": bool(task.get("confirmation_required")),
                "ttl_minutes": 10,
            }
        except Exception:
            return None

    def _browser_grant_identity_ok(self, req) -> bool:
        """确认请求仍绑定当前未关闭的受控浏览器 session / task / run。"""
        if getattr(req, "source", "") != "browser":
            return False
        session = getattr(self, "_browser_session", None)
        if session is None or getattr(session, "_closed", False):
            return False
        session_id = str(getattr(session, "session_id", "") or "")
        if not session_id or str(getattr(req, "session_id", "") or "") != session_id:
            return False
        req_task_id = str(getattr(req, "task_id", "") or "")
        if not req_task_id or req_task_id != str(getattr(session, "task_id", "") or ""):
            return False
        task = getattr(self, "_browser_task", None)
        if isinstance(task, dict) and task.get("task_id") and req_task_id != str(task["task_id"]):
            return False
        req_run = str(getattr(req, "command_id", "") or "")
        if req_run and req_run != str(getattr(session, "run_id", "") or ""):
            return False
        return True

    @staticmethod
    def _is_valid_browser_grant(session, grant) -> bool:
        """严格核验 session.authorize 返回值：active、归属匹配、未过期、注册表内 active。"""
        import time
        from rivulet.kernel.task_grants import GRANT_STATUS_ACTIVE

        if grant is None:
            return False
        gid = str(getattr(grant, "grant_id", "") or "")
        if not gid or getattr(grant, "status", "") != GRANT_STATUS_ACTIVE:
            return False
        if getattr(grant, "revoked_at", None) is not None:
            return False
        session_id = str(getattr(session, "session_id", "") or "")
        task_id = str(getattr(session, "task_id", "") or "")
        if str(getattr(grant, "session_id", "") or "") != session_id:
            return False
        if str(getattr(grant, "task_id", "") or "") != task_id:
            return False
        try:
            if not (float(getattr(grant, "expires_at", 0) or 0) > time.time()):
                return False
        except (TypeError, ValueError):
            return False
        store = getattr(session, "grants", None)
        if store is None or not hasattr(store, "get"):
            return False
        stored = store.get(gid)
        if stored is None or getattr(stored, "status", "") != GRANT_STATUS_ACTIVE:
            return False
        if getattr(stored, "revoked_at", None) is not None:
            return False
        try:
            if not (float(getattr(stored, "expires_at", 0) or 0) > time.time()):
                return False
        except (TypeError, ValueError):
            return False
        return True

    def _prompt_approval(self, req, *, independent_only: bool = False) -> str:
        """同步审批弹窗（主线程调用）：返回 'allow_once' | 'allow_task' | 'deny'。

        进入时驱动流体角色 approval（450ms 脉冲后仍保持 approval 视觉直到真实决定），
        弹窗结束按真实业务状态恢复。任务级 grant 仅在此处（或 GuardedExecutor 非浏览器
        路径各自边界内）单一写入：仅对已核验浏览器请求调用一次 ``session.authorize``，
        校验失败/异常一律降级返回 ``"deny"``，绝不返回虚假的 ``allow_task``。
        """
        from rivulet.desktop.windows.approval import ApprovalDialog
        prev_active = getattr(self, "_last_active_state", "idle") or "idle"
        if prev_active == "approval":
            prev_active = "thinking"
        ambient = getattr(self, "_ambient", None)
        if ambient is not None:
            try:
                ambient.set_state("approval")
            except Exception:
                pass
        scope = None if independent_only else self._grant_scope_for(req, independent_only=independent_only)
        app_name = str((scope or {}).get("app_identity") or "")
        resource_label = "、".join((scope or {}).get("resources") or []) or str(getattr(req, "target", "") or "")
        task = getattr(self, "_browser_task", None)
        task = task if isinstance(task, dict) else {}
        goal_label = str(task.get("goal") or "") if scope is not None else ""
        if independent_only:
            duration_label = "仅本次操作"
            if str(getattr(req, "action", "") or "").lower() == "gui_input":
                capability_note = (
                    "无法核验当前 Windows 桌面或此动作超出任务授权范围。"
                    "请查看底层动作详情，确认后可仅允许本次操作。")
            else:
                capability_note = "本次请求仅支持独立确认。后续其他操作可能再次询问。"
        elif scope is not None:
            duration_label = "当前任务，最长 10 分钟；可随时撤销"
            capability_note = "受控浏览器会话：授权范围内操作不再重复审批；敏感提交、跨域与新标签页需单独确认。"
        else:
            duration_label = "仅本次操作"
            capability_note = ("当前无法建立可验证的任务范围：仅可单次授权，"
                               "敏感或未知操作仍需独立确认。")
        active_grant = getattr(self, "_browser_grant", None)
        grant_id = str(getattr(active_grant, "grant_id", "") or "")
        dlg = ApprovalDialog(
            req, theme=getattr(self, "theme", "dark"), parent=getattr(self, "_workbench", None),
            grant_scope=scope, app_name=app_name, resource_label=resource_label,
            duration_label=duration_label, goal_label=goal_label,
            capability_note=capability_note,
            revoke_entry=bool(grant_id), grant_id=grant_id,
            candidate_origins=tuple(task.get("candidate_origins") or ()),
        )
        result = {}
        dlg.decided.connect(lambda rid, choice: result.update({"rid": rid, "choice": choice}))
        if grant_id:
            dlg.revokeRequested.connect(self._on_revoke_requested)
        try:
            dlg.exec()
        except Exception:
            return "deny"
        finally:
            try:
                if ambient is not None and ambient.state() == "approval":
                    ambient.set_state(prev_active)
            except Exception:
                pass
        choice = result.get("choice", "deny")
        if choice not in ("allow_once", "allow_task", "deny"):
            choice = "deny"
        # 业务层兜底：scope 为空或独立确认时绝不接受 allow_task（如合成信号/异常触发）。
        if choice == "allow_task" and (scope is None or independent_only):
            choice = "deny"
        if choice != "allow_task":
            # allow_once 不创建任务级 grant；deny 保持原状态。
            return choice

        # choice == "allow_task"：唯一写入点，严格核验返回值，任何失败返回 "deny"。
        session = getattr(self, "_browser_session", None)
        if not self._browser_grant_identity_ok(req) or session is None:
            self._browser_grant = None
            return "deny"
        grant = None
        try:
            ctx = session.trusted_context()
            origin = str(getattr(req, "origin", "") or "") or str(
                ((scope or {}).get("resources") or [resource_label])[0])
            grant = session.authorize(
                ctx, {"kind": "browse", "target": origin},
                user_approval_id=str(getattr(req, "request_id", "") or ""),
                ttl_s=600.0,
            )
            if self._is_valid_browser_grant(session, grant):
                self._browser_grant = grant
                return "allow_task"
        except Exception:
            pass
        # 若服务已创建但归属/状态不合法的 grant，尽力立即撤销，避免残留活动授权。
        bad_gid = str(getattr(grant, "grant_id", "") or "")
        if bad_gid:
            try:
                session.revoke(bad_gid, "任务授权归属或状态核验失败")
            except Exception:
                pass
        self._browser_grant = None
        return "deny"

    def request_browser_task_grant(self, info: dict) -> str:
        """浏览器任务 runner 的主线程任务级授权入口（供 A / 主 Agent 经 Qt queued 信号调用）。

        ``info`` 字段：``goal``、``origins``、``task_id``、``run_id``、``session_id``，
        可选 ``action``（默认 ``"browse"``）、``origin``、``target``、``request_id``/``approval_id``。
        返回 ``"allow_task"``（已确认创建且处于 active 状态的任务级 grant）或 ``"deny"``。
        """
        if not isinstance(info, dict):
            return "deny"
        from rivulet.desktop.models import PermissionRequest

        session = getattr(self, "_browser_session", None)
        if session is None or getattr(session, "_closed", False):
            return "deny"
        origins = tuple(str(o) for o in (info.get("origins") or ()) if str(o or "").strip())
        task_id = str(info.get("task_id") or getattr(session, "task_id", "") or "")
        run_id = str(info.get("run_id") or getattr(session, "run_id", "") or "")
        session_id = str(info.get("session_id") or "")
        # 若外层尚未填充 _browser_task，仅在 session/task 一致的前提下补齐展示与 scope 上下文。
        task = getattr(self, "_browser_task", None)
        if not isinstance(task, dict) or not task:
            if task_id and task_id == str(getattr(session, "task_id", "") or ""):
                self._browser_task = {
                    "goal": str(info.get("goal") or ""),
                    "origins": origins,
                    "task_id": task_id,
                    "run_id": run_id,
                }
        import uuid
        req = PermissionRequest(
            request_id=str(info.get("request_id") or info.get("approval_id") or "")
            or ("breq-" + uuid.uuid4().hex),
            action=str(info.get("action") or "browse"),
            target=str(info.get("target") or "、".join(origins) or info.get("origin") or "受控浏览器"),
            risk=str(info.get("risk") or "浏览器任务级授权（限域限动作，最长 10 分钟）"),
            data_scope=str(info.get("data_scope") or "受控浏览器会话内指定 origin"),
            task_id=task_id,
            command_id=run_id,
            source="browser",
            session_id=session_id,
            origin=str(info.get("origin") or (origins[0] if origins else "") or ""),
        )
        choice = self._prompt_approval(req, independent_only=False)
        if choice == "allow_task" and self._is_valid_browser_grant(session, self._browser_grant):
            return "allow_task"
        return "deny"

    def _browser_task_approval_slot(self, info: dict) -> str:
        """``request_browser_task_grant`` 的槽别名，便于 Qt Signal 直连命名。"""
        return self.request_browser_task_grant(info)

    def _on_approval_request(self, req):
        """来自 ApprovalBroker 的 queued signal（主线程槽）：弹窗并回写有界结果。

        桌面任务范围由 daemon 提供，用户确认后将决定回写给 daemon。
        没有可核验范围的操作使用单次确认。此处不创建后台授权。
        """
        # 只有后台提供经过核验的范围时才展示任务级授权。
        daemon_client = getattr(self, "_daemon_client", None)
        scope = getattr(req, "task_scope", None)
        if (daemon_client is not None and isinstance(scope, dict)
                and scope.get("backend") == "desktop" and scope.get("mode") == "session"
                and req.action == "gui_input"):
            from rivulet.desktop.windows.approval import ApprovalDialog
            dlg = ApprovalDialog(
                req, theme=getattr(self, "theme", "dark"), parent=self._workbench,
                grant_scope=scope, app_name=scope.get("app_identity", ""),
                resource_label="当前 Windows 桌面，包含跨窗口操作",
                duration_label="当前任务结束或撤销前",
                capability_note=("允许后，智能体可跨窗口连续点击、输入和使用导航键。"
                                 "部分控件无法识别用途，点击或回车可能产生实际影响。"
                                 "敏感或无法核验的操作会停止，可随时撤销。"),
            )
            result = {}
            dlg.decided.connect(lambda _rid, value: result.update(choice=value))
            ambient = getattr(self, "_ambient", None)
            previous = getattr(self, "_last_active_state", "thinking") or "thinking"
            if ambient is not None:
                ambient.set_state("approval")
            try:
                dlg.exec()
            finally:
                if ambient is not None and ambient.state() == "approval":
                    ambient.set_state(previous if previous != "approval" else "thinking")
            choice = result.get("choice", "deny")
            if choice == "allow_task":
                from rivulet.effects.desktop_authority import restore_approved_window
                if scope.get("window_handle"):
                    restore_approved_window(scope)
        elif daemon_client is not None and req.action == "gui_input":
            choice = "deny"
        else:
            choice = self._prompt_approval(req, independent_only=daemon_client is not None)
        if choice not in ("allow_once", "allow_task", "deny"):
            choice = "deny"
        rid = getattr(req, "request_id", "")
        if daemon_client is not None:
            def resolved(value, error, _):
                if error or not value:
                    self._seen_approvals.discard(rid)
                    self._settings.set_status("审批回写失败或请求已过期，请检查任务状态")
                    return
                self._settings.set_status(f"审批 {req.action}：决定已写入后台")
            self._ipc.submit(("approval", rid), lambda: daemon_client.resolve(rid, choice),
                             resolved, control=True)
            return
        elif getattr(self, "_approval", None) is not None:
            self._approval.resolve(rid, choice)
        if choice == "allow_task":
            label = "已授权本任务"
        elif choice == "allow_once":
            label = "已允许一次"
        else:
            label = "已拒绝"
        settings = getattr(self, "_settings", None)
        if settings is not None:
            try:
                settings.set_status(f"审批 {req.action} {req.target}：{label}")
            except Exception:
                pass

    def _poll_daemon_approvals(self):
        """D05：轮询 daemon 待审批队列，恢复/展示审批并回写唯一决定。"""
        if self._daemon_client is None:
            return
        client = self._daemon_client
        grants = self._workbench._grant_bar.grant_service()
        def poll():
            return client.approvals(), grants.list_grants()
        def received(value, error, _):
            if error:
                return
            pending, items = value
            self._workbench.set_grants(items)
            self._show_pending_approvals(pending)
        self._ipc.submit("approval-poll", poll, received)

    def _show_pending_approvals(self, pending):
        for info in pending:
            rid = str(info.get("request_id") or "")
            if not rid or rid in self._seen_approvals:
                continue
            self._seen_approvals.add(rid)
            from rivulet.desktop.models import PermissionRequest
            req = PermissionRequest(
                request_id=rid, action=str(info.get("action", "")),
                target=str(info.get("target", "")), risk=str(info.get("risk", "")),
                data_scope=str(info.get("data_scope", "")),
                task_id=str(info.get("task_id", "")),
                task_scope=info.get("task_scope"),
            )
            self._on_approval_request(req)

    def _open_settings(self):
        self._settings.show()
        self._settings.raise_()
        client = getattr(self, "_daemon_client", None)
        if client is not None:
            def update(value, error, _):
                status = "unavailable" if error else (value or {}).get("emergency_hotkey_status", "unavailable")
                self._settings.set_emergency_hotkey_status(status)
            self._ipc.submit("emergency-hotkey-status", client.status, update, control=True)

    def _save_cua_preferences(self, auto_approve: bool, max_steps: int) -> None:
        from rivulet.cua_preferences import save_cua_preferences
        try:
            save_cua_preferences(self._state_file.parent.parent, auto_approve=auto_approve,
                                 max_steps=max_steps)
            self._settings.set_status("CUA 权限与步骤设置已保存")
        except (OSError, ValueError) as exc:
            self._settings.set_status(f"保存失败：{exc}")

    def _save_blocked_combos(self, combos: list[str]) -> None:
        from rivulet.cua_preferences import read_cua_preferences, save_cua_preferences
        workspace = self._state_file.parent.parent
        try:
            prefs = read_cua_preferences(workspace)
            save_cua_preferences(workspace, auto_approve=prefs["auto_approve"],
                                 max_steps=prefs["max_steps"], blocked_combos=combos)
            self._settings.set_status("CUA 禁止按键列表已保存")
        except (OSError, ValueError) as exc:
            self._settings.set_status(f"保存失败：{exc}")
            self._settings.set_cua_preferences(read_cua_preferences(workspace))

    def _on_observe_toggled(self, enabled: bool):
        """主动观察开关：同步常驻入口状态并写入运行时热配置（默认关闭）。"""
        self._ambient.set_observing(enabled)
        self._ambient.set_state("observing" if enabled else "idle")
        def done(value, error, _):
            self._settings.set_status(f"设置失败：{error}" if error else
                                      "主动观察已开启" if enabled else "主动观察已关闭")
        self._ipc.submit(("observe", bool(enabled)),
            lambda: self._runtime.update_config({"proactive_watch": bool(enabled)}), done, control=True)

    def _set_hotkey(self, combo: str):
        """热键改绑：注销旧热键、注册新热键并持久化。"""
        if self._hotkey:
            self._hotkey.unregister()
        from rivulet.desktop.platform.hotkey import GlobalHotkey
        self._hotkey_combo = combo
        self._hotkey = GlobalHotkey(combo)
        ok = self._hotkey.register()
        self._settings.set_status(
            f"快捷键已改为 {combo}" if ok else f"改绑失败：{self._hotkey.reason}"
        )
        self._save_state()

    def _set_reduce_motion(self, enabled: bool):
        """减少动态：切换静态关键帧并停止流体 timer，业务状态文字仍更新。"""
        orb = getattr(self._ambient, "_orb", None)
        if orb is not None and hasattr(orb, "setReduceMotion"):
            orb.setReduceMotion(enabled)

    def _revoke_grants(self):
        self._controller.policy.clear_history()
        client = getattr(self, "_daemon_client", None)
        def revoke():
            return all(client.revoke_desktop_grant(g["grant_id"]) for g in client.desktop_grants()) if client else True
        def done(ok, error, _):
            self._settings.set_status("部分后台授权撤销失败，请检查工作台" if error or not ok else "已撤销全部授权")
        self._ipc.submit("revoke-all", revoke, done, control=True)

    def _clear_history(self):
        self._controller.policy.clear_history()
        self._settings.set_status("已清除授权历史；任务日志未改动")

    def _on_submit(self, draft, *, from_workbench: bool = False):
        if not from_workbench:
            self._open_chat()
            if self._chat_window.submit_desktop_draft(draft):
                self._ambient.quick.clear_draft()
                self._ambient.quick.hide()
                self._ambient._after_quick_closed()
            else:
                self._ambient.quick.set_status("请检查对话状态或模型设置")
            return
        def submitted(tid, error, _):
            self._workbench.set_submitting(False)
            if error or not tid:
                self._workbench.set_submit_status(f"提交失败：{error or '请输入任务或有效附件'}")
                return
            self._last_workbench_task = tid
            self._workbench.set_submit_status(f"任务 {tid[:8]} 已提交", accepted=True)
        if self._ipc.submit("workbench-submit", lambda: self._controller.submit(draft, source="desktop"),
                            submitted, control=True, context={"source": "desktop"}):
            self._workbench.set_submitting(True)
            self._workbench.set_submit_status("正在提交任务…")

    def _on_stop(self):
        tid = self._last_workbench_task
        if not tid:
            self._workbench.set_submit_status("没有可停止的工作台任务")
            return
        self._workbench.set_submit_status("正在停止，等待后台确认…")
        def stopped(ok, error, _):
            if error or not ok:
                self._workbench.set_submit_status("停止请求失败或任务已结束，请检查状态")
        self._ipc.submit(("stop", tid), lambda: self._runtime.cancel_task(tid),
                         stopped, control=True, context={"task_id": tid})

    def _on_rejections(self, bad):
        for name, reason in bad:
            self._ambient.quick.set_status(f"附件拒绝：{name} — {reason}")

    def _open_workbench(self):
        self._workbench.set_tasks(self._controller.tasks())
        self._workbench.show()
        self._workbench.raise_()

    def _open_chat(self):
        self._chat_window.show()
        self._chat_window.raise_()
        self._chat_window.activateWindow()

    def _on_workbench_nav(self, key):
        if key == "chat":
            self._open_chat()
        elif key == "settings":
            self._open_settings()
            self._settings.raise_()
            self._settings.activateWindow()
        elif key == "automation":
            self._open_v3_workbench()
            self._v3_workbench._nav.setCurrentRow(1)
        elif key == "history":
            self._workbench.show_task_history()
        elif key == "new_task":
            self._workbench.focus_composer()

    def _open_v3_workbench(self):
        """V3.3：打开长期任务/审批工作台（IPC DTO 驱动，只读投影 + 显式命令）。"""
        if self._v3_workbench is None:
            from rivulet.desktop.windows.v3_workbench import V3Workbench
            from rivulet.canvas import available as canvas_available
            self._v3_workbench = V3Workbench(theme=self.theme, canvas_available=canvas_available())
            self._v3_workbench.workspaceRequested.connect(self._open_workspace_destination)
            self._v3_workbench.commandRequested.connect(self._on_v3_command)
            self._v3_workbench.browserLaunchRequested.connect(self._on_v3_browser_launch)
            self._v3_workbench.openCanvasRequested.connect(lambda _tid: self._on_v3_browser_launch())
            self._v3_workbench.canvasInstallRequested.connect(self._on_v3_install_canvas)
            self._v3_workbench.canvasUrlInstallRequested.connect(self._on_v3_install_canvas_url)
            self._install_window_chrome(self._v3_workbench, "workbench")
        from rivulet.canvas import available as canvas_available
        self._v3_workbench.set_canvas_available(canvas_available())
        self._poll_v3_state()
        self._v3_workbench.show()
        self._v3_workbench.raise_()

    def _open_workspace_destination(self, destination):
        if destination == "chat":
            self._open_chat()
        elif destination == "teach":
            self._open_chat()
            self._chat_window._open_teach()
        elif destination == "knowledge":
            self._open_chat()
            self._chat_window._open_capabilities(tab=1)
        elif destination == "automation":
            self._open_automation_workspace()

    def _open_automation_workspace(self):
        self._open_v3_workbench()
        self._v3_workbench._nav.setCurrentRow(4)

    def _poll_v3_state(self):
        """从 daemon 的 /v3/* 读取投影；任何异常仅静默跳过，不阻塞其它页面。"""
        if self._daemon_client is None or self._v3_workbench is None:
            return
        client = self._daemon_client
        selected = self._v3_workbench._selected_task_id()
        def poll():
            state = {key: client.v3_get(key).get("items") or []
                     for key in ("tasks", "approvals", "inbox")}
            state["runs"] = (client.v3_get(f"tasks/{selected}/runs").get("items") or []
                             if selected else [])
            state["events"] = (client.v3_get(f"tasks/{selected}/events").get("items") or []
                               if selected else [])
            state["workflows"] = client.v3_get("workflows").get("items") or []
            return state
        def received(value, error, _):
            if not error and self._v3_workbench is not None:
                self._v3_workbench.set_state(**value)
        self._ipc.submit("v3-poll", poll, received)

    def _on_v3_command(self, envelope: dict):
        if self._daemon_client is None:
            if self._v3_workbench is not None:
                self._v3_workbench._status.setText("后台服务尚未连接，无法提交任务命令。")
            return
        client = self._daemon_client
        def completed(value, error, _):
            if error and self._v3_workbench is not None:
                self._v3_workbench._status.setText(f"命令失败：{error}")
            elif not error:
                self._poll_v3_state()
        self._ipc.submit(("v3-command", str(envelope.get("request_id") or id(envelope))),
                         lambda: client.v3_command(envelope), completed, control=True)

    def _on_v3_install_canvas(self):
        """Install only the checked static resources of a user-selected wheel."""
        from PySide6.QtWidgets import QFileDialog, QMessageBox
        from rivulet.canvas import available
        from rivulet.canvas.manager import install
        path, _ = QFileDialog.getOpenFileName(
            self._v3_workbench, "选择可信的 Rivulet Canvas 安装包", "",
            "Python wheel (*.whl)")
        if not path:
            return
        try:
            install(path)
        except (OSError, ValueError, __import__("zipfile").BadZipFile) as exc:
            QMessageBox.warning(self._v3_workbench, "画布安装失败", str(exc))
            return
        self._canvas_install_finished()

    def _canvas_install_finished(self):
        from rivulet.canvas import available
        if self._v3_workbench is not None:
            self._v3_workbench.set_canvas_available(available())
            self._v3_workbench._status.setText("画布已安装")
        self._on_v3_browser_launch()

    def _on_v3_install_canvas_url(self):
        from PySide6.QtWidgets import QInputDialog, QMessageBox
        from rivulet.canvas.manager import OFFICIAL_URL, install_url
        url, ok = QInputDialog.getText(
            self._v3_workbench, "从链接安装画布",
            "粘贴官方 GitHub Canvas 发布链接", text=OFFICIAL_URL)
        if not ok or not url.strip():
            return
        if self._v3_workbench is not None:
            self._v3_workbench._status.setText("正在下载并校验画布…")

        def finished(value, error, _):
            if error:
                if self._v3_workbench is not None:
                    self._v3_workbench._status.setText("画布安装失败")
                QMessageBox.warning(self._v3_workbench, "画布安装失败", str(error))
                return
            self._canvas_install_finished()

        self._ipc.submit("canvas-url-install", lambda: install_url(url.strip()), finished)

    def _on_v3_browser_launch(self):
        """一次性 256-bit ticket → URL fragment 启动本地浏览器画布。"""
        import webbrowser
        from rivulet.canvas import available
        if not available():
            self._on_v3_install_canvas()
            return
        if self._daemon_client is None:
            return
        client = self._daemon_client
        def done(ticket, error, _):
            if error:
                if self._v3_workbench is not None:
                    self._v3_workbench._status.setText(f"浏览器启动失败：{error}")
                return
            webbrowser.open(f"{client.base}/v3/canvas/index.html#{ticket}")
        self._ipc.submit("browser-ticket", client.v3_ticket, done, control=True)

    def _toggle_observe(self):
        """右键菜单观察开关：切换控制中心复选框，由 observationToggled 统一生效。"""
        self._settings.set_observing(not self._settings.observing)

    def _set_always_on_top(self, enabled: bool):
        from PySide6.QtCore import Qt
        flag = Qt.WindowType.WindowStaysOnTopHint
        flags = self._ambient.windowFlags() & ~flag
        if enabled:
            flags |= flag
        self._ambient.setWindowFlags(flags)
        self._ambient.show()

    def _set_theme(self, theme: str):
        self.theme = theme
        if getattr(self, "_agent_bubble", None):
            self._agent_bubble.set_theme(theme)
        if self._qapp:
            self._qapp.setStyleSheet(build_qss(theme))
        if self._ambient:
            self._ambient.set_theme(theme)
        if self._settings:
            self._settings.set_theme(theme)
        if self._workbench and hasattr(self._workbench, "set_theme"):
            self._workbench.set_theme(theme)
        if self._chat_window:
            self._chat_window.set_theme(theme)
        if self._v3_workbench and hasattr(self._v3_workbench, "set_theme"):
            self._v3_workbench.set_theme(theme)
        # G1.1-R：主题切换后重刷自绘 chrome 与原生窗口框架
        try:
            from rivulet.desktop.windows.window_chrome import set_theme as refresh_chrome_theme
            refresh_chrome_theme(theme)
        except Exception:
            pass
        chrome = getattr(self, "_chrome", None)
        if chrome is not None:
            try:
                chrome.refresh([self._workbench, self._chat_window, self._settings])
                if self._v3_workbench is not None:
                    chrome.refresh([self._v3_workbench])
            except Exception:
                pass
        self._save_state()

    def _save_state(self):
        """持久化非敏感 UI 偏好（观察状态默认关闭，重启不自动恢复）。"""
        try:
            import json
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            data = {}
            if self._state_file.exists():
                try:
                    data = json.loads(self._state_file.read_text(encoding="utf-8"))
                except Exception:
                    data = {}
            data.update({"theme": self.theme, "theme_preferences_version": 1, "always_on_top": self._always_on_top,
                         "hotkey": self._hotkey_combo})
            self._state_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def start(self):
        from rivulet.desktop.instance import DesktopInstance
        instance = DesktopInstance()
        if not instance.acquire():
            # Hand over through the owner's event loop, then acquire the same
            # lock before creating any windows. The daemon remains attached.
            requested = instance.request_restart()
            if not requested:
                requested = instance.stop_legacy_owner()
            if not requested or not instance.wait_acquire():
                print("[desktop] 现有桌面实例未完成重启。请从托盘退出旧版 Rivulet 后重试。",
                      file=sys.stderr)
                return 5
        try:
            self._lc.add("qt", self._setup, self._teardown)
            self._lc.start()
            def activate():
                if self._ambient is not None:
                    self._ambient.show()
                    self._ambient.raise_()
                    if not self._ambient.quick.isVisible():
                        self._ambient.toggle_quick_command()
            if not instance.listen(activate, restart=self.stop):
                self._lc.stop()
                return 5
            if getattr(self, "_show_chat_on_start", False):
                from PySide6.QtCore import QTimer
                QTimer.singleShot(0, self._open_chat)
            return self._qapp.exec()
        finally:
            instance.close()

    def _teardown(self):
        if getattr(self, "_ipc", None):
            self._ipc.close()
        if self._chat_service and not self._chat_service.drained():
            raise RuntimeError("聊天请求仍在退出中，资源不能提前释放")
        # P0-1：取消/停止/退出时撤销浏览器授权、关闭会话与审批桥
        svc = getattr(self, "_browser_task_service", None)
        if svc is not None:
            try:
                svc.close()
            except Exception:
                pass
        bridge = getattr(self, "_browser_approval_bridge", None)
        if bridge is not None:
            try:
                bridge.shutdown()
            except Exception:
                pass
        try:
            from rivulet.desktop.brand import write_brand_diagnostic
            write_brand_diagnostic("desktop_exit")
        except Exception:
            pass
        if self._approval_poll_timer:
            self._approval_poll_timer.stop()
        if self._v3_poll_timer:
            self._v3_poll_timer.stop()
        # 托盘与全局热键属于 GUI 生命周期资源，daemon 模式退出时同样必须释放，避免托盘残影
        if self._hotkey_timer:
            self._hotkey_timer.stop()
        if self._hotkey_filter and self._qapp:
            self._qapp.removeNativeEventFilter(self._hotkey_filter)
            self._hotkey_filter = None
        if self._hotkey:
            self._hotkey.unregister()
        if self._tray:
            self._tray.hide()
        if self._daemon_mode:
            # D05-A：GUI 退出仅解除事件订阅，daemon 及其任务继续运行
            if self._controller:
                self._controller.detach()
            if self._runtime:
                self._runtime.close()
            return
        if self._approval and not self._detach_on_close:
            self._approval.close()
        if self._controller:
            # B06：GUI 关闭仅解绑事件订阅，不释放/清理运行中任务的附件与快照
            if self._detach_on_close:
                self._controller.detach()
            else:
                self._controller.close()
        # B06：GUI/daemon 解耦——仅在显式退出 daemon 时停止后台运行时与组合根
        if not self._detach_on_close:
            self.shutdown_daemon()

    def shutdown_daemon(self) -> None:
        """显式退出后台 daemon：停止运行时与组合根（GUI 仅关闭时不会调用）。"""
        if self._daemon_mode:
            if getattr(self, "_runtime", None) is not None:
                self._runtime.shutdown()
            return
        if getattr(self, "_runtime", None) is not None:
            try:
                self._runtime.close()
            except Exception:
                pass
        if getattr(self, "_composition", None) is not None:
            try:
                self._composition.stop()
            except Exception:
                pass
        if getattr(self, "_cua_composition", None) is not None:
            try:
                from rivulet.desktop.native_composition import reset_native_composition
                reset_native_composition()
            except Exception:
                pass
            self._cua_composition = None

    def stop(self):
        if self._chat_service and not self._chat_service.begin_shutdown():
            if self._chat_window:
                self._chat_window.set_drain_status()
                self._chat_window.show()
            if self._chat_stop_timer is None:
                from PySide6.QtCore import QTimer
                self._chat_stop_timer = QTimer(self._qapp)
                self._chat_stop_timer.setInterval(100)
                self._chat_stop_timer.timeout.connect(self._finish_stop_if_drained)
                self._chat_stop_timer.start()
            return
        self._finish_stop()

    def _finish_stop_if_drained(self):
        if self._chat_service and self._chat_service.drained():
            self._chat_stop_timer.stop()
            self._finish_stop()

    def _finish_stop(self):
        if self._chat_window:
            self._chat_window._exiting = True
        self._lc.stop()
        if self._qapp:
            self._qapp.quit()


def main(*, theme: str = "light", runtime=None, always_on_top: bool = True,
         hotkey: str = "ctrl+space", daemon_mode: bool = False,
         daemon_connector=None, daemon_client=None,
         daemon_shutdown: bool = False, show_chat: bool = False) -> int:
    """Qt 桌面入口（feature flag 由调用方或 entry.py 判定）。

    D05：正式 Qt 产品路径默认走 daemon 模式；连接/鉴权失败明确报错并返回非零，
    绝不静默回退为无门禁本地运行时。
    """
    from rivulet.desktop.daemon_bridge import (
        DaemonAuthError, DaemonConnectionError, DaemonProtocolError,
    )
    if daemon_shutdown and daemon_connector is not None:
        try:
            client = daemon_connector.connect()
        except (DaemonAuthError, DaemonConnectionError) as e:
            print(f"[desktop] 无法连接 daemon: {e}", file=sys.stderr)
            return 3
        res = daemon_connector.shutdown(client)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("completed") else 4
    if not qt_available():
        print("[desktop] PySide6 未安装；请安装可选依赖后启动 Qt 桌面角色：pip install -e '.[desktop]'",
              file=sys.stderr)
        return 2
    try:
        app = DesktopApp(theme=theme, runtime=runtime, always_on_top=always_on_top,
                         hotkey=hotkey, daemon_mode=daemon_mode,
                         daemon_connector=daemon_connector, daemon_client=daemon_client)
        app._show_chat_on_start = show_chat
    except (DaemonAuthError, DaemonConnectionError) as e:
        print(f"[desktop] daemon 连接失败（禁止回退本地执行器）: {e}", file=sys.stderr)
        return 3
    try:
        return app.start()
    except DaemonProtocolError as e:
        print(f"[desktop] {e}", file=sys.stderr)
        # pythonw/快捷方式没有控制台，仍需让用户看到升级提示。
        if app._qapp is not None:
            from rivulet.desktop.windows.surface_dialogs import warning
            warning(None, "Rivulet 后台版本不兼容", str(e))
        return 3
