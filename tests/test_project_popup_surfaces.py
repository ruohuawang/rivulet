import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from rivulet.desktop.chat import ChatStore
from rivulet.desktop.theme import build_qss
from rivulet.desktop.windows.chat_window import ChatWindow
from rivulet.desktop.windows.model_settings import ModelSettingsDialog
from rivulet.desktop.windows.window_chrome import install_chrome
from rivulet.desktop.windows.ambient import AmbientWindow


def test_selector_popup_uses_exact_button_font(tmp_path):
    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(build_qss("light"))
    window = ChatWindow(ChatStore(tmp_path / "fonts.db"), theme="light")
    window.show()
    app.processEvents()
    for selector in (window._projects, window._model):
        selector.addItem("字体检查")
        selector.showPopup()
        app.processEvents()
        items = selector._popup_list
        assert items.font() == selector.font()
        for index in range(items.count()):
            assert items.item(index).font() == selector.font()
        assert items.fontMetrics().height() == selector.fontMetrics().height()
        selector.hidePopup()
    window._exiting = True
    window.close()


def test_created_project_is_visible_and_selectable_in_chrome(tmp_path, monkeypatch):
    from rivulet.desktop.windows import chat_window

    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(build_qss("light"))
    window = ChatWindow(ChatStore(tmp_path / "chat.db"), theme="light")
    install_chrome(window, "ide", "light")
    window.resize(1000, 680)
    window.show()
    app.processEvents()
    monkeypatch.setattr(chat_window, "get_text", lambda *a, **kw: ("新项目", True))
    window._create_project()
    assert window._projects.currentText() == "新项目"
    window._projects.showPopup()
    app.processEvents()
    popup = window._projects._surface_popup
    items = window._projects._popup_list
    assert popup.parentWidget() is window
    assert items.count() == 2
    assert items.item(1).text() == "新项目"
    QTest.mouseClick(items.viewport(), Qt.MouseButton.LeftButton,
                     pos=items.visualItemRect(items.item(0)).center())
    app.processEvents()
    assert window._projects.currentText() == "默认项目"
    assert not popup.isVisible()
    window._projects.showPopup()
    QTest.keyClick(items, Qt.Key.Key_Down)
    QTest.keyClick(items, Qt.Key.Key_Return)
    assert window._projects.currentText() == "新项目"
    window._exiting = True
    window.close()


def test_model_form_and_floating_surfaces_have_clipped_edges(tmp_path):
    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(build_qss("light"))
    dialog = ModelSettingsDialog()
    install_chrome(dialog, "dialog", "light")
    dialog.show()
    app.processEvents()
    assert dialog._alias.isHidden() and dialog._mode.isHidden()
    assert not dialog._headers.isVisible()
    assert dialog.mask().isEmpty() is (os.name != "nt")
    assert dialog.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground) is (os.name != "nt")
    from PySide6.QtCore import QPoint
    if os.name == "nt":
        assert not dialog.mask().contains(QPoint(0, 0))
        assert dialog.mask().contains(dialog.rect().center())
    else:
        assert dialog.grab().toImage().pixelColor(0, 0).alpha() == 0
    dialog.close()
    ambient = AmbientWindow(theme="light", auto_tick=False, state_file=tmp_path / "ambient.json")
    ambient.show()
    ambient.setFocus()
    app.processEvents()
    assert ambient.grab().toImage().pixelColor(0, 0).alpha() == 0
    ambient._quick.show()
    app.processEvents()
    if os.name == "nt":
        assert not ambient._quick.mask().contains(QPoint(0, 0))
        assert ambient._quick.mask().contains(ambient._quick.rect().center())
    else:
        assert ambient._quick.grab().toImage().pixelColor(0, 0).alpha() == 0
    ambient.close()


def test_new_model_generates_internal_key_without_alias_field(tmp_path, monkeypatch):
    from rivulet.desktop.windows import model_settings
    from rivulet.conf import read_cfg_file

    app = QApplication.instance() or QApplication([])
    path = tmp_path / "models.yaml"
    path.write_text("llm:\n  models: {}\n", encoding="utf-8")
    monkeypatch.setattr(model_settings, "config_source", lambda: (str(path), "file"))
    monkeypatch.setattr(model_settings, "env_overrides", lambda: {})
    dialog = ModelSettingsDialog()
    dialog._name.setText("example/model")
    dialog._endpoint.setText("https://api.example.test/v1")
    dialog._key.setText("test-key")
    dialog._save()
    assert dialog.result() == dialog.DialogCode.Accepted
    models = read_cfg_file(path)["llm"]["models"]
    assert models["example-model"]["model"] == "example/model"
    dialog.close()
    app.processEvents()
