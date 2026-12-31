from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QToolButton

from rivulet.core import LLMResponse
from rivulet.desktop.chat import ChatService, ChatStore
from rivulet.desktop.theme import build_qss
from rivulet.desktop.windows.chat_window import ChatWindow


def test_user_bubble_is_compact_and_assistant_uses_reading_width(tmp_path):
    from PySide6.QtWidgets import QFrame
    app = QApplication.instance() or QApplication([])
    window = ChatWindow(ChatStore(tmp_path / "bubbles.sqlite3"))
    window.resize(1100, 760)
    window.show()
    app.processEvents()
    window._append_message("user", "短消息")
    window._append_message("assistant", "较长的回复" * 30)
    window._append_message("stream", "正在回复")
    window._fit_message_bubbles()
    app.processEvents()
    user = window.findChild(QFrame, "UserBubble")
    replies = window.findChildren(QFrame, "AssistantBubble")
    assert user is not None and len(replies) == 2
    assert all(b.width() > user.width() for b in replies)
    assert replies[0].width() == replies[1].width()
    assert "QFrame#UserBubble" in window.styleSheet()
    assert "QFrame#AssistantBubble" in window.styleSheet()
    window._exiting = True
    window.close()


def test_window_chrome_version_and_model_settings_layout(tmp_path):
    from rivulet import __version__
    from rivulet.desktop.windows.model_settings import ModelSettingsDialog
    from rivulet.desktop.windows.window_chrome import default_chrome_controller
    from PySide6.QtWidgets import QScrollArea
    app = QApplication.instance() or QApplication([])
    window = ChatWindow(ChatStore(tmp_path / 'chat.sqlite3'), theme='light')
    window.show()
    app.processEvents()
    label = window.findChild(QLabel, 'ChromeVersionLabel')
    assert label is not None and label.text() == f'v{__version__}'
    dialog = ModelSettingsDialog(window)
    default_chrome_controller().apply(dialog, 'light', 'dialog')
    dialog.show()
    app.processEvents()
    scroll = dialog.findChild(QScrollArea, 'ModelFormScroll')
    assert scroll is not None and not dialog._headers.isVisible()
    assert dialog._mode.isHidden() and dialog._alias.isHidden()
    assert dialog._mode.currentData() == "default"
    assert not dialog._headers.isVisible()
    assert scroll.viewport().height() >= 240
    # The larger dialog can fit the form, or scroll when the screen is smaller.
    assert (scroll.verticalScrollBar().maximum() > 0 or
            scroll.widget().height() <= scroll.viewport().height())
    dialog.close()
    window._exiting = True
    window.close()


def _drain(app, service, timeout=3):
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.processEvents()
        if service.drained():
            app.processEvents()
            return
        time.sleep(0.005)
    raise AssertionError("chat worker did not drain")


def test_window_send_switch_drafts_theme_and_hide(tmp_path):
    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(build_qss("dark"))
    store = ChatStore(tmp_path / "chat.sqlite3")

    class Fake:
        def stream(self, messages, on_token=None, interrupt_event=None):
            on_token("回答")
            return LLMResponse(content="回答", stop_reason="stop")

    service = ChatService(store, client_factory=lambda _: Fake())
    window = ChatWindow(store, service=service)
    window.show()
    app.processEvents()
    from rivulet.desktop.orb import FluidOrbWidget
    assert window.findChild(QLabel, "ChatWelcomeTitle").text() == "开始新对话"
    assert not any(button.text() == "复制" for button in window.findChildren(QPushButton))
    assert isinstance(window._brand_orb, FluidOrbWidget)
    assert window._brand_orb.state() == "idle"
    assert "QComboBox::drop-down" in window.styleSheet()
    assert "border: 0; background: transparent;" in window.styleSheet()
    assert [button.text() for button in window.findChildren(QPushButton)
            if button.objectName() == "ChatMore"] == ["⋯"]
    window._input.setPlainText("第一问")
    window._send_message()
    _drain(app, service)
    cid = window._conversation_id
    assert store.history(cid) == [("user", "第一问"), ("assistant", "回答")]
    from PySide6.QtTest import QTest
    QTest.qWait(50)
    assert any(button.isVisibleTo(window) for button in window.findChildren(QToolButton, "ChatActionRetry"))
    window._input.setPlainText("此对话草稿")
    other = store.create_project("其他")
    window._load_projects(other)
    window._input.setPlainText("另一个项目草稿")
    window._load_projects("default")
    window._load_conversations(cid)
    assert window._input.toPlainText() == "此对话草稿"
    window.set_theme("light")
    assert window._theme == "light"
    window.close()
    assert not window.isVisible()


def test_missing_credentials_keep_draft_and_do_not_create_conversation(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    store = ChatStore(tmp_path / "chat.sqlite3")
    service = ChatService(store, client_factory=lambda _: None)
    monkeypatch.setattr(service, "validate_model", lambda _: (_ for _ in ()).throw(ValueError("no key")))
    window = ChatWindow(store, service=service)
    window._input.setPlainText("保留草稿")
    window._send_message()
    app.processEvents()
    assert window._input.toPlainText() == "保留草稿"
    assert store.conversations("default") == []
    window._exiting = True
    window.close()


def test_window_retry_regenerate_search_and_same_name_project_move(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    store = ChatStore(tmp_path / "chat.sqlite3")
    calls = []

    class Fake:
        def stream(self, messages, on_token=None, interrupt_event=None):
            calls.append(messages)
            if len(calls) == 1:
                return LLMResponse(error="timeout", stop_reason="error")
            return LLMResponse(content=f"回答{len(calls)}", stop_reason="stop")

    service = ChatService(store, client_factory=lambda _: Fake())
    window = ChatWindow(store, service=service)
    window.show()
    window._input.setPlainText("中文搜索词")
    window._send_message()
    _drain(app, service)
    cid = window._conversation_id
    uid = store.last_user_message_id(cid)
    from PySide6.QtTest import QTest
    QTest.qWait(50)
    assert any(button.toolTip() == "重试回复" and button.isVisibleTo(window)
               for button in window.findChildren(QToolButton, "ChatActionRetry"))
    window._repeat(False)
    _drain(app, service)
    assert store.last_user_message_id(cid) == uid
    assert store.history(cid)[-1] == ("assistant", "回答2")
    window._repeat(True)
    _drain(app, service)
    assert store.history(cid)[-1] == ("assistant", "回答3")
    assert calls[1] == calls[0]
    window._search.setText("搜索词")
    assert window._conversations.count() == 1
    window._search.clear()
    project_a = store.create_project("同名")
    project_b = store.create_project("同名")
    window._load_projects()
    window._load_conversations(cid)
    monkeypatch.setattr("rivulet.desktop.windows.chat_window.choose",
                        lambda *args: ("同名  (2)", True))
    # The labels bind to project IDs, even when visible names are identical.
    window._move_conversation()
    assert store.conversation(cid)[1] == project_b
    window._exiting = True
    window.close()


def test_ime_enter_does_not_send_preedit_text(tmp_path):
    from PySide6.QtGui import QInputMethodEvent
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    app = QApplication.instance() or QApplication([])
    store = ChatStore(tmp_path / "chat.sqlite3")
    service = ChatService(store, client_factory=lambda _: None)
    window = ChatWindow(store, service=service)
    window.show()
    window._input.setFocus()
    window._input.setPlainText("hello")
    app.sendEvent(window._input, QInputMethodEvent("拼音", []))
    QTest.keyClick(window._input, Qt.Key.Key_Return)
    assert store.conversations("default") == []
    window._exiting = True
    window.close()


def test_history_reading_does_not_jump_to_bottom(tmp_path):
    app = QApplication.instance() or QApplication([])
    store = ChatStore(tmp_path / "chat.sqlite3")
    cid = store.create_conversation("default", "default/fake")
    for index in range(60):
        store.add_message(cid, "user", f"history {index} " + "long " * 30)
    window = ChatWindow(store, service=ChatService(store, client_factory=lambda _: None))
    window.resize(700, 530)
    window.show()
    window._load_conversations(cid)
    for _ in range(10):
        app.processEvents()
    bar = window._scroll.verticalScrollBar()
    assert bar.maximum() > 100
    bar.setValue(0)
    window.set_theme("light")
    app.processEvents()
    assert bar.value() == 0
    window._exiting = True
    window.close()
