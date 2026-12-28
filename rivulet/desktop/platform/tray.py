"""系统托盘（指南第 6/9 页）：常驻入口的最小系统级补充。"""
from __future__ import annotations

from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from rivulet.desktop.icon import PNG_PATH, generate_assets


class TrayIcon(QSystemTrayIcon):
    """托盘图标：打开工作台 / 快捷面板 / 退出。"""

    def __init__(self, parent=None):
        try:
            if not PNG_PATH.exists():
                generate_assets()
            icon = QIcon(str(PNG_PATH)) if PNG_PATH.exists() else QIcon()
        except Exception:
            icon = QIcon()
        super().__init__(icon, parent)
        menu = QMenu()
        self.act_quick = QAction("快捷输入", self)
        self.act_workbench = QAction("打开工作台", self)
        self.act_quit = QAction("退出", self)
        menu.addAction(self.act_quick)
        menu.addAction(self.act_workbench)
        menu.addSeparator()
        menu.addAction(self.act_quit)
        self.setContextMenu(menu)
        self.activated.connect(self._on_activated)

    def _on_activated(self, reason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.act_quick.trigger()
