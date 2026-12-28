"""Non-interactive, temporary status beside the desktop orb."""
from __future__ import annotations

import os
import re

from PySide6.QtCore import QPoint, QSize, Qt, QTimer
from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

from rivulet.desktop.theme import palette


def public_status(text: str) -> str:
    """Keep status short and avoid displaying obvious credentials."""
    text = re.sub(r"(?i)(?:sk-[\w-]{12,}|(?:api[_ -]?key|password|token|验证码|密码)\s*[:：=]\s*\S+)",
                  "〔已隐藏〕", str(text or ""))
    return " ".join(text.split())[:180]


_ACTION_STATUS = {
    "click": "正在单击屏幕上的目标",
    "type": "正在向当前输入框输入文字",
    "key": "正在使用导航按键",
    "open_url": "正在请求浏览器打开网页",
    "scroll": "正在滚动页面",
    "move": "正在移动到目标位置",
    "screenshot": "正在重新观察屏幕",
    "wait": "正在等待页面响应",
}

_SAFE_FAILURES = (
    "目标控件包含敏感操作", "目标链接需要单独确认", "无法核验目标窗口",
    "无法核验当前前台窗口", "目标窗口身份不可用", "目标进程身份不可用",
    "Windows 窗口或控件信息读取失败", "系统安全窗口不可操作",
    "当前桌面任务授权已撤销", "桌面状态已变化，请重新观察",
    "审批拒绝或超时", "终端输入已被拦截",
)


def execution_status(event_type: str, payload: dict) -> str:
    """Summarize observable execution events without exposing model reasoning or input."""
    name = str(payload.get("name") or payload.get("action") or "")
    if event_type == "action":
        return _ACTION_STATUS.get(name, "正在执行下一步操作")
    if event_type == "action.result":
        if payload.get("stale"):
            return "画面已变化，正在重新观察"
        if not payload.get("ok"):
            detail = str(payload.get("detail") or "")
            reason = next((s for s in _SAFE_FAILURES if s in detail), "")
            return "操作未执行" + (f"。{reason}" if reason else "，正在检查原因")
        return "操作已执行，正在检查屏幕变化"
    if event_type == "state":
        return {"observing": "正在查看最新屏幕画面",
                "thinking": "正在根据当前画面选择下一步"}.get(payload.get("state"), "")
    return ""


class AgentBubble(QWidget):
    def __init__(self, theme="light"):
        flags = (Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint |
                 Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus |
                 Qt.WindowType.WindowTransparentForInput)
        super().__init__(None, flags)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFixedWidth(292)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 10)
        self.label = QLabel(self)
        self.label.setWordWrap(True)
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.label)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.hide)
        self.set_theme(theme)

    def set_theme(self, theme):
        c = palette(theme)
        self.setStyleSheet(
            f"AgentBubble {{background:{c['surface']}; border:1px solid {c['border']}; border-radius:14px;}}"
            f" QLabel {{color:{c['text']}; background:transparent; border:none; font-size:12px;}}")

    def show_status(self, anchor, text, *, duration_ms=0):
        message = public_status(text)
        if not message or not anchor.isVisible():
            return
        self.label.setText(message)
        self.adjustSize()
        # The orb can expand toward the upper left. Position the bubble using
        # its stable collapsed position so it stays beside the visible orb.
        rect = anchor.geometry()
        if hasattr(anchor, "anchor"):
            from rivulet.desktop.theme import METRICS
            point = anchor.anchor()
            rect = rect.translated(point.x() - rect.x(), point.y() - rect.y())
            rect.setSize(QSize(METRICS.ambient_orb_only, METRICS.ambient_orb_only))
        screen = QApplication.screenAt(rect.center()) or QApplication.primaryScreen()
        if screen is None:
            return
        area = screen.availableGeometry()
        x = min(max(rect.right() - self.width() + 1, area.left()), area.right() - self.width() + 1)
        y = max(area.top(), rect.top() - self.height() - 8)
        self.move(QPoint(x, y))
        self.show()
        if os.name == "nt":
            # Best effort on supported Windows versions. Never change capture
            # policy for other windows.
            try:
                import ctypes
                from ctypes import wintypes
                affinity = ctypes.windll.user32.SetWindowDisplayAffinity
                affinity.argtypes = [wintypes.HWND, wintypes.DWORD]
                affinity.restype = wintypes.BOOL
                affinity(wintypes.HWND(int(self.winId())), 0x11)
            except (AttributeError, OSError):
                pass
        self.timer.stop()
        if duration_ms > 0:
            self.timer.start(duration_ms)
