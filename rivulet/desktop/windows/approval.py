"""任务授权弹窗（G1.1 B 包）：标题 + 说明 + 四行键值 + 三个动作按钮。

对应设计稿 PDF 第 3 页「任务授权」：Jade Glass 卡片、宽 440–520 DIP、
标题 18–20 DIP、内边距 24 DIP、分组间距 12–16 DIP。

授权语义（硬性）：

- **本弹窗不判定授权是否有效**——授权决策属于 C 的 `TaskGrantService`；
  弹窗只负责**展示 C 提供的数据**（`grant_scope`）并**提交请求**（`decided` 信号）；
- 弹窗**自身绝不触发任何动作**，结果由主 Agent 接线到 C 的服务处理
  （过期 / 任务结束 / 重复点击 / 错误）；
- 「允许本任务」按钮**只在 C 判定该请求可授予 scope 时**才出现：
  `grant_scope is None` → 保守默认不展示可复用授权（高风险操作仅提供独立审批）；
- **默认焦点在「拒绝」**，Esc / 关闭窗口一律视为拒绝，**绝不自动授权**；
- 目标 URL / 长域名必须可换行展示，不隐藏关键范围。
"""
from __future__ import annotations

import os
from typing import Any, Mapping

from PySide6.QtCore import Qt, Signal, QTimer
from PySide6.QtWidgets import (
    QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton,
    QSizePolicy, QVBoxLayout, QScrollArea, QWidget,
)

from rivulet.desktop.models import PermissionRequest
from rivulet.desktop.theme import METRICS, palette, rgba

#: 原始动作标识 → 中文显示（未知标识按原文展示，不隐藏）
ACTION_LABELS: dict[str, str] = {
    "browse": "浏览",
    "navigate": "导航",
    "click": "点击",
    "scroll": "滚动",
    "move": "移动指针",
    "key": "按键",
    "fill": "填写表单",
    "type": "普通输入",
    "input": "普通输入",
    "read": "读取",
    "write": "写入",
    "send": "发送",
    "upload": "上传",
    "download": "下载",
    "screenshot": "截图",
    "focus": "切换窗口",
    "observe": "观察",
    "gui_input": "桌面鼠标或键盘输入",
}

#: 默认动作短语（模型/服务未给出具体动作时）
DEFAULT_ACTION_PHRASE = "访问"

#: 没有可授予 scope 时（grant_scope 为空）的授权期限文案
SINGLE_USE_DURATION = "仅本次操作"
TASK_DURATION = "当前任务"

#: 无真实 app 身份时的诚实文案（绝不把 frame:114:click... 显示为目标应用）
UNKNOWN_APP_LABEL = "未知应用（需单独确认）"
UNKNOWN_RESOURCE_LABEL = "未知资源（需单独确认）"
DESKTOP_ACTION_LABELS = {
    "click": "点击", "move": "移动指针", "drag": "拖动",
    "scroll": "滚动", "type": "输入文字", "key": "按键",
}
DETAIL_TOGGLE_TEXT = "查看底层动作详情"
DETAIL_TOGGLE_OPEN_TEXT = "收起底层动作详情"


def _is_synthetic_target(text: str) -> bool:
    """识别像素执行器的内部合成动作串，禁止伪装成目标应用或资源。"""
    value = str(text or "").strip().lower()
    if not value:
        return True
    return ("frame:" in value
            or value.startswith(("click(", "type(", "scroll(", "press(",
                                 "move(", "screenshot(", "gui_input", "doubleclick(")))

#: 审批弹窗共用的原生窗口框架控制器（避免每个弹窗各建一个控制器）
_SHARED_CHROME: Any = None


def _shared_chrome_controller() -> Any:
    """返回进程内共用的 ``WindowChromeController``（首次调用时创建）。"""
    global _SHARED_CHROME
    if _SHARED_CHROME is None:
        from rivulet.desktop.windows.window_chrome import WindowChromeController

        _SHARED_CHROME = WindowChromeController()
    return _SHARED_CHROME


def _scope_get(scope: Any, *names: str, default: Any = None) -> Any:
    """从 dict 或对象形式的 scope 中读取字段（兼容 C 的 dataclass 与 dict 形态）。"""
    if scope is None:
        return default
    for name in names:
        if isinstance(scope, Mapping):
            if name in scope and scope[name] is not None:
                return scope[name]
            continue
        value = getattr(scope, name, None)
        if value is not None:
            return value
    return default


def _alpha_border(color: str, alpha: float) -> str:
    """把十六进制色转成带 alpha 的 CSS 色；已是 rgba(...) 则保持原样。"""
    text = str(color or "").strip()
    if not text:
        return rgba("#C7DFD1", alpha)
    if text.startswith(("rgba(", "rgb(")):
        return text
    try:
        return rgba(text, alpha)
    except (ValueError, TypeError):  # pragma: no cover - 非法 token 回退装饰线
        return rgba("#C7DFD1", alpha)


def _as_text_tuple(value: Any) -> tuple[str, ...]:
    """把 scope 里的 actions / resources 归一成字符串元组（保持顺序，去重）。"""
    if value is None:
        return ()
    if isinstance(value, str):
        items: list[Any] = [value]
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
    else:
        try:
            items = list(value)
        except TypeError:
            items = [value]
    out: list[str] = []
    for item in items:
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return tuple(out)


class ApprovalDialog(QDialog):
    """任务授权弹窗：默认拒绝，必须显式选择「仅允许一次」或「允许本任务」。"""

    decided = Signal(str, str)  # (request_id, "deny" | "allow_once" | "allow_task")
    revokeRequested = Signal(str)  # grant_id：用户在任务执行中主动撤销授权

    def __init__(self, req: PermissionRequest, *, theme: str = "dark", parent=None,
                 grant_scope: dict | None = None,
                 app_name: str = "",
                 resource_label: str = "",
                 duration_label: str = "",
                 goal_label: str = "",
                 capability_note: str = "",
                 revoke_entry: bool = False,
                 grant_id: str = "",
                 action_labels: Mapping[str, str] | None = None,
                 candidate_origins: tuple[str, ...] | list[str] = (),
                 risk_label: str = ""):
        super().__init__(parent)
        self._req = req
        self._request_id = str(getattr(req, "request_id", "") or "")
        self._theme = theme
        self._grant_scope = dict(grant_scope) if grant_scope else None
        self._app_name = str(app_name or "")
        self._resource_label = str(resource_label or "")
        self._duration_label = str(duration_label or "")
        self._goal_label = str(goal_label or "")
        self._capability_note = str(capability_note or "")
        self._revoke_entry = bool(revoke_entry)
        self._grant_id = str(grant_id or "")
        # G1.1-R3：真实候选域名（非已授权目标）与风险提示，保持旧参数签名兼容。
        self._candidate_origins = _as_text_tuple(candidate_origins)
        self._risk_label = str(risk_label or "")
        self._action_labels = dict(ACTION_LABELS)
        if action_labels:
            self._action_labels.update({str(k): str(v) for k, v in action_labels.items()})
        self._decided = False
        self._chrome = None
        self._shell_installed = False

        self._single_desktop_action = (
            self._grant_scope is None
            and str(getattr(req, "action", "") or "").lower() == "gui_input"
        )
        # 仅展示执行器生成的动作类型，不将坐标或输入内容当作应用身份。
        target_parts = str(getattr(req, "target", "") or "").split(":", 3)
        self._desktop_action_label = ""
        if (self._single_desktop_action and len(target_parts) == 4
                and target_parts[0] == "frame" and target_parts[1].isdigit()):
            self._desktop_action_label = DESKTOP_ACTION_LABELS.get(target_parts[2], "")
        self._dialog_title = "桌面操作确认" if self._single_desktop_action else "任务授权"
        self.setWindowTitle(self._dialog_title)
        self.setObjectName("ApprovalDialog")
        self.setModal(True)
        self.setMinimumWidth(440)
        self.setMaximumWidth(520)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)

        self._build_ui()
        self.set_theme(theme)
        # 高度贴合内容（避免固定高度在标题与内容之间留下大片空白）
        self._fit_content()

    # ── UI 构建 ──────────────────────────────────────────────────────────
    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 20, 24, 20)
        outer.setSpacing(14)
        self._scroll = QScrollArea(self)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setStyleSheet("QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; border: none; }")
        self._content = QWidget()
        root = self._content_layout = QVBoxLayout(self._content)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(14)
        self._scroll.setWidget(self._content)
        outer.addWidget(self._scroll)

        # 标题行：Organic Flow 品牌标识（E 包组件）+ 「任务授权」
        head = QHBoxLayout()
        head.setSpacing(12)
        from rivulet.desktop.orb import BrandOrbWidget
        self._brand = BrandOrbWidget(state="approval", size=28, theme=self._theme, parent=self)
        self._brand.setToolTip("Rivulet")
        head.addWidget(self._brand)
        self._title = QLabel(self._dialog_title)
        self._title.setObjectName("ApprovalTitle")
        head.addWidget(self._title)
        head.addStretch(1)
        root.addLayout(head)

        # 说明句：由可信运行时数据构造，模型文本仅作纯文本说明
        self._description = QLabel(self._build_description())
        self._description.setObjectName("ApprovalDescription")
        self._description.setWordWrap(True)
        self._description.setTextFormat(Qt.TextFormat.PlainText)
        self._description.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._description.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        root.addWidget(self._description)

        # 风险提示（来自真实审批上下文 / 风险分类）
        self._risk = QLabel()
        self._risk.setObjectName("ApprovalRisk")
        self._risk.setWordWrap(True)
        self._risk.setTextFormat(Qt.TextFormat.PlainText)
        self._risk.setVisible(bool(self._risk_label))
        if self._risk_label:
            self._risk.setText(f"风险提示：{self._risk_label}")
        root.addWidget(self._risk)

        # 四行键值表（标签浅、值亮）
        self._scope_panel = QFrame()
        self._scope_panel.setObjectName("ApprovalScope")
        grid = QGridLayout(self._scope_panel)
        grid.setContentsMargins(16, 14, 16, 14)
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(10)
        grid.setColumnMinimumWidth(0, 76)
        grid.setColumnStretch(1, 1)

        self._scope_labels: dict[str, QLabel] = {}
        for row, (key, title) in enumerate((
            ("app", "目标应用"),
            ("resources", "访问范围"),
            ("actions", "允许操作"),
            ("duration", "授权期限"),
        )):
            label = QLabel(title)
            label.setObjectName("ApprovalKey")
            label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            value = QLabel(self._scope_value(key))
            value.setObjectName("ApprovalValue")
            value.setWordWrap(True)
            value.setTextFormat(Qt.TextFormat.PlainText)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            value.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
            grid.addWidget(label, row, 0)
            grid.addWidget(value, row, 1)
            self._scope_labels[key] = value
        # 可选候选域名行：仅作用户确认展示，绝不等于已授权目标；不纳入 scope_rows()。
        self._candidate_origins_label: QLabel | None = None
        if self._candidate_origins:
            key = QLabel("候选域名")
            key.setObjectName("ApprovalKey")
            key.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            origins = QLabel("、".join(self._candidate_origins) + "（候选，尚未授权）")
            origins.setObjectName("ApprovalCandidateOrigins")
            origins.setWordWrap(True)
            origins.setTextFormat(Qt.TextFormat.PlainText)
            origins.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            origins.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
            grid.addWidget(key, 4, 0)
            grid.addWidget(origins, 4, 1)
            self._candidate_origins_label = origins
        root.addWidget(self._scope_panel)

        # 底部提示（真实能力限制 / 敏感动作说明；绝不显示 frame 字符串作为应用名）
        hint = self._capability_note or "敏感操作或超出授权范围时再次确认。"
        self._hint = QLabel(hint)
        self._hint.setObjectName("ApprovalHint")
        self._hint.setWordWrap(True)
        root.addWidget(self._hint)

        # 底层动作详情默认折叠；展开后才显示 req.target / req.action 等原始描述。
        self._detail_toggle = QPushButton(f"{DETAIL_TOGGLE_TEXT}  ▸")
        self._detail_toggle.setObjectName("ApprovalDetailToggle")
        self._detail_toggle.setAccessibleName(DETAIL_TOGGLE_TEXT)
        self._detail_toggle.setCheckable(True)
        self._detail_toggle.setChecked(False)
        self._detail_toggle.clicked.connect(self._toggle_details)
        root.addWidget(self._detail_toggle)
        self._details = QFrame()
        self._details.setObjectName("ApprovalDetails")
        details_layout = QVBoxLayout(self._details)
        details_layout.setContentsMargins(12, 10, 12, 10)
        details_layout.setSpacing(4)
        self._detail_text = QLabel(self._build_detail_text())
        self._detail_text.setObjectName("ApprovalDetailText")
        self._detail_text.setWordWrap(True)
        self._detail_text.setTextFormat(Qt.TextFormat.PlainText)
        self._detail_text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        details_layout.addWidget(self._detail_text)
        self._details.setVisible(False)
        root.addWidget(self._details)

        # 撤销入口：已存在任务级授权时允许用户在弹窗中直接撤销
        self._btn_revoke: QPushButton | None = None
        if self._revoke_entry:
            self._btn_revoke = QPushButton("撤销本任务授权")
            self._btn_revoke.setObjectName("ApprovalRevoke")
            self._btn_revoke.setMinimumHeight(METRICS.button_height)
            self._btn_revoke.clicked.connect(lambda: self.revokeRequested.emit(self._grant_id))
            root.addWidget(self._btn_revoke)

        # 三个动作按钮；「允许本任务」只在 C 判定可授予 scope 时存在
        buttons = QHBoxLayout()
        buttons.setSpacing(12)
        self._btn_deny = QPushButton("拒绝")
        self._btn_deny.setObjectName("ApprovalDeny")
        self._btn_deny.setMinimumHeight(METRICS.button_height)
        self._btn_deny.clicked.connect(lambda: self._decide("deny"))
        self._btn_deny.setDefault(True)
        buttons.addWidget(self._btn_deny, 1)

        self._btn_allow_once = QPushButton("仅允许一次")
        self._btn_allow_once.setObjectName("ApprovalAllowOnce")
        self._btn_allow_once.setMinimumHeight(METRICS.button_height)
        self._btn_allow_once.clicked.connect(lambda: self._decide("allow_once"))
        desktop_task = bool(self._grant_scope and self._grant_scope.get("backend") == "desktop")
        if not desktop_task:
            buttons.addWidget(self._btn_allow_once, 1)
        else:
            self._btn_allow_once.hide()
        # 向后兼容：旧调用方（含既有回归用例）使用 ``_btn_allow`` 指代「允许一次」按钮。
        self._btn_allow = self._btn_allow_once

        self._btn_allow_task: QPushButton | None = None
        if self._grant_scope is not None:
            self._btn_allow_task = QPushButton(
                "允许本任务操作桌面" if self._grant_scope.get("mode") == "session" else "允许本任务")
            self._btn_allow_task.setObjectName("ApprovalAllowTask")
            self._btn_allow_task.setMinimumHeight(METRICS.button_height)
            self._btn_allow_task.clicked.connect(lambda: self._decide("allow_task"))
            buttons.addWidget(self._btn_allow_task, 1)
        outer.addLayout(buttons)

        # 默认焦点在「拒绝」
        self._btn_deny.setFocus()

    # ── 文案构造（只读 C 提供的 scope，不自行推断授权有效性）──────────
    def _build_description(self) -> str:
        if self._goal_label:
            # 人类可理解的目标描述（来自真实任务意图，不显示 frame 字符串）
            return self._goal_label
        if self._single_desktop_action:
            if self._desktop_action_label:
                return f"Rivulet 请求在桌面上执行一次「{self._desktop_action_label}」。"
            return "Rivulet 请求执行一次桌面鼠标或键盘操作。"
        app = self._app_display()
        verb = self._action_phrase()
        resource = self._resource_phrase()
        parts = ["Rivulet", "希望使用"]
        if app:
            parts.append(app)
        if verb:
            parts.append(verb)
        if resource:
            parts.append(resource)
        return " ".join(parts) + "。"

    def _app_display(self) -> str:
        if self._app_name and not _is_synthetic_target(self._app_name):
            return self._app_name
        identity = _scope_get(self._grant_scope, "app_identity", "app", "application")
        if identity and not _is_synthetic_target(str(identity)):
            return str(identity)
        target = str(getattr(self._req, "target", "") or "")
        if target and not _is_synthetic_target(target):
            return target
        return UNKNOWN_APP_LABEL

    def _action_phrase(self) -> str:
        actions = _as_text_tuple(_scope_get(self._grant_scope, "actions", "action"))
        if actions:
            return self._action_labels.get(actions[0].lower(), actions[0])
        action = str(getattr(self._req, "action", "") or "")
        if action:
            return self._action_labels.get(action.lower(), action)
        return DEFAULT_ACTION_PHRASE

    def _resource_phrase(self) -> str:
        if self._resource_label and not _is_synthetic_target(self._resource_label):
            return self._resource_label
        resources = _as_text_tuple(_scope_get(self._grant_scope, "resources", "resource"))
        if resources:
            return resources[0]
        target = str(getattr(self._req, "target", "") or "")
        if target and not _is_synthetic_target(target):
            return target
        return UNKNOWN_RESOURCE_LABEL

    def _scope_value(self, key: str) -> str:
        if key == "app":
            return self._app_display() or UNKNOWN_APP_LABEL
        if key == "resources":
            resources = _as_text_tuple(_scope_get(self._grant_scope, "resources", "resource"))
            if resources:
                return "、".join(resources)
            if self._resource_label and not _is_synthetic_target(self._resource_label):
                return self._resource_label
            scope = str(getattr(self._req, "data_scope", "") or "")
            return scope or UNKNOWN_RESOURCE_LABEL
        if key == "actions":
            if self._desktop_action_label:
                return f"{self._desktop_action_label}（桌面）"
            actions = _as_text_tuple(_scope_get(self._grant_scope, "actions", "action"))
            if actions:
                return "、".join(self._action_labels.get(a.lower(), a) for a in actions)
            action = str(getattr(self._req, "action", "") or "")
            return self._action_labels.get(action.lower(), action) or "未说明"
        if key == "duration":
            if self._duration_label:
                return self._duration_label
            scope_duration = _scope_get(self._grant_scope, "duration_label", "duration")
            if scope_duration:
                return str(scope_duration)
            minutes = _scope_get(self._grant_scope, "ttl_minutes", "expires_in_minutes",
                                 "duration_minutes")
            if minutes is not None:
                try:
                    return f"{TASK_DURATION}，最长 {int(minutes)} 分钟"
                except (TypeError, ValueError):
                    pass
            if self._grant_scope is not None:
                return TASK_DURATION
            return SINGLE_USE_DURATION
        return ""

    def _build_detail_text(self) -> str:
        """底层动作详情（默认折叠；仅供核对，不代表已授权目标）。"""
        lines = ["底层动作描述（仅供核对，不代表已授权目标）："]
        for label, value in (
            ("动作", str(getattr(self._req, "action", "") or "")),
            ("目标", str(getattr(self._req, "target", "") or "")),
            ("风险", str(getattr(self._req, "risk", "") or "")),
            ("数据范围", str(getattr(self._req, "data_scope", "") or "")),
        ):
            if value:
                lines.append(f"{label}：{value}")
        return "\n".join(lines)

    def _toggle_details(self, checked: bool) -> None:
        self._details.setVisible(bool(checked))
        self._detail_toggle.setText(
            f"{DETAIL_TOGGLE_OPEN_TEXT if checked else DETAIL_TOGGLE_TEXT}  "
            f"{'▾' if checked else '▸'}")
        self._fit_content()
        QTimer.singleShot(0, self._fit_content)

    def _fit_content(self) -> None:
        """Reserve the full wrapped height, scrolling the body on small screens."""
        width = max(440, min(520, self.width() if 440 <= self.width() <= 520 else 480))
        layout = self._content_layout
        layout.invalidate()
        body_width = width - 48 - 18
        height = layout.totalHeightForWidth(body_width)
        if height < 0:
            height = layout.sizeHint().height()
        self._content.setMinimumHeight(height)
        screen = self.screen()
        available = screen.availableGeometry().height() if screen else 800
        visible_height = min(height + 2, max(120, available - 180))
        self._scroll.setFixedHeight(visible_height)
        self.setMinimumHeight(0)
        self.resize(width, visible_height + 140)

    def details_visible(self) -> bool:
        return self._details.isVisibleTo(self)

    def candidate_origins_text(self) -> str:
        return self._candidate_origins_label.text() if self._candidate_origins_label else ""

    # ── 决策 ────────────────────────────────────────────────────────────
    def _decide(self, choice: str) -> None:
        """记录一次决策并提交给上层（幂等：重复点击只生效一次）。"""
        if self._decided:
            return
        self._decided = True
        self._lock_buttons()
        try:
            self.decided.emit(self._request_id, choice)
        finally:
            if choice == "deny":
                QDialog.reject(self)
            else:
                QDialog.accept(self)

    def _lock_buttons(self) -> None:
        for button in self._buttons():
            button.setEnabled(False)

    def _buttons(self) -> tuple[QPushButton, ...]:
        buttons = [self._btn_deny]
        if not (self._grant_scope and self._grant_scope.get("backend") == "desktop"):
            buttons.append(self._btn_allow_once)
        if self._btn_allow_task is not None:
            buttons.append(self._btn_allow_task)
        return tuple(buttons)

    def reject(self) -> None:
        """Esc / 关闭按钮 = 拒绝，绝不授权。"""
        if not self._decided:
            self._decide("deny")
            return
        QDialog.reject(self)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        # 关闭窗口同样视为拒绝（QDialog 默认会走 reject，这里显式保证语义）。
        if not self._decided:
            self._decide("deny")
            self._detach_chrome()
            return
        self._detach_chrome()
        super().closeEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().showEvent(event)
        # 显示时再次套用统一窗口框架（HWND 可能在隐藏期间被重建）。
        self._apply_chrome(self._theme)
        # 默认焦点始终为「拒绝」，绝不默许。
        self._btn_deny.setFocus()
        self._raise_above_other_apps()

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        self._clear_topmost()
        # 自绘 chrome shell 是窗口内容的一部分，隐藏时不可拆卸。
        if not self._shell_installed:
            self._detach_chrome()
        super().hideEvent(event)

    def _raise_above_other_apps(self) -> None:
        """确保授权弹窗不被浏览器等外部进程窗口遮挡（授权必须可见可点）。"""
        self.raise_()
        self.activateWindow()
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            hwnd = int(self.winId())
            user32 = ctypes.windll.user32
            # HWND_TOPMOST = -1；临时置顶，关闭/隐藏时恢复 HWND_NOTOPMOST = -2
            user32.SetWindowPos(wintypes.HWND(hwnd), wintypes.HWND(-1),
                                0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)
            user32.SetForegroundWindow(wintypes.HWND(hwnd))
        except Exception:  # pragma: no cover - 平台能力缺失不阻断审批
            pass

    def _clear_topmost(self) -> None:
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            hwnd = int(self.winId())
            ctypes.windll.user32.SetWindowPos(
                wintypes.HWND(hwnd), wintypes.HWND(-2),
                0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
        except Exception:  # pragma: no cover
            pass

    def _detach_chrome(self) -> None:
        if self._shell_installed or self._chrome is None:
            return
        try:
            self._chrome.detach(self)
        except Exception:  # pragma: no cover
            pass

    @property
    def decided_once(self) -> bool:
        """是否已经产生过决策（用于上层做幂等处理）。"""
        return self._decided

    def scope_rows(self) -> dict[str, str]:
        """四行键值的当前文本（键：app/resources/actions/duration）。"""
        return {key: label.text() for key, label in self._scope_labels.items()}

    def action_buttons(self) -> tuple[QPushButton, ...]:
        """弹窗提供的动作按钮（不含系统标题栏按钮）。"""
        return self._buttons()

    def button(self, text: str) -> QPushButton | None:
        """按显示文案取按钮（便于上层接线与测试，含撤销入口）。"""
        candidates = list(self._buttons())
        revoke = getattr(self, "_btn_revoke", None)
        if revoke is not None:
            candidates.append(revoke)
        for button in candidates:
            if button.text() == text:
                return button
        return None

    def description_text(self) -> str:
        """说明句（纯文本，仅作展示，不作为授权证据）。"""
        return self._description.text()

    # ── 主题 ────────────────────────────────────────────────────────────
    def set_theme(self, theme: str) -> None:
        """同步审批弹窗主题（控件色 + 原生窗口框架），由上层在主题切换时调用。"""
        self._theme = theme
        self._apply_style(theme)
        self._apply_chrome(theme)
        if hasattr(self, "_brand") and hasattr(self._brand, "set_theme"):
            self._brand.set_theme(theme)

    def _apply_style(self, theme: str) -> None:
        c = palette(theme)
        try:
            from rivulet.desktop.theme import material

            l3 = material(3, theme)
            panel_fill = rgba("#FFFFFF", 0.05) if theme != "light" else rgba("#203D30", 0.04)
        except Exception:  # pragma: no cover
            l3 = {"border": c["border"], "radius": 16, "fill": c["elevated"]}
            panel_fill = c["surface_secondary"]
        border = c.get("decorative_border") or l3.get("border") or c["border"]
        control_border = c.get("control_border") or c["border"]
        radius = int(l3.get("radius") or 16)
        fill = l3.get("fill")
        background = fill if isinstance(fill, str) and fill else c["elevated"]

        # 自绘 chrome shell 负责外框与圆角；QSS 仅提供内容材质与控件边界。
        self.setStyleSheet(f"""
            QDialog#ApprovalDialog {{
                background: {background};
                border: none;
            }}
            QLabel#ApprovalBrand {{
                background: transparent;
                border: 1px solid {c['accent']};
                border-radius: 14px;
                color: {c['accent']};
                font-size: 13px;
                font-weight: 700;
            }}
            QLabel#ApprovalTitle {{
                color: {c['warning']};
                font-size: 19px;
                font-weight: 600;
                background: transparent;
            }}
            QLabel#ApprovalDescription {{
                color: {c['text_primary']};
                font-size: 14px;
                background: transparent;
            }}
            QFrame#ApprovalScope {{
                background: {panel_fill};
                border: 1px solid {_alpha_border(border, 0.60)};
                border-radius: 10px;
            }}
            QLabel#ApprovalKey {{
                color: {c['text_muted']};
                font-size: 13px;
                background: transparent;
            }}
            QLabel#ApprovalValue {{
                color: {c['text_primary']};
                font-size: 13px;
                background: transparent;
            }}
            QLabel#ApprovalRisk {{
                color: {c['warning']};
                font-size: 13px;
                font-weight: 600;
                background: transparent;
            }}
            QLabel#ApprovalCandidateOrigins {{
                color: {c['text_primary']};
                font-size: 13px;
                background: transparent;
            }}
            QLabel#ApprovalHint {{
                color: {c['text_muted']};
                font-size: 12px;
                background: transparent;
            }}
            QPushButton#ApprovalDetailToggle {{
                background: transparent;
                border: none;
                color: {c['accent']};
                font-size: 12px;
                text-align: left;
                padding: 2px 0;
            }}
            QPushButton#ApprovalDetailToggle:hover {{ color: {c['accent_hover']}; }}
            QFrame#ApprovalDetails {{
                background: {panel_fill};
                border: 1px solid {_alpha_border(border, 0.50)};
                border-radius: 8px;
            }}
            QLabel#ApprovalDetailText {{
                color: {c['text_secondary']};
                font-size: 12px;
                background: transparent;
            }}
            QPushButton {{
                background: {c['surface_pressed']};
                color: {c['text_secondary']};
                border: 1px solid {_alpha_border(control_border, 0.65)};
                border-radius: {METRICS.radius_button}px;
                padding: 0 14px;
                font-size: 14px;
            }}
            QPushButton:hover {{ background: {c['surface_hover']}; }}
            QPushButton:focus {{ border: {METRICS.focus_width}px solid {c['focus']}; }}
            QPushButton:disabled {{ color: {c['text_muted']}; background: {c['surface_pressed']}; }}
            QPushButton#ApprovalAllowOnce {{
                background: {c['surface_hover']};
                color: {c['text_primary']};
            }}
            QPushButton#ApprovalAllowTask {{
                background: {c['accent_fill']};
                color: {c['accent_on']};
                border: 1px solid {c['accent_fill']};
                font-weight: 600;
            }}
            QPushButton#ApprovalAllowTask:hover {{ background: {c['accent_fill_hover']}; }}
            QPushButton#ApprovalRevoke {{
                background: transparent;
                color: {c.get('danger') or c['text_secondary']};
                border: 1px solid {_alpha_border(control_border, 0.45)};
            }}
        """)

    def _apply_chrome(self, theme: str) -> None:
        """G1.1-R：统一自绘圆角 chrome；旧控制器仅作兼容回退。"""
        try:
            from rivulet.desktop.windows.window_chrome import install_chrome

            info = install_chrome(self, "approval", theme)
            if isinstance(info, dict) and info.get("applied"):
                self._shell_installed = True
                self._last_chrome_info = info
                return
        except Exception:  # pragma: no cover - 主题化失败不阻断审批
            pass
        try:
            from rivulet.desktop.windows.window_chrome import WindowChromeController

            if self._chrome is None:
                self._chrome = _shared_chrome_controller()
            self._chrome.apply(self, theme, "approval")
        except Exception:  # pragma: no cover - 原生主题化失败不阻断审批
            pass

__all__ = [
    "ACTION_LABELS",
    "ApprovalDialog",
    "SINGLE_USE_DURATION",
    "TASK_DURATION",
    "UNKNOWN_APP_LABEL",
    "UNKNOWN_RESOURCE_LABEL",
]
