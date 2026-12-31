"""Compact, replayable projection of native CUA tool receipts for chat."""
from datetime import datetime

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QToolButton, QVBoxLayout, QSizePolicy

from rivulet.desktop.orb import BrandOrbWidget
from rivulet.desktop.theme import palette, panel_gradient


TOOL_LABELS = {
    "cua_windows": "列出窗口", "cua_window_select": "选择并授权窗口",
    "cua_observe": "读取窗口", "cua_find": "定位控件", "cua_action": "执行动作",
    "cua_batch": "批量执行", "cua_verify": "验证结果", "cua_wait": "等待界面变化",
    "cua_browser": "浏览器操作", "cua_route": "检查路由",
}
STATUS_LABELS = {"VERIFIED": "已验证", "FAILED": "失败", "UNKNOWN": "未验证",
                 "BLOCKED": "已阻止", "NOT_EXECUTED": "未执行", "CANCELLED": "已取消"}


def activity_record(event):
    """Keep only display metadata. Window images and tool arguments are excluded."""
    return {key: event.get(key, "") for key in ("kind", "tool", "status", "route")}


class ActivityCard(QFrame):
    def __init__(self, request_id, theme="light", parent=None):
        super().__init__(parent)
        self.request_id = request_id
        self._theme = theme
        self._rows = []
        self._finished = False
        self.setObjectName("ActivityCard")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        c = palette(theme)
        self.setStyleSheet(f"""
            QFrame#ActivityCard {{ background: {panel_gradient(theme, 1)};
                border: 1px solid {c['decorative_border']}; border-radius: 14px; }}
            QLabel {{ background: transparent; border: none; color: {c['text']}; }}
            QLabel#ActivityMeta {{ color: {c['muted']}; font-size: 12px; }}
            QToolButton {{ background: transparent; border: none; color: {c['accent']}; }}
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(5)
        head = QHBoxLayout()
        self.orb = BrandOrbWidget(size=24, theme=theme, parent=self)
        head.addWidget(self.orb)
        self.heading = QLabel("正在执行 / 电脑操作")
        self.heading.setStyleSheet("font-weight: 600;")
        head.addWidget(self.heading, 1)
        self.toggle = QToolButton(self)
        self.toggle.setText("收起")
        self.toggle.clicked.connect(self._toggle)
        head.addWidget(self.toggle)
        layout.addLayout(head)
        self.body = QFrame(self)
        self.body.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(8, 0, 0, 0)
        self.body_layout.setSpacing(4)
        self.body_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        layout.addWidget(self.body)

    def _toggle(self):
        visible = self.body.isHidden()
        self.body.setVisible(visible)
        self.toggle.setText("收起" if visible else "展开")

    def apply_event(self, event):
        kind, tool = event.get("kind"), event.get("tool", "")
        if kind == "finish":
            status = event.get("status", "")
            self._finished = True
            self.heading.setText({"finished": "电脑操作 / 已结束",
                                  "failed": "电脑操作 / 失败",
                                  "cancelled": "电脑操作 / 已取消"}.get(status, "电脑操作"))
            self.orb.setState("error" if status == "failed" else "idle")
            return
        if not tool or not tool.startswith("cua_"):
            return
        label = TOOL_LABELS.get(tool, "技能操作" if "skill" in tool else "示范学习")
        if kind in ("start", "observe"):
            row = QLabel(f"●  {label} · 进行中", self.body)
            row.setObjectName("ActivityMeta")
            row.setWordWrap(True)
            self.body_layout.addWidget(row)
            self._rows.append((tool, row))
            self.orb.setState("acting" if kind == "start" else "observing")
        elif kind == "result":
            status = STATUS_LABELS.get(event.get("status"), event.get("status") or "未知")
            route = event.get("route")
            suffix = f" · {route}" if route and route != "unsupported" else ""
            row = next((r for name, r in reversed(self._rows) if name == tool), None)
            if row:
                row.setText(f"●  {label} · {status}{suffix}")
            else:
                row = QLabel(f"●  {label} · {status}{suffix}", self.body)
                row.setObjectName("ActivityMeta")
                self.body_layout.addWidget(row)
                self._rows.append((tool, row))
