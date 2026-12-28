"""Per-message actions and the persisted context boundary, using a fake model."""
import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QToolButton
from PySide6.QtTest import QTest

from rivulet.core import LLMResponse
from rivulet.desktop.chat import ChatService, ChatStore, available_models
from rivulet.desktop.windows.chat_window import ChatWindow
from tests.test_chat_window_qt import _drain


def test_model_choices_show_provider_id():
    cfg = {"llm": {"models": {"deepseek": {"model": "deepseek-v4.1-flash-1214"}}},
           "llm-inner": {"models": {"local": {"model_name": "local-real-id"}}}}
    assert available_models(cfg) == [("default/deepseek", "deepseek-v4.1-flash-1214"),
                                     ("inner/local", "local-real-id")]


def test_message_actions_archive_tail_and_use_edited_context(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    store = ChatStore(tmp_path / "chat.sqlite3")
    calls = []

    class Fake:
        def stream(self, messages, **kwargs):
            calls.append(messages)
            return LLMResponse(content=f"answer {len(calls)}", stop_reason="stop")

    service = ChatService(store, client_factory=lambda _: Fake())
    window = ChatWindow(store, service=service)
    window.show()
    try:
        window._input.setPlainText("first")
        window._send_message()
        _drain(app, service)
        assert window._conversation_id, window._status.text()
        cid = window._conversation_id
        first = store.last_user_message_id(cid)
        window._input.setPlainText("second")
        window._send_message()
        _drain(app, service)
        QTest.qWait(50)
        for name in ("ChatActionEdit", "ChatActionWithdraw", "ChatActionCopy", "ChatActionRetry"):
            visible = [button for button in window.findChildren(QToolButton, name)
                       if button.isVisibleTo(window)]
            assert len(visible) == 2, (name, window._conversation_id, window._status.text(),
                                      window.isVisible(), len(window.findChildren(QToolButton, name)))
        window.resize(680, 480)
        QTest.qWait(50)
        assert window._scroll.horizontalScrollBar().maximum() == 0
        window.resize(1120, 760)
        QTest.qWait(50)
        monkeypatch.setattr(window, "_confirm_tail_change", lambda _: True)
        edits = [button for button in window.findChildren(QToolButton, "ChatActionEdit")
                 if button.isVisibleTo(window)]
        edits[0].click()
        assert window._input.toPlainText() == "first"
        window._input.setPlainText("edited")
        window._send_message()
        _drain(app, service)
        assert calls[-1] == [{"role": "user", "content": "edited"}]
        assert store.history(cid) == [("user", "edited"), ("assistant", "answer 3")]
        with store._read() as db:
            archive = db.execute("SELECT snapshot FROM chat_archives WHERE conversation_id=?", (cid,)).fetchone()
            assert len(json.loads(archive[0])["messages"]) == 4
        uid = store.last_user_message_id(cid)
        window._withdraw(uid)
        assert store.history(cid) == []
        assert window._input.toPlainText() == "edited"
    finally:
        window._exiting = True
        window.close()


def test_regenerate_earlier_turn_requires_explicit_truncation(tmp_path):
    store = ChatStore(tmp_path / "chat.sqlite3")
    cid = store.create_conversation("default", "default/fake")
    r1, uid = store.begin_request(cid, "one", "default/fake")
    store.finish_request(r1, "completed", "a1")
    r2, _ = store.begin_request(cid, "two", "default/fake")
    store.finish_request(r2, "completed", "a2")
    r3, _ = store.begin_request(cid, "", "default/fake", user_message_id=uid,
                                regenerate=True, truncate_after=True)
    store.finish_request(r3, "completed", "a3")
    assert store.history(cid) == [("user", "one"), ("assistant", "a3")]
    with store._read() as db:
        assert db.execute("SELECT reason FROM chat_archives").fetchone()[0] == "regenerate"
