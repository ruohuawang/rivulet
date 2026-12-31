"""Conversation-first desktop window with projects, model selection, and task access."""
from __future__ import annotations

import math
import json
import sqlite3

from PySide6.QtCore import QObject, QPoint, QPointF, QRectF, QSize, Qt, Signal, QEvent, QTimer
from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QPlainTextEdit, QPushButton, QScrollArea, QMenu,
    QToolButton, QVBoxLayout, QWidget, QApplication, QSizePolicy,
)

from rivulet.desktop.chat import ChatService, ChatStore, available_models, direct_cua_goal
from rivulet.desktop.materials import (
    QuietModelSelector,
    panel_gradient, sync_selector_tooltip,
)
from rivulet.desktop.orb import BrandOrbWidget, FluidOrbWidget
from rivulet.desktop.theme import METRICS, palette
from rivulet.desktop.windows.message_view import MessageView
from rivulet.desktop.windows.execution_monitor import ExecutionMonitor
from rivulet.desktop.windows.activity_card import ActivityCard, activity_record
from rivulet.desktop.windows.workspace_navigation import WorkspaceNavigation
from rivulet.desktop.windows.surface_dialogs import confirm, get_text, choose
from rivulet.desktop.windows.usage_details import show_usage_details, usage_button_text
from rivulet.desktop.widgets.popup_menu import SurfaceMenu


class _ReplyBridge(QObject):
    event = Signal(object)


def _capabilities_icon(color: str) -> QIcon:
    """Crossed wrench and screwdriver, drawn at the same scale as settings."""
    from PySide6.QtGui import QPainterPath
    pm = QPixmap(48, 48)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.scale(2, 2)
    p.setPen(QPen(QColor(color), 1.7, Qt.PenStyle.SolidLine,
                  Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    p.setBrush(Qt.BrushStyle.NoBrush)
    wrench = QPainterPath(QPointF(14, 4))
    wrench.cubicTo(12, 2, 9, 3, 8, 5)
    wrench.cubicTo(7, 7, 8, 9, 9, 10)
    wrench.lineTo(3.5, 17.5)
    wrench.cubicTo(2, 19.5, 4.5, 22, 6.5, 20)
    wrench.lineTo(13, 13)
    wrench.cubicTo(16, 14, 20, 12, 21, 9)
    wrench.lineTo(17, 10)
    wrench.lineTo(14, 7)
    wrench.lineTo(15, 3.5)
    p.drawPath(wrench)
    p.drawLine(QPointF(3, 3), QPointF(8, 8))
    p.drawLine(QPointF(14, 14), QPointF(18, 18))
    p.drawLine(QPointF(17, 18), QPointF(20, 21))
    p.drawLine(QPointF(18, 17), QPointF(21, 20))
    p.end()
    return QIcon(pm)


def _model_settings_icon(color: str, size: int = 20) -> QPixmap:
    """紧凑模型设置图标（矢量绘制，不使用旧机器人或 Emoji）。"""
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(QColor(color))
    pen.setWidthF(1.6)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    cx = cy = size / 2.0
    painter.drawEllipse(QPoint(int(cx), int(cy)), 2, 2)
    from PySide6.QtGui import QPainterPath
    outline = QPainterPath()
    for tooth in range(8):
        for fraction, radius in ((0, .34), (.20, .45), (.55, .45), (.75, .34)):
            angle = (tooth + fraction) * math.tau / 8 - math.pi / 2
            x, y = cx + size * radius * math.cos(angle), cy + size * radius * math.sin(angle)
            if tooth == 0 and fraction == 0:
                outline.moveTo(x, y)
            else:
                outline.lineTo(x, y)
    outline.closeSubpath()
    painter.drawPath(outline)
    painter.end()
    return pm


def _task_icon(color: str, size: int = 16) -> QIcon:
    pm = QPixmap(size * 3, size * 3)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.scale(size * 3 / 16, size * 3 / 16)
    painter.setPen(QPen(QColor(color), 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(2, 2, 12, 9, 2, 2)
    painter.drawLine(8, 11, 8, 14)
    painter.drawLine(5, 14, 11, 14)
    painter.end()
    return QIcon(pm)


def _message_action_icon(kind: str, color: str) -> QIcon:
    pm = QPixmap(48, 48)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.scale(2, 2)
    p.setPen(QPen(QColor(color), 1.65, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                  Qt.PenJoinStyle.RoundJoin))
    p.setBrush(Qt.BrushStyle.NoBrush)
    if kind == "copy":
        p.drawRoundedRect(3, 3, 9, 11, 2, 2)
        p.drawRoundedRect(7, 6, 8, 10, 2, 2)
    elif kind == "retry":
        p.drawArc(3, 3, 12, 12, 35 * 16, 285 * 16)
        p.drawLine(11, 2, 15, 4)
        p.drawLine(15, 4, 14, 8)
    elif kind == "edit":
        p.drawLine(4, 12, 12, 4)
        p.drawLine(6, 14, 14, 6)
        p.drawLine(12, 4, 14, 6)
        p.drawLine(4, 12, 6, 14)
        p.drawLine(4, 12, 3, 15)
        p.drawLine(3, 15, 6, 14)
    elif kind == "withdraw":
        p.drawLine(3, 7, 7, 3)
        p.drawLine(3, 7, 7, 11)
        p.drawLine(3, 7, 11, 7)
        p.drawArc(8, 7, 7, 7, 90 * 16, -100 * 16)
    elif kind == "more":
        p.setBrush(QColor(color))
        for x in (4, 9, 14):
            p.drawEllipse(QPointF(x, 9), 1.35, 1.35)
    p.end()
    return QIcon(pm)


class _ChatStatus(QLabel):
    """Keep routine completion notices out of the composer layout."""
    def setText(self, text):  # noqa: N802
        super().setText(text)
        self.setVisible(bool(text) and text not in {
            '已完成', '已取消', '上一段对话已结束', '模型配置已保存'})


class _FlowPanel(QFrame):
    """Paint a single continuous, antialiased edge around a glass surface."""

    def __init__(self, theme, radius, parent=None):
        super().__init__(parent)
        self._radius = radius
        self.set_theme(theme)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)

    def set_theme(self, theme):
        self._colors = palette(theme)
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        c = self._colors
        gradient = QLinearGradient(0, 0, self.width() * .35, self.height())
        gradient.setColorAt(0, QColor(c['surface']))
        gradient.setColorAt(1, QColor(c['surface_secondary']))
        p.setBrush(gradient)
        p.setPen(QPen(QColor(c['decorative_border']), 1))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5),
                          self._radius, self._radius)


class ChatWindow(QWidget):
    taskWorkbenchRequested = Signal()
    settingsRequested = Signal()
    quickInputRequested = Signal()
    automationRequested = Signal()

    def __init__(self, store: ChatStore, *, theme: str = "dark", service: ChatService | None = None,
                 parent=None):
        super().__init__(parent)
        self.store = store
        self.service = service or ChatService(store)
        self._theme = theme
        self._project_id = "default"
        self._conversation_id = ""
        self._busy_id = ""
        self._busy_request_id = ""
        self._stream_text = ""
        self._stream_label = None
        self._activity_logs = {}
        self._rendering = False
        self._view_cache: dict[str, list[QWidget]] = {}
        self._cache_order: list[str] = []
        self._cacheable_cid: str | None = None
        self._VIEW_CACHE_LIMIT = 4
        self._drafts: dict[str, str] = {}
        self._edit_targets: dict[str, int] = {}
        self._draft_key = "new:default"
        self._preserve_draft_on_accept = False
        self._composing = False
        self._exiting = False
        self._bridge = _ReplyBridge(self)
        self._bridge.event.connect(self._on_service_event)
        self._unsubscribe_recovery = self.service.subscribe_recovery(self._bridge.event.emit)
        recovered = self.service.active
        if recovered and recovered.computer_active:
            self._busy_id, self._busy_request_id = recovered.conversation_id, recovered.id
        self.destroyed.connect(lambda *_: self._unsubscribe_recovery())
        self.setObjectName("ChatWindow")
        self.setWindowTitle("Rivulet · 对话")
        self.resize(1120, 760)
        self.setMinimumSize(680, 480)
        self._chrome_installed = False
        self._build()
        self._install_chrome()
        self.set_theme(theme)
        self._load_projects()

    def _install_chrome(self) -> None:
        """A 包 chrome 可用时接管自绘外框；旧树保持静默兼容。"""
        try:
            from importlib import import_module
            module = import_module("rivulet.desktop.windows.window_chrome")
            install_chrome = getattr(module, "install_chrome", None)
        except (ImportError, AttributeError):
            return
        if not callable(install_chrome):
            return
        try:
            install_chrome(self, "ide", self._theme)
            self._chrome_installed = True
        except (ImportError, AttributeError):
            pass

    def _refresh_chrome_theme(self) -> None:
        try:
            from importlib import import_module
            module = import_module("rivulet.desktop.windows.window_chrome")
        except ImportError:
            return
        refresh = getattr(module, "set_theme", None)
        if not callable(refresh):
            return
        try:
            refresh(self._theme)
        except TypeError:
            refresh()

    def _build(self):
        root = QHBoxLayout(self)
        root.setContentsMargins(12, 8, 12, 12)
        root.setSpacing(12)
        sidebar = QFrame(self)
        self._sidebar = sidebar
        sidebar.setObjectName("ChatSidebar")
        sidebar.setFixedWidth(232)
        sidebar.setMinimumWidth(METRICS.sidebar_min_w)
        sidebar.setMaximumWidth(METRICS.sidebar_max_w)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(16, 16, 16, 16)
        side.setSpacing(12)
        brand_row = QHBoxLayout()
        brand_row.setContentsMargins(0, 0, 0, 0)
        brand_row.setSpacing(8)
        self._brand_orb = BrandOrbWidget(state="idle", size=26, theme=self._theme,
                                        parent=sidebar)
        self._brand_orb.setAccessibleName("Rivulet Organic Flow 标识")
        brand_row.addWidget(self._brand_orb)
        brand = QLabel("Rivulet")
        brand.setObjectName("ChatBrand")
        brand.setMinimumHeight(38)
        brand_row.addWidget(brand, 1)
        side.addLayout(brand_row)
        new = QPushButton("＋  新对话")
        new.setObjectName("ChatNew")
        new.clicked.connect(self._new_conversation)
        side.addWidget(new)
        self._workspace_nav = WorkspaceNavigation("chat", sidebar, theme=self._theme)
        self._workspace_nav.requested.connect(self._navigate_workspace)
        side.addWidget(self._workspace_nav)
        section = QLabel("项目")
        section.setObjectName("ChatSection")
        side.addWidget(section)
        project_row = QHBoxLayout()
        project_row.setSpacing(8)
        self._projects = QuietModelSelector()
        self._projects.setObjectName("ChatProject")
        self._projects.setMinimumHeight(38)
        self._projects.currentIndexChanged.connect(self._project_changed)
        self._projects.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        project_row.addWidget(self._projects, 1)
        add_project = QPushButton("＋")
        add_project.setObjectName("ChatAddProject")
        add_project.setToolTip("新建项目")
        add_project.setAccessibleName("新建项目")
        add_project.setFixedSize(36, 36)
        add_project.clicked.connect(self._create_project)
        self._project_add = add_project
        project_row.addWidget(add_project)
        project_menu_button = QPushButton("⋯")
        project_menu_button.setObjectName("ChatMore")
        project_menu_button.setToolTip("项目操作")
        project_menu_button.setAccessibleName("项目操作")
        project_menu_button.setFixedSize(36, 36)
        project_menu = SurfaceMenu(project_menu_button, theme=self._theme)
        project_menu.addAction("新建项目", self._create_project)
        project_menu.addAction("重命名项目", self._rename_project)
        project_menu.addAction("删除项目…", self._delete_project)
        project_menu_button.setMenu(project_menu)
        self._project_more = project_menu_button
        self._project_menu = project_menu
        self._projects.customContextMenuRequested.connect(
            lambda pos: self._project_menu.popup(self._projects.mapToGlobal(pos)))
        project_row.addWidget(project_menu_button)
        side.addLayout(project_row)
        history = QLabel("最近对话")
        history.setObjectName("ChatSection")
        side.addWidget(history)
        self._search = QLineEdit()
        self._search.setObjectName("ChatSearch")
        self._search.setPlaceholderText("搜索本项目对话与消息")
        self._search.textChanged.connect(lambda _: self._load_conversations())
        side.addWidget(self._search)
        self._conversations = QListWidget()
        self._conversations.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._conversations.setTextElideMode(Qt.TextElideMode.ElideRight)
        self._conversations.currentItemChanged.connect(self._conversation_changed)
        side.addWidget(self._conversations, 1)
        self._more = QPushButton("加载更多")
        self._more.setObjectName("ChatQuiet")
        self._more.clicked.connect(self._load_more_conversations)
        side.addWidget(self._more)
        self._offset = 0
        actions = QToolButton(self)
        self._conversation_menu_button = actions
        actions.setObjectName("ChatConversationMenu")
        actions.setIcon(_message_action_icon("more", palette(self._theme)["muted"]))
        actions.setIconSize(QSize(20, 20))
        actions.setFixedSize(36, 36)
        actions.setToolTip("当前对话的重命名、移动和删除")
        actions.setAccessibleName("当前对话操作")
        actions.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = SurfaceMenu(actions, theme=self._theme)
        self._conversation_actions = [
            menu.addAction("重命名对话", self._rename_conversation),
            menu.addAction("移动到项目", self._move_conversation),
            menu.addAction("历史版本", self._history_versions),
            menu.addAction("删除对话", self._delete_conversation),
        ]
        menu.addSeparator()
        menu.addAction("能力", self._open_capabilities)
        menu.addAction("设置", lambda _checked=False: self.settingsRequested.emit())
        actions.setMenu(menu)
        self._conversations.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._conversations.customContextMenuRequested.connect(self._conversation_context_menu)
        quick = QPushButton("桌面助手")
        quick.setObjectName("ChatTasks")
        self._assistant_button = quick
        quick.setToolTip("打开桌面助手，使用当前对话的模型")
        quick.clicked.connect(self.quickInputRequested.emit)
        side.addWidget(quick)
        capabilities = QPushButton("能力")
        self._capabilities_button = capabilities
        capabilities.setIconSize(QSize(18, 18))
        capabilities.setObjectName("ChatTasks")
        capabilities.setToolTip("管理记忆、知识库、技能和项目约定")
        capabilities.setMinimumHeight(36)
        capabilities.clicked.connect(self._open_capabilities)
        side.addWidget(capabilities)
        settings = QPushButton("设置")
        self._settings_button = settings
        settings.setObjectName("ChatTasks")
        settings.setMinimumHeight(36)
        settings.setIconSize(QSize(18, 18))
        quick.setMinimumHeight(36)
        quick.setIconSize(QSize(18, 18))
        settings.clicked.connect(self.settingsRequested.emit)
        side.addWidget(settings)
        root.addWidget(sidebar)

        main = QWidget(self)
        main.setObjectName("ChatMain")
        layout = QVBoxLayout(main)
        layout.setContentsMargins(0, 12, 0, 4)
        layout.setSpacing(16)
        top = QHBoxLayout()
        top.setSpacing(8)
        self._title = QLabel("新对话")
        self._title.setObjectName("ChatTitle")
        self._title.setMinimumWidth(0)
        heading = QVBoxLayout()
        heading.setSpacing(3)
        eyebrow = QLabel("工作区 / 对话")
        eyebrow.setObjectName("ChatEyebrow")
        heading.addWidget(eyebrow)
        heading.addWidget(self._title)
        top.addLayout(heading, 1)
        top.addWidget(actions, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(top)
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.viewport().setObjectName("ChatViewport")
        self._message_host = QWidget()
        self._message_host.setObjectName("ChatMessageHost")
        self._messages = QVBoxLayout(self._message_host)
        self._messages.setContentsMargins(12, 24, 12, 24)
        self._messages.setSpacing(18)
        self._messages.addStretch(1)
        self._scroll.setWidget(self._message_host)
        layout.addWidget(self._scroll, 1)
        composer = _FlowPanel(self._theme, 20)
        composer.setObjectName("ChatComposer")
        self._composer = composer
        comp = QVBoxLayout(composer)
        comp.setContentsMargins(16, 12, 16, 12)
        comp.setSpacing(8)
        self._edit_bar = QWidget(composer)
        edit_row = QHBoxLayout(self._edit_bar)
        edit_row.setContentsMargins(0, 0, 0, 0)
        edit_row.addWidget(QLabel("正在编辑消息"), 1)
        cancel_edit = QPushButton("取消编辑", self._edit_bar)
        cancel_edit.setObjectName("ChatQuiet")
        cancel_edit.clicked.connect(self._cancel_edit)
        edit_row.addWidget(cancel_edit)
        self._edit_bar.hide()
        comp.addWidget(self._edit_bar)
        self._input = QPlainTextEdit()
        self._input.setObjectName("ChatInput")
        self._input.setPlaceholderText("发送消息给 Rivulet…  或输入 /cua 电脑操作目标")
        self._input.setMinimumHeight(METRICS.composer_input_min_h)
        self._input.setMaximumHeight(METRICS.composer_input_max_h)
        self._input.setFixedHeight(METRICS.composer_input_min_h)
        self._input.textChanged.connect(self._sync_input_height)
        self._input.installEventFilter(self)
        comp.addWidget(self._input)
        # G1.1-R3 §8.1：模型选择器位于输入框下方工具栏，完整名称换行显示。
        model_row = QHBoxLayout()
        model_row.setSpacing(8)
        self._model_row = model_row
        self._model = QuietModelSelector()
        self._model.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._model.view().setTextElideMode(Qt.TextElideMode.ElideNone)
        self._model.view().setWordWrap(True)
        self._model.view().setUniformItemSizes(False)
        self._model.view().setMinimumWidth(320)
        self._model.view().setMaximumHeight(260)
        self._model.setObjectName("ChatModel")
        self._model.currentIndexChanged.connect(self._model_changed)
        self._model.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._model.customContextMenuRequested.connect(
            lambda pos: self._manage_models())
        model_row.addWidget(self._model, 0)
        self._model_settings = QPushButton()
        self._model_settings.setObjectName("ChatModelSettings")
        self._model_settings.setAccessibleName("模型设置")
        self._model_settings.setToolTip("模型设置")
        self._model_settings.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._model_settings.setFixedSize(34, 34)
        self._model_settings.clicked.connect(self._manage_models)
        model_row.addWidget(self._model_settings, 0)
        model_row.addStretch(1)
        comp.addLayout(model_row)
        self._status = _ChatStatus()
        self._status.setObjectName("ChatStatus")
        self._status.setMinimumWidth(0)
        self._status.hide()
        self._send = QPushButton("发送")
        self._send.setObjectName("ChatSend")
        self._send.clicked.connect(self._send_or_stop)
        self._footer_host = QWidget(composer)
        self._footer = QHBoxLayout(self._footer_host)
        self._footer.setContentsMargins(0, 0, 0, 0)
        self._footer.addStretch(1)
        self._footer.addWidget(self._send, 0)
        self._send_in_model_row = False
        comp.addWidget(self._footer_host)
        comp.addWidget(self._status)
        layout.addWidget(composer)
        root.addWidget(main, 1)
        self._monitor = ExecutionMonitor(self)
        self._monitor.pauseRequested.connect(self._control_monitor)
        self._monitor.takeoverRequested.connect(self._takeover_monitor)
        self._monitor.previewRequested.connect(
            lambda enabled: self.service.set_cua_preview(self._busy_request_id, enabled))
        root.addWidget(self._monitor)
        self._monitor_compact = False

    def _control_monitor(self, resume):
        result = self.service.control_cua(self._busy_request_id, resume=resume)
        if "error" in result:
            self._status.setText(str(result["error"]))
            return False
        self._monitor.set_paused(not resume)
        return True

    def _takeover_monitor(self):
        if self._control_monitor(False):
            self.quickInputRequested.emit()

    def _open_teach(self, _checked=False):
        from rivulet.desktop.windows.teach_dialog import TeachDialog
        dialog = TeachDialog(self, theme=self._theme, workspace_navigation=True,
                             composition=getattr(self.service, "cua_composition", None))
        destinations = []
        dialog.workspaceRequested.connect(destinations.append)
        dialog.exec()
        if destinations:
            self._navigate_workspace(destinations[-1])

    def _navigate_workspace(self, destination):
        if destination == "tasks":
            self.taskWorkbenchRequested.emit()
        elif destination == "teach":
            self._open_teach()
        elif destination == "automation":
            self.automationRequested.emit()
        elif destination == "knowledge":
            self._open_capabilities(tab=1)

    def eventFilter(self, obj, event):
        if obj is self._input and event.type() == QEvent.Type.InputMethod:
            self._composing = bool(event.preeditString())
        if obj is self._input and event.type() == QEvent.Type.KeyPress:
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not (event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
                if self._composing:
                    return super().eventFilter(obj, event)
                self._send_message()
                return True
        return super().eventFilter(obj, event)

    def closeEvent(self, event):
        if self._exiting:
            super().closeEvent(event)
            return
        self.hide()
        event.ignore()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "_monitor"):
            compact = self.width() < 940
            if compact != self._monitor_compact:
                self._monitor_compact = compact
                self._monitor.expanded = not compact
                self._monitor._layout_panel()
        if hasattr(self, "_sidebar"):
            # 侧栏始终保持契约 220–240 DIP；窄窗口先收起次要按钮。
            self._sidebar.setFixedWidth(
                max(METRICS.sidebar_min_w, 224 if self.width() < 900 else 232))
            self._update_selector_layout()
            self._sync_input_height()
            self._schedule_bubble_fit()

    def showEvent(self, event):
        super().showEvent(event)
        self._apply_native_titlebar_theme()

    def event(self, event):
        if event.type() == QEvent.Type.WinIdChange:
            QTimer.singleShot(0, self._apply_native_titlebar_theme)
        return super().event(event)

    def _sync_input_height(self):
        """输入区初始 100 DIP，随内容增高至 240 DIP 上限（按真实字体度量）。"""
        if not hasattr(self, "_input"):
            return
        doc = self._input.document()
        margins = self._input.contentsMargins()
        lines = max(1, int(doc.lineCount()))
        needed = lines * int(self._input.fontMetrics().height()) + \
            margins.top() + margins.bottom() + 8
        self._input.setFixedHeight(max(METRICS.composer_input_min_h,
                                      min(METRICS.composer_input_max_h, needed)))

    def _update_selector_layout(self):
        """先收起次要按钮，保证项目/模型选择器不低于字体度量所需宽度。"""
        if not hasattr(self, "_projects"):
            return
        self._projects.refresh_metrics()
        self._model.refresh_metrics()
        project_required = self._projects.required_width()
        available = self._sidebar.width() - 32  # 左右各 16 DIP 边距
        secondary = (self._project_add, self._project_more)
        for button in secondary:
            button.show()
        for button in reversed(secondary):
            visible = [b for b in secondary if b.isVisibleTo(self)]
            need = 36 * len(visible) + 8 * len(visible) + project_required
            if need <= available:
                break
            button.hide()
        # 即使两个次要按钮都收起，项目菜单仍可由右键到达。

        # 模型选择器不再设 280 DIP 上限：宽窗口与发送同行，窄窗口先换行并占满模型行。
        model_required = max(128, min(230, self._model.fontMetrics().horizontalAdvance(
            self._model.currentText()) + 72))
        self._model.setFixedWidth(model_required)
        self._model_settings.show()
        content_w = max(0, self.width() - self._sidebar.width() - 80)
        settings_w = self._model_settings.sizeHint().width() + 8
        send_w = self._send.sizeHint().width() + 8
        wide = (content_w >= 520 and
                content_w >= model_required + settings_w + send_w + 16)
        if wide != self._send_in_model_row:
            if wide:
                self._footer.removeWidget(self._send)
                self._model_row.addWidget(self._send, 0)
            else:
                self._model_row.removeWidget(self._send)
                self._footer.addWidget(self._send, 0)
            self._send_in_model_row = wide
        self._footer_host.setVisible(not wide)
        self._model.updateGeometry()

    def _apply_native_titlebar_theme(self):
        """A 包自绘 chrome 接管后不再重复写 DWM 属性；旧树保留控制器兼容。"""
        try:
            from importlib import import_module
            window_chrome = import_module("rivulet.desktop.windows.window_chrome")
        except ImportError:
            return
        if getattr(window_chrome, "install_chrome", None) is not None:
            return
        try:
            window_chrome.default_chrome_controller().apply(self, self._theme, "ide")
        except (AttributeError, RuntimeError):
            pass

    def set_drain_status(self):
        self._status.setText("正在等待模型请求退出；如从系统强制结束，重启后该轮会标记为中断")

    def set_theme(self, theme: str):
        self._theme = theme
        if hasattr(self, "_workspace_nav"):
            self._workspace_nav.set_theme(theme)
        c = palette(theme)
        m = METRICS
        if hasattr(self, "_brand_orb"):
            self._brand_orb.set_theme(theme)
        if hasattr(self, "_model_settings"):
            self._model.set_theme_colors(c)
            self._projects.set_theme_colors(c)
            self._model_settings.setIcon(
                QIcon(_model_settings_icon(c["muted"], 20)))
            self._model_settings.setIconSize(QSize(20, 20))
        self._assistant_button.setIcon(_task_icon(c["text"]))
        self._project_menu.set_theme(theme)
        self._conversation_menu_button.menu().set_theme(theme)
        self._settings_button.setIcon(QIcon(_model_settings_icon(c["text"], 24)))
        self._settings_button.setIconSize(QSize(18, 18))
        self._capabilities_button.setIcon(_capabilities_icon(c["text"]))
        self._conversation_menu_button.setIcon(_message_action_icon("more", c["text"]))
        name = "light" if theme == "light" else "dark"
        deco, control, ring = c["decorative_border"], c["control_border"], c["focus_ring"]
        self._composer.set_theme(theme)
        self.setStyleSheet(f"""
            QWidget#ChatWindow {{ background: transparent; color: {c['text']}; }}
            QLabel {{ color: {c['text']}; background: transparent; }}
            QWidget#ChatMain {{ background: {c['background']}; }}
            QWidget#ChatViewport, QWidget#ChatMessageHost {{ background: {c['background']}; border: none; }}
            QWidget#ChatWelcomeRow, QWidget#ChatMessageRow {{ background: transparent; border: none; }}
            QFrame#ChatSidebar {{ background: {panel_gradient(name, 2)}; border: 1px solid {deco}; border-radius: 18px; }}
            QFrame#ChatMonitor {{ background: {panel_gradient(name, 2)}; border: 1px solid {deco}; border-radius: 18px; }}
            QFrame#ChatMonitor QPushButton {{ background: {c['surface_secondary']}; color: {c['text']};
                border: 1px solid {deco}; border-radius: 9px; padding: 5px; }}
            QFrame#ChatMonitor QPushButton:hover {{ background: {c['surface_hover']}; border-color: {control}; }}
            QFrame#ChatMonitor QPushButton:disabled {{ color: {c['muted']}; background: transparent; }}
            QFrame#ChatMonitor QPushButton:focus {{ border-color: {ring}; }}
            QLabel#MonitorStatus {{ color: {c['accent']}; font-weight: 600; padding: 5px 0; }}
            QLabel#MonitorPreview {{ background: {c['surface']}; color: {c['muted']};
                border: 1px solid {deco}; border-radius: 9px; }}
            QLabel#ChatBrand {{ color: {c['text']}; font-size: 20px; font-weight: 600; padding-left: 0; }}
            QLabel#ChatTitle {{ font-size: 24px; font-weight: 600; }}
            QLabel#ChatEyebrow {{ color: {c['muted']}; font-size: 12px; font-weight: 500; }}
            QLabel#ChatWelcomeTitle {{ font-size: 28px; font-weight: 600; }}
            QLabel#ChatWelcomeText {{ color: {c['muted']}; font-size: 14px; }}
            QLabel#ChatSection {{ color: {c['muted']}; font-size: 12px; font-weight: 650; padding-top: 12px; }}
            QLabel#ChatStatus {{ color: {c['muted']}; font-size: 12px; }}
            QLabel#ComputerTaskStatus {{ color: {c['text']}; background: {c['surface_hover']};
                border: 1px solid {deco}; border-radius: 9px; padding: 7px 10px; font-size: 12px; }}
            QTextBrowser {{ font-size: 15px; }}
            QPushButton#ChatNew, QPushButton#ChatSend {{ background: {c['accent_fill']}; color: {c['on_accent']}; border: none; border-radius: {m.radius_button}px; font-weight: 650; min-height: {m.button_height}px; }}
            QPushButton#ChatNew:hover, QPushButton#ChatSend:hover {{ background: {c['accent_fill_hover']}; }}
            QPushButton#ChatQuiet, QPushButton#ChatTasks {{ background: transparent; border: 1px solid transparent; border-radius: 10px; color: {c['muted']}; text-align: left; padding: 7px 10px; }}
            QPushButton#ChatTasks {{ color: {c['text']}; background: {c['surface']}; border-color: {deco}; border-radius: 10px; font-size: 13px; padding: 4px 10px; }}
            QPushButton#ChatTasks:hover {{ background: {c['surface_hover']}; border-color: {control}; }}
            QPushButton#ChatQuiet:focus, QPushButton#ChatTasks:focus {{ border-color: {ring}; }}
            QPushButton#WorkspaceNav {{ text-align: left; padding: 6px 10px;
                border: 1px solid transparent; border-radius: 9px; background: transparent;
                color: {c['text']}; }}
            QPushButton#WorkspaceNav[selected="true"] {{ background: {c['accent_soft']}; font-weight: 600; }}
            QPushButton#WorkspaceNav:hover {{ background: {c['surface_hover']}; }}
            QToolButton[messageAction="true"] {{ background: transparent; border: 1px solid transparent; border-radius: 9px; }}
            QToolButton[messageAction="true"]:hover {{ background: {c['surface_hover']}; border-color: {deco}; }}
            QToolButton[messageAction="true"]:focus {{ border-color: {ring}; }}
            QToolButton#ChatConversationMenu {{ background: transparent; border: 1px solid transparent; border-radius: 12px; }}
            QToolButton#ChatConversationMenu:hover {{ background: {c['surface_hover']}; border-color: {deco}; }}
            QToolButton#ChatConversationMenu::menu-indicator {{ width: 0px; image: none; }}
            QPushButton#ChatQuiet:hover {{ color: {c['text']}; background: {c['surface_hover']}; }}
            QPushButton#ChatMore, QPushButton#ChatAddProject {{ background: transparent; border: 1px solid transparent; border-radius: 10px; color: {c['muted']}; padding: 0; font-size: 20px; }}
            QLineEdit#ChatSearch {{ background: {c['surface']}; color: {c['text']}; border: 1px solid {deco}; border-radius: 11px; padding: 7px 10px; min-height: 22px; }}
            QLineEdit#ChatSearch:focus {{ border-color: {ring}; }}
            QPushButton#ChatMore:hover, QPushButton#ChatAddProject:hover {{ color: {c['text']}; background: {c['surface_hover']}; border-color: {control}; }}
            QComboBox#ChatProject {{
                background: {c['surface']}; color: {c['text']}; border: 1px solid {control};
                border-radius: 9px; min-height: 24px;
            }}
            QComboBox#ChatProject {{ padding: 5px 30px 5px 12px; }}
            QComboBox#ChatModel {{ background: transparent; color: {c['muted']};
                border: 1px solid {deco}; border-radius: 10px; min-height: 22px;
                padding: 3px 30px 3px 10px; font-size: 12px; font-weight: 400; }}
            QComboBox#ChatProject:hover, QComboBox#ChatModel:hover {{ border-color: {c['border_strong']}; }}
            QComboBox#ChatProject:focus, QComboBox#ChatModel:focus {{ border: {m.focus_width}px solid {ring}; }}
            QComboBox::drop-down {{
                subcontrol-origin: padding; subcontrol-position: top right; width: 30px;
                border: 0; background: transparent;
            }}
            QComboBox QAbstractItemView {{
                background: {c['surface']}; color: {c['text']}; border: 1px solid {deco};
                border-radius: 10px; padding: 4px; selection-background-color: {c['surface_hover']};
            }}
            QPushButton#ChatModelSettings {{
                background: transparent; border: 1px solid transparent; border-radius: 9px;
                padding: 0; min-width: 34px; max-width: 34px; min-height: 34px; max-height: 34px;
            }}
            QPushButton#ChatModelSettings:hover {{
                background: {c['surface_hover']}; border-color: {control};
            }}
            QPushButton#ChatModelSettings:focus {{
                border: {m.focus_width}px solid {ring};
            }}
            QPushButton#ChatUsage {{ background: transparent; color: {c['muted']};
                border: 1px solid transparent; border-radius: 8px; padding: 3px 7px; font-size: 12px; }}
            QPushButton#ChatUsage:hover, QPushButton#ChatUsage:focus {{
                background: {c['surface_hover']}; border-color: {deco}; }}
            QFrame#ChatWelcome, QFrame#ChatComposer {{ background: transparent; border: none; }}
            QPlainTextEdit#ChatInput {{ background: {c['surface']}; color: {c['text']};
                border: 1px solid {deco}; border-radius: 14px; padding: 10px 12px;
                selection-background-color: {c['surface_hover']}; }}
            QPlainTextEdit#ChatInput:focus {{ border: 1px solid {ring}; }}
            QListWidget {{ background: transparent; border: none; outline: none; }}
            QListWidget::item {{ min-height: 38px; padding: 8px; border-radius: 8px; }}
            QListWidget::item:selected {{ background: {c['surface_hover']}; color: {c['text']}; }}
            QListWidget::item:hover {{ background: {c['surface']}; }}
            QMenu {{ background: {c['surface']}; color: {c['text']}; border: 1px solid {deco}; border-radius: 10px; padding: 5px; }}
            QMenu::item {{ border-radius: 7px; padding: 7px 16px; }}
            QMenu::item:selected {{ background: {c['surface_hover']}; }}
            QScrollBar:vertical {{ background: transparent; width: 8px; margin: 4px 0; }}
            QScrollBar::handle:vertical {{ background: {deco}; border-radius: 4px; min-height: 24px; }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0px; }}
            QScrollArea {{ background: transparent; }}
            QFrame#UserBubble {{ background: {c['accent_soft']}; border: none; border-radius: 14px; }}
            QFrame#AssistantBubble {{ background: transparent; border: none; border-radius: 14px; }}
            QLabel#BubbleHeading {{ color: {c['accent']}; font-size: 12px; font-weight: 700; background: transparent; }}
        """)
        self._update_selector_layout()
        self._sync_input_height()
        self._evict_view_cache()
        self._render_messages()
        self._refresh_chrome_theme()
        if self.testAttribute(Qt.WidgetAttribute.WA_WState_Created) and not self._chrome_installed:
            self._apply_native_titlebar_theme()

    def _load_projects(self, preferred=""):
        self._projects.blockSignals(True)
        self._projects.clear()
        for pid, name in self.store.projects():
            self._projects.addItem(name, pid)
        idx = self._projects.findData(preferred or self._project_id)
        self._projects.setCurrentIndex(max(0, idx))
        self._projects.blockSignals(False)
        sync_selector_tooltip(self._projects)
        self._update_selector_layout()
        self._project_changed()

    def _project_changed(self, *_):
        pid = self._projects.currentData()
        if not pid:
            return
        self._project_id = pid
        self._load_conversations()

    def _load_conversations(self, preferred=""):
        self._conversations.blockSignals(True)
        self._conversations.clear()
        self._offset = 0
        target = None
        rows = (self.store.search(self._project_id, self._search.text(), limit=50)
                if self._search.text().strip() else self.store.conversations(self._project_id)[:50])
        self._offset = len(rows)
        for cid, title, model_id in rows:
            item = QListWidgetItem(title)
            item.setData(Qt.ItemDataRole.UserRole, cid)
            item.setToolTip(f"{title}\n{model_id}")
            self._conversations.addItem(item)
            if cid == (preferred or self._conversation_id):
                target = item
        self._conversations.setCurrentItem(target)
        self._conversations.blockSignals(False)
        self._more.setVisible(len(rows) == 50)
        self._open_conversation(target.data(Qt.ItemDataRole.UserRole) if target else "")

    def _load_more_conversations(self):
        rows = (self.store.search(self._project_id, self._search.text(), limit=50, offset=self._offset)
                if self._search.text().strip() else self.store.conversations(self._project_id)[self._offset:self._offset + 50])
        for cid, title, model_id in rows:
            item = QListWidgetItem(title)
            item.setData(Qt.ItemDataRole.UserRole, cid)
            item.setToolTip(f"{title}\n{model_id}")
            self._conversations.addItem(item)
        self._offset += len(rows)
        self._more.setVisible(len(rows) == 50)

    def _conversation_changed(self, current, previous):
        self._open_conversation(current.data(Qt.ItemDataRole.UserRole) if current else "")

    def _conversation_context_menu(self, pos):
        item = self._conversations.itemAt(pos)
        if item is None:
            return
        self._conversations.setCurrentItem(item)
        self._conversation_menu_button.menu().popup(self._conversations.mapToGlobal(pos))

    def _open_conversation(self, cid: str):
        old_cid = self._conversation_id
        self._drafts[self._draft_key] = self._input.toPlainText()
        self._conversation_id = cid
        if hasattr(self, "_monitor"):
            self._monitor.setVisible(not self._busy_id or cid == self._busy_id)
        for action in self._conversation_actions:
            action.setEnabled(bool(cid))
        self._draft_key = cid or f"new:{self._project_id}"
        self._input.setPlainText(self._drafts.get(self._draft_key, ""))
        rec = self.store.conversation(cid) if cid else None
        self._title.setText(rec[2] if rec else "开始新对话")
        self._model.blockSignals(True)
        self._model.clear()
        for model_id, name in available_models():
            self._model.addItem(name, model_id)
            self._model.setItemData(self._model.count() - 1, f"{name} · {model_id}", Qt.ItemDataRole.ToolTipRole)
        if rec and rec[3] != "computer":
            idx = self._model.findData(rec[3])
            if idx < 0:
                self._model.addItem(f"已移除 · {rec[3]}", rec[3])
                idx = self._model.count() - 1
            self._model.setCurrentIndex(idx)
        self._model.blockSignals(False)
        sync_selector_tooltip(self._model)
        self._edit_bar.setVisible(bool(cid and cid in self._edit_targets))
        if cid != old_cid:
            # 先摘下当前会话行：可缓存则转入视图缓存，否则销毁
            outgoing = self._take_message_rows()
            if self._cacheable_cid and self._cacheable_cid == old_cid and not self._busy_request_id:
                self._cache_rows(old_cid, outgoing)
            else:
                self._drop_rows(outgoing)
            self._stream_label = None
        # 切到不同且内容未变更的已缓存会话时直接复用既有行控件，避免重建上百个
        # QTextBrowser 并重复排版长代码块（长会话切换卡顿优化）；同会话刷新始终从 DB 重建。
        if cid and cid != old_cid and cid in self._view_cache and not self._busy_request_id:
            cached = self._view_cache.pop(cid)
            if cid in self._cache_order:
                self._cache_order.remove(cid)
            self._cache_order.append(cid)
            for row in cached:
                self._messages.addWidget(row)
                row.show()
            self._stream_label = None
            self._cacheable_cid = cid
            sb = self._scroll.verticalScrollBar()
            QTimer.singleShot(0, lambda: sb.setValue(sb.maximum()))
        else:
            self._render_messages()
        self._schedule_bubble_fit()
        if self._busy_request_id:
            self._status.setText("正在生成回复…" if cid == self._busy_id else "另一段对话正在生成，请等待或返回停止")

    def _take_message_rows(self) -> list[QWidget]:
        rows = []
        while self._messages.count() > 0:
            item = self._messages.takeAt(0)
            if item.widget():
                rows.append(item.widget())
        return rows

    def _drop_rows(self, rows: list[QWidget]) -> None:
        for row in rows:
            row.hide()
            row.deleteLater()

    def _cache_rows(self, cid: str, rows: list[QWidget]) -> None:
        self._evict_view_cache(cid)
        for row in rows:
            # 保持父控件归属并隐藏（避免 setParent(None) 在 Windows 原生平台反复重建
            # 顶层窗口句柄与文本宽度重排）；重新插入 self._messages 后由 row.show() 恢复。
            row.hide()
        self._view_cache[cid] = rows
        self._cache_order.append(cid)
        while len(self._cache_order) > self._VIEW_CACHE_LIMIT:
            oldest = self._cache_order.pop(0)
            self._evict_view_cache(oldest)

    def _evict_view_cache(self, cid: str | None = None) -> None:
        if cid is None:
            for rows in self._view_cache.values():
                self._drop_rows(rows)
            self._view_cache.clear()
            self._cache_order.clear()
            return
        rows = self._view_cache.pop(cid, None)
        if rows is not None:
            self._drop_rows(rows)
        if cid in self._cache_order:
            self._cache_order.remove(cid)

    def _clear_messages(self):
        # 显式从 DB 重建时丢弃当前会话旧行及其缓存，防止复用陈旧内容
        self._evict_view_cache(self._conversation_id)
        self._drop_rows(self._take_message_rows())

    def _render_messages(self):
        sb = self._scroll.verticalScrollBar()
        old_value = sb.value()
        near_bottom = sb.maximum() - old_value <= 32
        self._rendering = True
        self._clear_messages()
        self._stream_label = None
        if self._conversation_id:
            records = self.store.message_records(self._conversation_id)
            requests = self.store.requests(self._conversation_id)
            by_id = {item["id"]: item for item in records}
            for user in (item for item in records if item["role"] == "user"):
                self._append_message("user", user["content"], user_id=user["id"])
                versions = [request for request in requests if request["user_message_id"] == user["id"]]
                chosen = next((request for request in versions
                               if request["status"] == "completed" and request["selected"]), None)
                activity_request = chosen or (versions[-1] if versions else None)
                if activity_request and activity_request["id"] not in self._activity_logs:
                    try:
                        saved = json.loads(activity_request.get("activity_json") or "[]")
                        if isinstance(saved, list):
                            self._activity_logs[activity_request["id"]] = [
                                activity_record(e) for e in saved[-200:] if isinstance(e, dict)]
                            if not saved:
                                self._activity_logs.pop(activity_request["id"], None)
                    except (ValueError, TypeError):
                        pass
                if activity_request and activity_request["id"] in self._activity_logs:
                    self._append_activity_card(activity_request["id"])
                if chosen:
                    answer = by_id.get(chosen["assistant_message_id"])
                    if answer:
                        self._append_message("assistant", answer["content"], meta=self._request_meta(chosen),
                                             user_id=user["id"], completed=True, usage_request=chosen)
                elif versions and versions[-1]["status"] in ("failed", "cancelled", "interrupted"):
                    last = versions[-1]
                    partial = by_id.get(last["assistant_message_id"])
                    self._append_message("assistant", (partial or {}).get("content") or "（无完整回复）",
                                         meta=self._request_meta(last), user_id=user["id"], usage_request=last)
            if self._conversation_id == self._busy_id:
                self._stream_label = self._append_message("stream", self._stream_text or "正在思考…")
        else:
            # 空状态位于消息区中央，输入区保持固定在底部。
            self._append_welcome()
        self._rendering = False
        self._cacheable_cid = self._conversation_id if (self._conversation_id and not self._busy_request_id) else None
        QTimer.singleShot(0, lambda: sb.setValue(sb.maximum() if near_bottom else min(old_value, sb.maximum())))

    def _append_welcome(self):
        row = QWidget(self._message_host)
        row.setObjectName("ChatWelcomeRow")
        row.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.addStretch(1)

        content = _FlowPanel(self._theme, 24, row)
        content.setObjectName("ChatWelcome")
        content.setMinimumWidth(300)
        content.setMaximumWidth(METRICS.reading_w)
        welcome = QVBoxLayout(content)
        welcome.setContentsMargins(28, 24, 28, 24)
        welcome.setSpacing(10)
        orb = FluidOrbWidget(state="idle", radius=18, theme=self._theme,
                             show_label=False, parent=content)
        orb.setFixedSize(56, 56)
        orb.setAccessibleName("Rivulet Organic Flow 待命")
        orb_row = QHBoxLayout()
        orb_row.addStretch(1)
        orb_row.addWidget(orb)
        orb_row.addStretch(1)
        welcome.addLayout(orb_row)

        title = QLabel("开始新对话")
        title.setObjectName("ChatWelcomeTitle")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        welcome.addWidget(title)
        subtitle = QLabel("在下方输入问题、整理文档，或描述你希望完成的任务。")
        subtitle.setWordWrap(True)
        subtitle.setObjectName("ChatWelcomeText")
        subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        welcome.addWidget(subtitle)

        row_layout.addWidget(content, 0, Qt.AlignmentFlag.AlignVCenter)
        row_layout.addStretch(1)
        self._messages.addWidget(row, 1)

    @staticmethod
    def _request_meta(request: dict) -> str:
        status = {"completed": "已完成", "failed": "失败", "cancelled": "已取消",
                  "interrupted": "已中断"}.get(request["status"], request["status"])
        if request.get("computer_status") and request["status"] == "completed":
            status = "对话已完成"
        seconds = (request["finished"] - request["started"]
                   if request["finished"] is not None and request["started"] is not None else None)
        elapsed = f"{seconds:.1f}s" if seconds is not None else "耗时未知"
        return f"{status} · {request.get('resolved_model') or '模型未知'} · {elapsed}"

    def _append_message(self, role: str, content: str, *, meta: str = "",
                        user_id: int | None = None, completed: bool = False, usage_request=None):
        sb = self._scroll.verticalScrollBar()
        was_near_bottom = sb.maximum() - sb.value() <= 32
        row = QWidget(self._message_host)
        row.setObjectName("ChatMessageRow")
        row.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        if role == "user":
            row_layout.addStretch(1)
        bubble = QFrame(row)
        bubble.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Maximum)
        bubble.setObjectName("UserBubble" if role == "user" else "AssistantBubble")
        available = max(160, self._scroll.viewport().width() - 24)
        bubble.setFixedWidth(self._message_width(content, available, role == "user"))
        body = QVBoxLayout(bubble)
        body.setContentsMargins(16, 12, 16, 12)
        if role != "user":
            heading_row = QHBoxLayout()
            heading_row.addWidget(BrandOrbWidget(size=24, theme=self._theme, parent=bubble))
            heading = QLabel("Rivulet")
            heading.setObjectName("BubbleHeading")
            heading_row.addWidget(heading)
            heading_row.addStretch(1)
            body.addLayout(heading_row)
        if role == "user":
            label = MessageView(content, streaming=True, parent=bubble)
        else:
            label = MessageView(content, streaming=role == "stream", parent=bubble)
        body.addWidget(label)
        actions = QHBoxLayout()
        actions.setSpacing(4)
        if role == "user" and user_id is not None:
            self._add_message_action(actions, "edit", "编辑消息",
                                     lambda: self._begin_edit(user_id, content))
            self._add_message_action(actions, "withdraw", "撤回消息",
                                     lambda: self._withdraw(user_id))
        elif role == "assistant" and user_id is not None:
            self._add_message_action(actions, "copy", "复制回复",
                lambda: QApplication.clipboard().setText(label.source))
            self._add_message_action(actions, "retry", "重新生成回复" if completed else "重试回复",
                lambda: self._repeat_turn(user_id, completed))
        if meta:
            detail = QLabel(meta)
            detail.setObjectName("ChatStatus")
            actions.addWidget(detail)
        if usage_request is not None:
            usage = QPushButton(usage_button_text(usage_request), bubble)
            usage.setObjectName("ChatUsage")
            usage.setToolTip("查看本轮输入、输出和缓存明细")
            usage.clicked.connect(lambda checked=False, b=usage, r=usage_request: show_usage_details(b, r, self._theme))
            actions.addWidget(usage)
        actions.addStretch(1)
        body.addLayout(actions)
        if usage_request and usage_request.get("computer_status"):
            status = usage_request["computer_status"]
            name = {"completed": "已完成", "failed": "失败", "stopped": "已停止",
                    "cancelled": "已取消", "unverified": "尚未验证", "pending": "等待后台结果",
                    "running": "执行中", "unknown": "状态未知", "error": "失败",
                    "incomplete": "未完成", "max_steps": "已达到步骤上限"}.get(status, status)
            reason = usage_request.get("computer_reason") or ""
            text = f"电脑任务 · {name}"
            if reason and status != "completed":
                text += f"\n{reason}"
            computer_status = QLabel(text, bubble)
            computer_status.setObjectName("ComputerTaskStatus")
            computer_status.setWordWrap(True)
            computer_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            body.addWidget(computer_status)
        row_layout.addWidget(bubble)
        if role != "user":
            row_layout.addStretch(1)
        # 气泡样式统一由 ChatWindow.set_theme 的窗口级 QSS 提供，避免每次渲染
        # 对每个 bubble 子树重复 setStyleSheet 触发全子树样式重算
        self._messages.addWidget(row)
        if was_near_bottom and not self._rendering:
            QTimer.singleShot(0, lambda: sb.setValue(sb.maximum()))
        return label

    def _message_width(self, content, available, user=False):
        maximum = min(METRICS.reading_w, available)
        if not user:
            return maximum
        metrics = self.fontMetrics()
        longest = max((metrics.horizontalAdvance(line) for line in content.splitlines()), default=0)
        return min(maximum, max(110, min(int(available * .78), longest + 40)))

    def _append_activity_card(self, rid, index=None):
        card = ActivityCard(rid, self._theme, self._message_host)
        card.setFixedWidth(min(METRICS.reading_w, max(160, self._scroll.viewport().width() - 24)))
        for event in self._activity_logs.get(rid, []):
            card.apply_event(event)
        if index is None:
            self._messages.addWidget(card, 0, Qt.AlignmentFlag.AlignLeft)
        else:
            self._messages.insertWidget(index, card, 0, Qt.AlignmentFlag.AlignLeft)
        return card

    def _record_activity(self, rid, cid, event):
        record = activity_record(event)
        if rid not in self._activity_logs:
            self._activity_logs[rid] = []
            if len(self._activity_logs) > 50:
                self._activity_logs.pop(next(iter(self._activity_logs)))
        self._activity_logs[rid].append(record)
        if len(self._activity_logs[rid]) > 200:
            self._activity_logs[rid].pop(0)
        if cid != self._conversation_id:
            return
        for index in range(self._messages.count()):
            card = self._messages.itemAt(index).widget()
            if isinstance(card, ActivityCard) and card.request_id == rid:
                card.apply_event(record)
                return
        self._append_activity_card(rid, max(0, self._messages.count() - 1))

    def _schedule_bubble_fit(self):
        if not getattr(self, "_bubble_fit_pending", False):
            self._bubble_fit_pending = True
            QTimer.singleShot(0, self._fit_message_bubbles)

    def _fit_message_bubbles(self):
        self._bubble_fit_pending = False
        if not hasattr(self, "_messages"):
            return
        available = max(160, self._scroll.viewport().width() - 24)
        for index in range(self._messages.count()):
            row = self._messages.itemAt(index).widget()
            if row is None:
                continue
            user = row.findChild(QFrame, "UserBubble")
            assistant = row.findChild(QFrame, "AssistantBubble")
            if isinstance(row, ActivityCard):
                row.setFixedWidth(min(METRICS.reading_w, available))
            if user is not None:
                view = user.findChild(MessageView)
                user.setFixedWidth(self._message_width(view.source if view else "", available, True))
            if assistant is not None:
                assistant.setFixedWidth(min(METRICS.reading_w, available))

    def _add_message_action(self, row, kind: str, title: str, callback):
        button = QToolButton(self)
        button.setObjectName("ChatAction" + kind.capitalize())
        button.setProperty("messageAction", True)
        button.setIcon(_message_action_icon(kind, palette(self._theme)["text"]))
        button.setIconSize(QSize(22, 22))
        button.setFixedSize(34, 34)
        button.setToolTip(title)
        button.setAccessibleName(title)
        button.setEnabled(not self._busy_request_id)
        button.clicked.connect(callback)
        row.addWidget(button)

    def _new_conversation(self):
        model_id = self._model.currentData()
        if not model_id:
            self._status.setText("请先在配置中添加模型")
            return
        cid = self.store.create_conversation(self._project_id, model_id)
        self._load_conversations(cid)
        self._input.setFocus()

    def _model_changed(self, *_):
        sync_selector_tooltip(self._model)
        if hasattr(self, "_model_settings") and hasattr(self, "_send"):
            self._update_selector_layout()
        if self._conversation_id and self._model.currentData() and self._conversation_id != self._busy_id:
            self.store.set_model(self._conversation_id, self._model.currentData())

    def _open_capabilities(self, _checked=False, *, tab=None):
        from rivulet.desktop.windows.capabilities import CapabilitiesDialog
        dialog = CapabilitiesDialog(self.store, self._project_id, self, theme=self._theme)
        if tab is not None:
            dialog.tabs.setCurrentIndex(tab)
        dialog.exec()

    def _manage_models(self):
        from rivulet.desktop.windows.model_settings import ModelSettingsDialog
        dialog = ModelSettingsDialog(self)
        # G1.1 U01：应用自有弹窗统一原生窗口框架与标题栏主题
        try:
            from rivulet.desktop.windows.window_chrome import default_chrome_controller
            default_chrome_controller().apply(dialog, self._theme, "dialog")
        except Exception:
            pass
        if dialog.exec():
            self._open_conversation(self._conversation_id)
            self._status.setText("模型配置已保存")

    def submit_desktop_draft(self, draft) -> bool:
        """Send the floating composer through the same chat agent."""
        if self._busy_request_id or not draft.submittable:
            return False
        model_id = self._model.currentData()
        direct = direct_cua_goal(draft.text) is not None
        if not model_id and not direct:
            self._status.setText("请先配置可用模型")
            return False
        model_id = model_id or "computer"
        text = draft.text.strip()
        if draft.attachments:
            names = "、".join(a.display_name() for a in draft.attachments)
            text = (text + "\n\n" if text else "") + f"附带本地文件：{names}"
        created = False
        try:
            if not direct:
                self.service.validate_model(model_id)
            if not self._conversation_id:
                self._conversation_id = self.store.create_conversation(self._project_id, model_id)
                created = True
            self._preserve_draft_on_accept = True
            self.service.start(self._conversation_id, text, model_id,
                on_event=self._bridge.event.emit, attachments=draft.attachments)
            return True
        except Exception as exc:
            self._preserve_draft_on_accept = False
            if created:
                self.store.delete_conversation(self._conversation_id)
                self._conversation_id = ""
            self._status.setText(str(exc))
            return False

    def _send_message(self):
        text = self._input.toPlainText().strip()
        if not text or self._busy_request_id:
            return
        model_id = self._model.currentData()
        direct = direct_cua_goal(text) is not None
        if not model_id and not direct:
            self._status.setText("请先配置可用模型")
            return
        if direct and not model_id:
            model_id = "computer"
        created = False
        self._preserve_draft_on_accept = False
        edit_id = self._edit_targets.get(self._conversation_id)
        if edit_id and self.store.has_later_turn(self._conversation_id, edit_id):
            if not self._confirm_tail_change("编辑此消息会将后续轮次移入本地归档。继续发送？"):
                return
        try:
            if not direct:
                self.service.validate_model(model_id)
            if not self._conversation_id:
                self._conversation_id = self.store.create_conversation(self._project_id, model_id)
                created = True
            cid = self._conversation_id
            self.service.start(cid, text, model_id, on_event=self._bridge.event.emit,
                               edit_message_id=edit_id)
        except Exception as exc:
            if created:
                self.store.delete_conversation(self._conversation_id)
                self._conversation_id = ""
            self._status.setText(str(exc))
            return

    def _confirm_tail_change(self, message: str) -> bool:
        return confirm(self, "确认消息操作", message, action="继续")

    def _begin_edit(self, user_id: int, content: str):
        if not self._conversation_id or self._busy_request_id:
            return
        if self._input.toPlainText().strip() and not self._confirm_tail_change("编辑消息将替换当前输入草稿。继续？"):
            return
        self._edit_targets[self._conversation_id] = user_id
        self._input.setPlainText(content)
        self._edit_bar.show()
        self._input.setFocus()

    def _cancel_edit(self):
        self._edit_targets.pop(self._conversation_id, None)
        self._edit_bar.hide()
        self._input.clear()

    def _withdraw(self, user_id: int):
        cid = self._conversation_id
        if not cid or self._busy_request_id:
            return
        note = "撤回此消息并将其后续轮次移入本地归档，原文会放回输入框。"
        if self._input.toPlainText().strip():
            note += " 当前草稿将被替换。"
        if not self._confirm_tail_change(note):
            return
        try:
            content = self.store.withdraw_from(cid, user_id)
        except ValueError as exc:
            self._status.setText(str(exc))
            return
        self._edit_targets.pop(cid, None)
        self._edit_bar.hide()
        self._load_conversations(cid)
        self._input.setPlainText(content)
        self._input.setFocus()
        self._status.setText("消息已撤回，原文已放回输入框")

    def _history_versions(self):
        cid, project = self._conversation_id, self._project_id
        if not cid or self._busy_request_id:
            return
        from datetime import datetime
        from PySide6.QtWidgets import QListWidget, QTextBrowser, QLabel
        from rivulet.desktop.windows.surface_dialogs import SurfaceDialog
        reasons = {"edit": "编辑", "withdraw": "撤回", "regenerate": "重新生成", "restore": "恢复版本"}
        try:
            entries = self.store.list_archives(project, cid)
            revision = self.store.archive_revision(cid)
        except ValueError as exc:
            self._status.setText(str(exc))
            return
        dialog = SurfaceDialog(self, "历史版本", "选择一个归档查看内容。恢复前会保存当前对话。")
        dialog.resize(650, 520)
        listing = QListWidget(dialog)
        preview = QTextBrowser(dialog)
        preview.setOpenLinks(False)
        notice = QLabel("暂无历史版本" if not entries else "", dialog)
        dialog.body.addWidget(listing, 1)
        dialog.body.addWidget(preview, 2)
        dialog.body.addWidget(notice)
        for item in entries:
            stamp = datetime.fromtimestamp(item["created"]).strftime("%Y-%m-%d %H:%M")
            listing.addItem(f"{stamp} · {reasons.get(item['reason'], item['reason'])} · "
                            f"{item['count']} 条 · {item['preview']}")
        dialog.finish("恢复此版本", safe_default=True)
        restore = dialog.actions.itemAt(dialog.actions.count() - 1).widget()
        restore.setEnabled(False)
        def selected(index):
            if index < 0:
                return
            item = entries[index]
            try:
                snapshot = self.store.get_archive(project, cid, item["id"])
                preview.setPlainText("\n\n".join(
                    ("你" if m["role"] == "user" else "Rivulet") + "\n" + m["content"]
                    for m in snapshot.get("messages", [])))
                notice.setText("" if item["restorable"] else "旧归档缺少完整对话，只能预览。")
                restore.setEnabled(item["restorable"])
            except (ValueError, KeyError) as exc:
                notice.setText(str(exc))
                restore.setEnabled(False)
        listing.currentRowChanged.connect(selected)
        if entries:
            listing.setCurrentRow(0)
        if dialog.exec() != dialog.DialogCode.Accepted or listing.currentRow() < 0:
            return
        if not confirm(self, "恢复历史版本", "当前对话会先保存为历史版本，随后恢复所选版本。继续？", action="恢复"):
            return
        try:
            self.store.restore_archive(project, cid, entries[listing.currentRow()]["id"],
                                       expected_revision=revision)
            self._evict_view_cache(cid)
            self._load_conversations(cid)
            self._status.setText("历史版本已恢复")
        except (ValueError, KeyError, Exception) as exc:
            self._status.setText(f"恢复失败：{exc}")

    def _repeat_turn(self, user_id: int, regenerate: bool):
        cid = self._conversation_id
        if not cid or self._busy_request_id:
            return
        later = self.store.has_later_turn(cid, user_id)
        if later and not self._confirm_tail_change("重新生成此轮会将后续轮次移入本地归档。继续？"):
            return
        model_id = self._model.currentData()
        source = next((r["content"] for r in self.store.message_records(cid)
                       if r["id"] == user_id), "")
        direct = direct_cua_goal(source) is not None
        if not model_id and not direct:
            self._status.setText("请选择可用模型")
            return
        model_id = model_id or "computer"
        try:
            if not direct:
                self.service.validate_model(model_id)
            self._preserve_draft_on_accept = True
            self.service.start(cid, "", model_id, on_event=self._bridge.event.emit,
                user_message_id=user_id, regenerate=regenerate, truncate_after=later)
        except Exception as exc:
            self._preserve_draft_on_accept = False
            self._status.setText(str(exc))

    def _repeat(self, regenerate: bool):
        if self._conversation_id:
            uid = self.store.last_user_message_id(self._conversation_id)
            if uid is not None:
                self._repeat_turn(uid, regenerate)

    def _send_or_stop(self):
        if self._busy_request_id:
            if self.service.cancel_active(self._busy_request_id):
                self._status.setText("正在停止生成…")
            return
        self._send_message()

    def _on_service_event(self, event: dict):
        rid = event.get("request_id", "")
        cid = event.get("conversation_id", "")
        kind = event.get("type", "")
        if kind == "accepted":
            self._monitor.set_active(True)
            self._cacheable_cid = None
            self._evict_view_cache(cid)
            self._busy_id = cid
            self._busy_request_id = rid
            if self._monitor.preview_opt.isChecked():
                self.service.set_cua_preview(rid, True)
            self._stream_text = ""
            self._brand_orb.setState("thinking")
            if not self._preserve_draft_on_accept:
                self._edit_targets.pop(cid, None)
                self._edit_bar.hide()
                self._drafts.pop(self._draft_key, None)
                self._input.clear()
            self._preserve_draft_on_accept = False
            self._send.setText("停止")
            self._status.setText("正在生成回复…")
            self._load_conversations(cid)
            return
        if rid != self._busy_request_id:
            if kind in ("finished", "failed", "cancelled") and cid == self._conversation_id:
                self._evict_view_cache(cid)
                self._load_conversations(cid)
            return
        if kind == "progress":
            status = event.get("status", "正在执行…")
            if isinstance(status, dict):
                self._monitor.activity(status)
                self._record_activity(rid, cid, status)
                return
            if cid == self._conversation_id:
                self._status.setText(status)
                if self._stream_label and not self._stream_text:
                    self._stream_label.set_content(status, streaming=True)
            return
        if kind == "token":
            if cid in self._view_cache:
                self._evict_view_cache(cid)
            self._stream_text += event.get("delta", "")
            if cid == self._conversation_id and self._stream_label:
                sb = self._scroll.verticalScrollBar()
                near_bottom = sb.maximum() - sb.value() <= 32
                self._stream_label.set_content(self._stream_text, streaming=True)
                if near_bottom:
                    QTimer.singleShot(0, lambda: sb.setValue(sb.maximum()))
            return
        if kind in ("finished", "failed", "cancelled"):
            if rid in self._activity_logs:
                self._activity_logs[rid].append({"kind": "finish", "status": kind})
                try:
                    self.store.save_activity(rid, self._activity_logs[rid])
                except sqlite3.Error:
                    pass
            self._monitor.set_active(False)
            self._monitor.show()
            self._evict_view_cache(cid)
            self._busy_id = ""
            self._busy_request_id = ""
            self._stream_text = ""
            self._brand_orb.setState("completed" if kind == "finished" else
                                      ("error" if kind == "failed" else "idle"))
            self._send.setText("发送")
            if cid == self._conversation_id:
                self._status.setText("已完成" if kind == "finished" else
                                     ("已取消" if kind == "cancelled" else f"发送失败：{event.get('error', '')}"))
            else:
                self._status.setText("上一段对话已结束")
            self._load_conversations(self._conversation_id)

    def _create_project(self):
        name, ok = get_text(self, "新建项目", "项目名称")
        if ok and name.strip():
            self._load_projects(self.store.create_project(name))
            self._status.setText("原有未分组对话可在默认项目中查看")

    def _rename_project(self):
        name, ok = get_text(self, "重命名项目", "项目名称", text=self._projects.currentText())
        if ok and name.strip():
            self.store.rename_project(self._project_id, name)
            self._load_projects(self._project_id)

    def _delete_project(self):
        if self._project_id == "default":
            self._status.setText("默认项目不能删除")
            return
        if any(cid == self._busy_id for cid, _, _ in self.store.conversations(self._project_id)):
            self._status.setText("请等待当前回复结束后删除项目")
            return
        if _confirm_delete(self, "删除项目", "删除此项目及其中所有对话？"):
            self.store.delete_project(self._project_id)
            self._load_projects("default")

    def _rename_conversation(self):
        rec = self.store.conversation(self._conversation_id) if self._conversation_id else None
        if not rec:
            return
        name, ok = get_text(self, "重命名对话", "对话标题", text=rec[2])
        if ok and name.strip():
            self.store.rename_conversation(rec[0], name)
            self._load_conversations(rec[0])

    def _delete_conversation(self):
        cid = self._conversation_id
        if not cid or cid == self._busy_id:
            return
        if _confirm_delete(self, "删除对话", "删除此对话及全部消息？"):
            self.store.delete_conversation(cid)
            self._conversation_id = ""
            self._load_conversations()

    def _move_conversation(self):
        cid = self._conversation_id
        if not cid or cid == self._busy_id:
            return
        projects = [(pid, name) for pid, name in self.store.projects() if pid != self._project_id]
        if not projects:
            self._status.setText("请先创建另一个项目")
            return
        labels = [f"{name}  ({index})" for index, (pid, name) in enumerate(projects, 1)]
        label, ok = choose(self, "移动对话", "目标项目", labels)
        if ok:
            target = projects[labels.index(label)][0]
            self.store.move_conversation(cid, target)
            self._conversation_id = ""
            self._load_projects(target)
            self._load_conversations(cid)


# ── G1.1 U06：统一主题化的删除确认（默认「否」）──────────────────────
def _confirm_delete(parent, title: str, text: str) -> bool:
    return confirm(parent, title, text, action="删除", destructive=True)
