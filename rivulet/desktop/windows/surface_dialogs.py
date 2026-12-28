"""Shared, keyboard-accessible dialogs for Rivulet's desktop surfaces."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QPushButton, QVBoxLayout,
)

from rivulet.desktop.theme import palette


class SurfaceDialog(QDialog):
    def __init__(self, parent, title: str, message: str = ""):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        from rivulet.desktop.windows.window_chrome import _default_controller
        theme = getattr(parent, "_theme", None) or _default_controller().current_theme()
        self._theme = theme if theme in ("light", "dark") else "light"
        c = palette(self._theme)
        self.setMinimumWidth(400)
        self.resize(440, 170)
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(22, 18, 22, 20)
        self.body.setSpacing(14)
        if message:
            label = QLabel(message, self)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.body.addWidget(label)
        self.actions = QHBoxLayout()
        self.actions.setSpacing(8)
        self.actions.addStretch(1)
        self._colors = c
        self.setStyleSheet(f'''
            QDialog {{ background: {c['surface']}; color: {c['text']}; }}
            QLabel {{ background: transparent; color: {c['text']}; }}
            QLabel#SurfaceHeading {{ font-size: 18px; font-weight: 600; }}
            QLineEdit, QListWidget {{ background: {c['surface_secondary']}; color: {c['text']};
                border: 1px solid {c['decorative_border']}; border-radius: 11px; padding: 8px; }}
            QLineEdit:focus, QListWidget:focus {{ border-color: {c['focus_ring']}; }}
            QListWidget::item {{ padding: 8px; border-radius: 7px; }}
            QListWidget::item:selected {{ background: {c['surface_hover']}; color: {c['text']}; }}
            QPushButton {{ background: {c['surface_secondary']}; color: {c['text']};
                border: 1px solid {c['decorative_border']}; border-radius: 11px;
                padding: 8px 16px; min-width: 64px; }}
            QPushButton:hover {{ background: {c['surface_hover']}; }}
            QPushButton:focus {{ border-color: {c['focus_ring']}; }}
            QPushButton#SurfacePrimary {{ background: {c['accent_fill']}; color: {c['on_accent']}; }}
            QPushButton#SurfaceDanger {{ color: {c['danger']}; }}
        ''')

    def finish(self, action: str, *, destructive=False, cancel=True, safe_default=False):
        if cancel:
            cancel_button = QPushButton("取消", self)
            cancel_button.clicked.connect(self.reject)
            self.actions.addWidget(cancel_button)
            if destructive or safe_default:
                cancel_button.setDefault(True)
                cancel_button.setFocus()
        accept = QPushButton(action, self)
        accept.setObjectName("SurfaceDanger" if destructive else "SurfacePrimary")
        accept.clicked.connect(self.accept)
        self.actions.addWidget(accept)
        if not destructive and not safe_default:
            accept.setDefault(True)
        self.body.addLayout(self.actions)
        from rivulet.desktop.windows.window_chrome import install_chrome
        install_chrome(self, "dialog", self._theme)


def confirm(parent, title: str, message: str, *, action="确认", destructive=False) -> bool:
    dialog = SurfaceDialog(parent, title, message)
    dialog.finish(action, destructive=destructive, safe_default=True)
    return dialog.exec() == QDialog.DialogCode.Accepted


def warning(parent, title: str, message: str):
    dialog = SurfaceDialog(parent, title, message)
    dialog.finish("知道了", cancel=False)
    dialog.exec()


def get_text(parent, title: str, label: str, *, text="") -> tuple[str, bool]:
    dialog = SurfaceDialog(parent, title, label)
    field = QLineEdit(text, dialog)
    field.setAccessibleName(label)
    dialog.body.addWidget(field)
    dialog.finish("保存")
    field.selectAll()
    field.setFocus()
    ok = dialog.exec() == QDialog.DialogCode.Accepted
    return field.text(), ok


def choose(parent, title: str, label: str, options: list[str]) -> tuple[str, bool]:
    dialog = SurfaceDialog(parent, title, label)
    items = QListWidget(dialog)
    items.setAccessibleName(label)
    items.addItems(options)
    items.setCurrentRow(0 if options else -1)
    items.setMaximumHeight(200)
    dialog.body.addWidget(items)
    dialog.finish("移动")
    ok = dialog.exec() == QDialog.DialogCode.Accepted
    return items.currentItem().text() if items.currentItem() else "", ok and items.currentItem() is not None
