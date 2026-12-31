"""Shared navigation for the desktop workspaces."""
from PySide6.QtCore import Signal
from PySide6.QtWidgets import QPushButton, QVBoxLayout, QWidget
from rivulet.desktop.theme import palette


DESTINATIONS = (("chat", "对话"), ("tasks", "任务工作台"), ("teach", "Teach 技能库"),
                ("automation", "自动化"), ("knowledge", "知识与记忆"))


class WorkspaceNavigation(QWidget):
    requested = Signal(str)

    def __init__(self, current="chat", parent=None, theme="light"):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self.buttons = {}
        for key, title in DESTINATIONS:
            button = QPushButton(title, self)
            button.setObjectName("WorkspaceNav")
            button.setProperty("selected", key == current)
            button.setCheckable(True)
            button.setChecked(key == current)
            button.clicked.connect(lambda _checked=False, dest=key: self._request(dest))
            self.buttons[key] = button
            layout.addWidget(button)
        self.set_theme(theme)

    def set_theme(self, theme):
        c = palette(theme)
        self.setStyleSheet(f"""
            QPushButton#WorkspaceNav {{ text-align: left; padding: 7px 10px;
                border: 1px solid transparent; border-radius: 9px;
                background: transparent; color: {c['text']}; }}
            QPushButton#WorkspaceNav[selected="true"] {{ background: {c['accent_soft']}; font-weight: 600; }}
            QPushButton#WorkspaceNav:hover {{ background: {c['surface_hover']}; }}
            QPushButton#WorkspaceNav:focus {{ border-color: {c['focus_ring']}; }}
        """)

    def set_current(self, current):
        for key, button in self.buttons.items():
            selected = key == current
            button.setProperty("selected", selected)
            button.setChecked(selected)
            button.style().unpolish(button)
            button.style().polish(button)

    def _request(self, key):
        # Navigation reflects the active window until its owner changes it.
        for name, button in self.buttons.items():
            button.setChecked(button.property("selected"))
        self.requested.emit(key)
