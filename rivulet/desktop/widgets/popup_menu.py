"""Theme-consistent Qt menus without a native rectangular shadow."""
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QMenu

from rivulet.desktop.theme import palette
from rivulet.desktop.windows.window_surface import (
    clip_surface, configure_surface, set_surface_color, uses_opaque_windows,
)


class SurfaceMenu(QMenu):
    def __init__(self, parent=None, *, theme=None):
        super().__init__(parent)
        if theme is None:
            from rivulet.desktop.theme import DEFAULT_THEME
            theme = DEFAULT_THEME
        configure_surface(self, palette(theme)["surface_secondary"])
        self.set_theme(theme)

    def set_theme(self, theme):
        c = palette(theme)
        self._surface_color = c["surface_secondary"]
        set_surface_color(self, self._surface_color)
        self.setStyleSheet(f"""
            QMenu {{ background: {c['surface_secondary']}; color: {c['text']};
                border: 1px solid {c['decorative_border']}; border-radius: 12px;
                padding: 5px; }}
            QMenu::item {{ padding: 7px 20px; border-radius: 7px; }}
            QMenu::item:selected {{ background: {c['surface_hover']}; }}
            QMenu::item:disabled {{ color: {c['muted']}; }}
            QMenu::separator {{ height: 1px; background: {c['decorative_border']};
                margin: 4px 9px; }}
        """)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        clip_surface(self, self.rect(), 12)

    def showEvent(self, event):
        clip_surface(self, self.rect(), 12)
        super().showEvent(event)

    def paintEvent(self, event):
        if uses_opaque_windows():
            painter = QPainter(self)
            painter.fillRect(self.rect(), QColor(self._surface_color))
            painter.end()
        super().paintEvent(event)
