"""Regression checks for the shared desktop surfaces."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton

from rivulet.desktop.materials import QuietModelSelector
from rivulet.desktop.theme import palette
from rivulet.desktop.windows.chat_window import ChatWindow
from rivulet.desktop.windows.surface_dialogs import SurfaceDialog
from rivulet.desktop.chat import ChatStore


def test_surface_selector_keyboard_and_selection():
    app = QApplication.instance() or QApplication([])
    selector = QuietModelSelector()
    selector.addItems(["First", "Second"])
    selector.set_theme_colors(palette("light"))
    selector.resize(180, 38)
    selector.show()
    selector.showPopup()
    app.processEvents()
    assert selector._surface_popup.isVisible()
    QTest.keyClick(selector._popup_list, Qt.Key.Key_Down)
    QTest.keyClick(selector._popup_list, Qt.Key.Key_Return)
    app.processEvents()
    assert selector.currentIndex() == 1
    assert not selector._surface_popup.isVisible()
    selector.showPopup()
    QTest.keyClick(selector._popup_list, Qt.Key.Key_Escape)
    app.processEvents()
    assert not selector._surface_popup.isVisible()
    selector.close()


def test_selector_popup_matches_control_geometry_and_preserves_full_names():
    app = QApplication.instance() or QApplication([])
    from PySide6.QtWidgets import QWidget, QVBoxLayout
    owner = QWidget()
    owner.resize(600, 400)
    layout = QVBoxLayout(owner)
    layout.addStretch()
    selector = QuietModelSelector()
    full_name = "deepseek-v4.1-flash-1214"
    selector.addItem(full_name)
    selector.set_theme_colors(palette("light"))
    selector.setFixedSize(220, 34)
    layout.addWidget(selector)
    try:
        owner.show()
        app.processEvents()
        selector.showPopup()
        app.processEvents()
        popup = selector._surface_popup
        items = selector._popup_list
        assert popup.width() == selector.width()
        assert popup.height() == selector.height()
        assert items.visualItemRect(items.item(0)).height() == selector.height() - 2
        assert items.item(0).toolTip() == full_name
        assert selector.currentText() == full_name
    finally:
        selector.hidePopup()
        owner.close()


def test_dialog_destructive_default_is_cancel():
    app = QApplication.instance() or QApplication([])
    dialog = SurfaceDialog(None, "Withdraw", "Move later messages to the archive?")
    dialog.finish("Withdraw", destructive=True)
    dialog.show()
    app.processEvents()
    buttons = dialog.findChildren(QPushButton)
    assert next(b for b in buttons if b.text() == "取消").isDefault()
    dialog.close()


def test_composer_status_and_sidebar(tmp_path):
    app = QApplication.instance() or QApplication([])
    window = ChatWindow(ChatStore(tmp_path / "chat.sqlite"), theme="light")
    window.show()
    app.processEvents()
    assert window._status.isHidden()
    assert window._assistant_button.objectName() == window._settings_button.objectName()
    window._status.setText("An error occurred")
    assert not window._status.isHidden()
    window._status.setText("已完成")
    assert window._status.isHidden()
    window.close()
