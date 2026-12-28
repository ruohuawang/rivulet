from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from rivulet.desktop.theme import build_qss
from rivulet.desktop.widgets.command_bar import QuickCommand
from rivulet.desktop.windows.ambient import AmbientWindow


def test_quick_dialogue_has_round_corners():
    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(build_qss("dark"))
    quick = QuickCommand(theme="dark")
    quick.show()
    app.processEvents()
    image = quick.grab().toImage()
    if os.name == "nt":
        # QWidget.grab() renders the backing store without the native region.
        from PySide6.QtCore import QPoint
        assert not quick.mask().contains(QPoint(0, 0))
        assert quick.mask().contains(quick.rect().center())
    else:
        assert image.pixelColor(0, 0).alpha() == 0
    assert image.pixelColor(image.width() // 2, 8).alpha() > 0
    quick.close()


def test_pet_motion_is_faster_and_hover_capsule_stays_translucent():
    app = QApplication.instance() or QApplication([])
    ambient = AmbientWindow(theme="dark", auto_tick=False)
    ambient.show()
    app.processEvents()
    ambient._orb.advance(1.0)
    assert ambient._orb.current_geometry().phase > 1.4
    ambient._snap_to(True)
    ambient._hover_inside = False
    normal = ambient.grab().toImage().pixelColor(ambient.width() // 2, 8)
    ambient._hover_inside = True
    hover = ambient.grab().toImage().pixelColor(ambient.width() // 2, 8)
    assert 0 < normal.alpha() < 255
    assert 0 < hover.alpha() < 255
    assert sum((hover.red(), hover.green(), hover.blue())) > sum(
        (normal.red(), normal.green(), normal.blue()))
    ambient.close()
