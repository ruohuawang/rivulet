import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QApplication, QWidget

from rivulet.desktop.widgets.popup_menu import SurfaceMenu
from rivulet.desktop.windows.window_chrome import install_chrome


def assert_native_corners(window):
    mask = window.mask()
    rect = window.rect()
    assert not mask.isEmpty()
    for point in (rect.topLeft(), rect.topRight(), rect.bottomLeft(), rect.bottomRight()):
        assert not mask.contains(point)
    assert mask.contains(rect.center())


def test_windows_dialog_and_menu_clip_all_corners_after_resize():
    app = QApplication.instance() or QApplication([])
    window = QWidget()
    window.resize(440, 260)
    install_chrome(window, "dialog", "light")
    window.show()
    app.processEvents()
    menu = SurfaceMenu(theme="light")
    menu.addAction("项目")
    menu.resize(180, 70)
    menu.show()
    app.processEvents()
    try:
        if os.name == "nt":
            assert not window.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
            assert not menu.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
            assert_native_corners(window)
            assert_native_corners(menu)
            window.resize(520, 320)
            menu.resize(220, 90)
            app.processEvents()
            assert_native_corners(window)
            assert_native_corners(menu)
        menu.set_theme("dark")
    finally:
        menu.close()
        window.close()
