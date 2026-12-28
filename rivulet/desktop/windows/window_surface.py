"""Native window surfaces for the desktop chrome and transient menus."""
from __future__ import annotations

import os

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPainterPath, QPalette, QRegion


def uses_opaque_windows() -> bool:
    return os.name == "nt"


def set_surface_color(window, color: str) -> None:
    if uses_opaque_windows():
        palette = window.palette()
        palette.setColor(QPalette.ColorRole.Window, QColor(color))
        window.setPalette(palette)


def configure_surface(window, color: str) -> None:
    """Use an opaque backing store with a native region on Windows.

    Layered translucent HWNDs can composite transparent corner pixels against
    black on some Windows/Qt configurations. An opaque surface avoids that
    alpha path while the native region supplies the window silhouette.
    """
    opaque = uses_opaque_windows()
    window.setWindowFlag(Qt.WindowType.NoDropShadowWindowHint, True)
    window.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, not opaque)
    if opaque:
        window.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, False)
        set_surface_color(window, color)
        window.setAutoFillBackground(True)


def clip_surface(window, rect, radius: int) -> None:
    if not uses_opaque_windows() or radius <= 0:
        if not window.mask().isEmpty():
            window.clearMask()
        return
    if rect.isEmpty():
        return
    path = QPainterPath()
    path.addRoundedRect(QRectF(rect), radius, radius)
    region = QRegion(path.toFillPolygon().toPolygon())
    if not region.isEmpty() and region != window.mask():
        window.setMask(region)
