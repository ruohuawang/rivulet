"""Collapsible chat monitor for live, scoped execution activity."""
import base64

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QCheckBox, QDialog, QFrame, QLabel, QPushButton, QVBoxLayout, QWidget


class WindowPreview(QDialog):
    closed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent, Qt.WindowType.Tool | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setWindowTitle("已授权窗口预览")
        self.resize(800, 500)
        self._image = QPixmap()
        self.label = QLabel("等待已授权窗口画面", self)
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout = QVBoxLayout(self)
        layout.addWidget(self.label)

    def show_image(self, image):
        self._image = image
        self._fit()

    def _fit(self):
        if hasattr(self, "label") and not self._image.isNull():
            self.label.setPixmap(self._image.scaled(
                self.label.size(), Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def closeEvent(self, event):
        self.closed.emit()
        super().closeEvent(event)


class ExecutionMonitor(QFrame):
    pauseRequested = Signal(bool)
    takeoverRequested = Signal()
    previewRequested = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("ChatMonitor")
        self.expanded = True
        self.paused = False
        self.verified = 0
        self._verified_ids = set()
        self.pending = 0
        self.has_scope = False
        self._preview_window = None
        self._preview_before_pause = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 12, 8, 12)
        self.toggle = QPushButton(self)
        self.toggle.setAccessibleName("收起或展开执行监视器")
        self.toggle.clicked.connect(self._toggle)
        layout.addWidget(self.toggle)
        self.body = QWidget(self)
        body = QVBoxLayout(self.body)
        body.setContentsMargins(4, 8, 4, 0)
        self.status = QLabel("待命", self.body)
        self.status.setObjectName("MonitorStatus")
        self.preview = QLabel("授权窗口预览\n尚无画面", self.body)
        self.preview.setObjectName("MonitorPreview")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setFixedHeight(104)
        self.preview.setWordWrap(True)
        self.preview_opt = QCheckBox("显示窗口画面", self.body)
        self.preview_opt.setToolTip("启用后在本机显示当前及后续任务的已授权窗口。画面可能包含敏感信息，关闭开关可停止预览。")
        self.preview_opt.setChecked(True)
        self.preview_opt.toggled.connect(self._toggle_preview)
        body.addWidget(self.preview)
        body.addWidget(self.preview_opt)
        self.route = QLabel("当前路由  —", self.body)
        self.counts = QLabel("", self.body)
        for label in (self.status, self.route, self.counts):
            label.setWordWrap(True)
            body.addWidget(label)
        body.addStretch(1)
        self.pause = QPushButton("暂停", self.body)
        self.takeover = QPushButton("暂停并打开助手", self.body)
        self.pause.clicked.connect(lambda: self.pauseRequested.emit(not self.paused))
        self.takeover.clicked.connect(self.takeoverRequested.emit)
        body.addWidget(self.pause)
        body.addWidget(self.takeover)
        layout.addWidget(self.body, 1)
        self.set_active(False)
        self._layout_panel()

    def _layout_panel(self):
        self.setFixedWidth(188 if self.expanded else 44)
        self.toggle.setText("执行监视器  ›" if self.expanded else "‹")
        self.body.setVisible(self.expanded)

    def _toggle(self):
        self.expanded = not self.expanded
        self._layout_panel()

    def _toggle_preview(self, enabled):
        if not enabled:
            self.preview.clear()
            self.preview.setText("授权窗口预览\n尚无画面")
            if self._preview_window is not None:
                window, self._preview_window = self._preview_window, None
                window.close()
                window.deleteLater()
        else:
            self._show_preview()
        self.previewRequested.emit(enabled)

    def _show_preview(self):
        if self._preview_window is None:
            self._preview_window = WindowPreview(self.window())
            self._preview_window.closed.connect(self._preview_closed)
        self._preview_window.show()
        self._preview_window.raise_()

    def _close_preview(self):
        if self._preview_window is not None:
            window, self._preview_window = self._preview_window, None
            window.blockSignals(True)
            window.close()
            window.deleteLater()

    def _preview_closed(self):
        window, self._preview_window = self._preview_window, None
        if window is not None:
            window.deleteLater()
        if self.preview_opt.isChecked():
            self.preview_opt.setChecked(False)
        self.preview.clear()
        self.preview.setText("授权窗口预览\n尚无画面")

    def set_active(self, active):
        if self._preview_before_pause:
            self.preview_opt.blockSignals(True)
            self.preview_opt.setChecked(True)
            self.preview_opt.blockSignals(False)
            self._preview_before_pause = False
        self.paused = False
        self.has_scope = False
        self.verified = self.pending = 0
        self._verified_ids.clear()
        self.status.setText("运行中" if active else "待命")
        self.route.setText("当前路由  —")
        self.preview_opt.setEnabled(True)
        if active and self.preview_opt.isChecked():
            self._show_preview()
        elif not active:
            self._close_preview()
        if active or self._preview_window is None:
            self.preview.clear()
            self.preview.setText("授权窗口预览\n尚无画面")
        if active and self._preview_window is not None:
            self._preview_window._image = QPixmap()
            self._preview_window.label.clear()
            self._preview_window.label.setText("等待已授权窗口画面")
        self._refresh()

    def _refresh(self):
        self.counts.setText(f"已验证动作  {self.verified}\n待执行动作  {self.pending}")
        self.pause.setEnabled(self.has_scope)
        self.takeover.setEnabled(self.has_scope and not self.paused)
        self.pause.setText("继续" if self.paused else "暂停")

    def set_paused(self, paused):
        self.paused = paused
        if paused:
            self._preview_before_pause = self.preview_opt.isChecked()
            self.preview_opt.setChecked(False)
            self.preview_opt.setEnabled(False)
        elif self._preview_before_pause:
            self._preview_before_pause = False
            self.preview_opt.setChecked(True)
        if not paused:
            self.preview_opt.setEnabled(True)
        self.status.setText("已暂停" if paused else "运行中")
        self._refresh()

    def activity(self, event):
        tool = event.get("tool", "")
        kind = event.get("kind")
        self.has_scope = True
        action = tool in ("cua_action", "cua_batch")
        if kind == "start" and action:
            self.pending += event.get("count", 1)
        if kind == "result" and action:
            self.pending = max(0, self.pending - event.get("count", 1))
            self._verified_ids.update(event.get("verified_ids") or [])
            self.verified = len(self._verified_ids)
        if event.get("route"):
            self.route.setText("当前路由  " + str(event["route"]))
        if event.get("image") and self.preview_opt.isChecked():
            try:
                image = QPixmap()
                if image.loadFromData(base64.b64decode(event["image"], validate=True)):
                    if self._preview_window is not None:
                        self._preview_window.show_image(image)
                    self.preview.setPixmap(image.scaled(
                        max(1, self.preview.width()), self.preview.height(),
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation))
            except (ValueError, TypeError):
                pass
        if not self.paused:
            self.status.setText("执行中" if action else "观察中")
        self._refresh()
