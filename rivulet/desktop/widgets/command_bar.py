"""QuickCommand 快捷输入面板（指南第 3 页）。

宽 560（最小 420），高随内容变化，外边距 16；顶部品牌与状态；输入框最小高 88，
支持多行；底部显示当前窗口与发送按钮；Enter 提交，Shift+Enter 换行，
Esc 隐藏；最近任务最多 3 条；文本与附件均为空时禁用发送；提交后显示真实 task_id
与状态并保留原始输入。
"""
from __future__ import annotations

from typing import List, Optional

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QKeyEvent, QLinearGradient, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QTextEdit, QVBoxLayout, QWidget

from rivulet.desktop.models import TaskDraft
from rivulet.desktop.theme import METRICS, palette
from rivulet.desktop.widgets.attachment_composer import AttachmentComposer
from rivulet.desktop.windows.chrome_shell import CloseButton
from rivulet.desktop.windows.window_surface import (
    clip_surface, configure_surface, set_surface_color, uses_opaque_windows,
)


class QuickCommand(QFrame):
    """无边框快捷面板；由 AmbientWindow 定位/显示。"""

    submitted = Signal(object)   # TaskDraft
    hiddenRequested = Signal()
    openDesktopRequested = Signal()
    rejectionNotified = Signal(list)

    def __init__(self, *, theme: str = "dark", parent=None):
        super().__init__(parent)
        self._theme = theme
        self.setObjectName("Card")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setFixedWidth(METRICS.quickcommand_w)
        self.setMinimumWidth(METRICS.quickcommand_min_w)
        self.setWindowFlags(Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                            | Qt.WindowType.WindowStaysOnTopHint)
        configure_surface(self, palette(theme)["surface"])
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        c = palette(theme)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        head = QHBoxLayout()
        self._brand = QLabel("桌面助手")
        self._brand.setObjectName("Title")
        self._brand.setStyleSheet(f"color: {c['accent']};")
        self._status = QLabel("待命")
        self._status.setObjectName("Muted")
        head.addWidget(self._brand)
        head.addStretch(1)
        head.addWidget(self._status)
        close = CloseButton(self, theme=theme, label="收起桌面助手")
        self._close_button = close
        close.setObjectName("QuickClose")
        close.setFixedSize(28, 28)
        close.setToolTip("收起快捷面板")
        close.setAccessibleName("收起快捷面板")
        close.clicked.connect(self._close_panel)
        head.addWidget(close)
        root.addLayout(head)

        self._composer = AttachmentComposer(theme=theme, parent=self)
        self._composer.rejected.connect(self.rejectionNotified)
        self._composer.changed.connect(lambda _: self._sync_send())
        root.addWidget(self._composer)

        self._input = QTextEdit(self)
        self._input.setPlaceholderText("给 Rivulet 下个任务…")
        self._input.setMinimumHeight(METRICS.quickcommand_input_min_h)
        self._input.setMaximumHeight(220)
        self._input.installEventFilter(self)
        self._input.textChanged.connect(self._sync_send)
        root.addWidget(self._input)

        self._recent = QLabel("")
        self._recent.setObjectName("Muted")
        self._recent.hide()
        root.addWidget(self._recent)

        foot = QHBoxLayout()
        self._window = QLabel("Enter 发送 · Shift+Enter 换行")
        self._window.setObjectName("Muted")
        self._send = QPushButton("发送")
        self._send.setObjectName("QuickAction")
        self._send.setEnabled(False)
        self._send.clicked.connect(self._submit)
        self._desktop = QPushButton("桌面版")
        self._desktop.setObjectName("QuickAction")
        self._desktop.setAccessibleName("打开桌面版")
        self._desktop.clicked.connect(self._open_desktop)
        foot.addWidget(self._window, 1)
        foot.addWidget(self._desktop)
        foot.addWidget(self._send)
        root.addLayout(foot)
        self.set_theme(theme)

    def eventFilter(self, watched, event):  # noqa: N802
        from PySide6.QtCore import QEvent
        if watched is self._input and event.type() == QEvent.Type.KeyPress:
            if event.key() == Qt.Key.Key_Escape:
                self._close_panel()
                return True
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not (
                event.modifiers() & Qt.KeyboardModifier.ShiftModifier
            ):
                self._submit()
                return True
        return super().eventFilter(watched, event)

    def keyPressEvent(self, e: QKeyEvent):  # noqa: N802
        if e.key() == Qt.Key.Key_Escape:
            self._close_panel()
            return
        if e.key() == Qt.Key.Key_Return and not (e.modifiers() & Qt.KeyboardModifier.ShiftModifier):
            e.accept()
            self._submit()
            return
        super().keyPressEvent(e)

    def _sync_send(self) -> None:
        self._send.setEnabled(bool(self._input.toPlainText().strip()) or bool(self._composer.records()))

    def _close_panel(self) -> None:
        self.hide()
        self.hiddenRequested.emit()

    def _open_desktop(self) -> None:
        self._close_panel()
        self.openDesktopRequested.emit()

    def focus_input(self) -> None:
        from PySide6.QtWidgets import QApplication
        self.activateWindow()
        if QApplication.platformName() in ("offscreen", "minimal"):
            # Headless Qt has no window manager to activate a tool window.
            import warnings
            with warnings.catch_warnings():
                warnings.filterwarnings("ignore", category=DeprecationWarning,
                                        message=".*QApplication.setActiveWindow.*")
                QApplication.setActiveWindow(self)
        self._input.setFocus(Qt.FocusReason.OtherFocusReason)

    def showEvent(self, event):  # noqa: N802
        clip_surface(self, self.rect(), 18)
        super().showEvent(event)
        self.focus_input()

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        clip_surface(self, self.rect(), 18)

    def _submit(self) -> None:
        text = self._input.toPlainText()
        records = self._composer.records()
        if not text.strip() and not records:
            return
        draft = TaskDraft(text=text, attachments=tuple(records), mode="stream")
        self.submitted.emit(draft)
        # 保留原始输入，不清空；提交后由控制器回传真实 task_id 与状态

    def set_status(self, text: str) -> None:
        self._status.setText(text)

    def clear_draft(self) -> None:
        self._input.clear()
        self._composer.clear()

    def set_recent(self, tasks: List[str]) -> None:
        if not tasks:
            self._recent.hide()
            return
        self._recent.setText("最近：" + " · ".join(tasks[:3]))
        self._recent.show()

    def set_current_window(self, title: str) -> None:
        self._window.setText(f"当前窗口：{title or '未检测'}")

    def draft(self) -> TaskDraft:
        return TaskDraft(self._input.toPlainText(), tuple(self._composer.records()), "stream")

    def set_theme(self, theme: str) -> None:
        """主题变更后同步品牌色与附件条内联样式。"""
        self._theme = theme
        self._close_button.set_theme(theme)
        c = palette(theme)
        set_surface_color(self, c["surface"])
        from rivulet.desktop.windows.chat_window import _task_icon
        self._desktop.setIcon(_task_icon(c["text"], 14))
        pm = QPixmap(32, 32)
        pm.fill(Qt.GlobalColor.transparent)
        icon = QPainter(pm)
        icon.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        icon.scale(2, 2)
        icon.setPen(QPen(QColor(c["text"]), 1.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        icon.drawLine(2, 7, 14, 2)
        icon.drawLine(14, 2, 10, 14)
        icon.drawLine(10, 14, 7, 9)
        icon.drawLine(7, 9, 2, 7)
        icon.drawLine(7, 9, 14, 2)
        icon.end()
        self._send.setIcon(QIcon(pm))
        self._brand.setStyleSheet(f"color: {c['accent']};")
        self._composer.set_theme(theme)
        self.setStyleSheet(
            "QFrame#Card { background: transparent; border: none; }"
            "QToolButton#QuickClose { background: transparent; border: none; padding: 0; }"
            f"QPushButton#QuickAction {{ background: {c['surface']}; color: {c['text']}; "
            f"border: 1px solid {c['decorative_border']}; border-radius: 9px; "
            "font-size: 12px; min-height: 28px; padding: 0 9px; }"
            f"QPushButton#QuickAction:hover {{ background: {c['surface_hover']}; }}"
            f"QPushButton#QuickAction:disabled {{ color: {c['muted']}; }}"
        )
        self.update()

    def paintEvent(self, event):  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        c = palette(self._theme)
        surface = QLinearGradient(0, 0, self.width(), self.height())
        surface.setColorAt(0, QColor(c["surface"]))
        surface.setColorAt(1, QColor(c["surface_secondary"]))
        if uses_opaque_windows():
            p.fillRect(self.rect(), surface)
        p.setBrush(surface)
        p.setPen(QPen(QColor(c["decorative_border"]), 1))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 18, 18)
        p.end()

