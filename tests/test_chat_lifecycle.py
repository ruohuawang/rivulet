from __future__ import annotations

import threading

from rivulet.core import LLMResponse
from rivulet.desktop.chat import ChatService, ChatStore


def test_async_cancel_owns_thread_and_does_not_accept_late_success(tmp_path):
    entered = threading.Event()
    release = threading.Event()
    events = []

    class Blocking:
        def stream(self, messages, on_token=None, interrupt_event=None):
            entered.set()
            assert release.wait(3)
            return LLMResponse(content="late", stop_reason="stop")

    store = ChatStore(tmp_path / "chat.sqlite3")
    cid = store.create_conversation("default", "default/fake")
    service = ChatService(store, client_factory=lambda _: Blocking())
    rid = service.start(cid, "hello", "default/fake", on_event=events.append)
    assert entered.wait(3)
    assert service.active.id == rid
    assert not service.begin_shutdown()
    assert not service.drained()
    release.set()
    assert service.wait_drained(3)
    assert store.requests(cid)[0]["status"] == "cancelled"
    assert store.history(cid) == []
    assert any(e["type"] == "accepted" and e["request_id"] == rid for e in events)
    assert any(e["type"] == "cancelled" and e["request_id"] == rid for e in events)


def test_async_stream_events_include_request_identity(tmp_path):
    events = []

    class Fake:
        def stream(self, messages, on_token=None, interrupt_event=None):
            on_token("a")
            on_token("b")
            return LLMResponse(content="ab", stop_reason="stop")

    store = ChatStore(tmp_path / "chat.sqlite3")
    cid = store.create_conversation("default", "default/fake")
    service = ChatService(store, client_factory=lambda _: Fake())
    rid = service.start(cid, "hello", "default/fake", on_event=events.append)
    assert service.wait_drained(3)
    assert [e["type"] for e in events] == ["accepted", "token", "finished"]
    assert events[1]["delta"] == "ab"
    assert all(e["request_id"] == rid and e["conversation_id"] == cid for e in events)


def test_repeated_generate_cancel_leaves_no_worker_threads(tmp_path):
    class Fake:
        def stream(self, messages, on_token=None, interrupt_event=None):
            interrupt_event.set()
            return LLMResponse(content="partial", stop_reason="interrupted")

    store = ChatStore(tmp_path / "chat.sqlite3")
    cid = store.create_conversation("default", "default/fake")
    service = ChatService(store, client_factory=lambda _: Fake())
    for index in range(100):
        service.start(cid, f"message {index}", "default/fake", on_event=lambda event: None)
        assert service.wait_drained(3)
    assert service.active is None
    assert not [thread for thread in threading.enumerate() if thread.name.startswith("rivulet-chat-")]


def test_desktop_exit_waits_for_chat_worker_without_blocking_qt(tmp_path):
    import os
    from unittest.mock import Mock
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from rivulet.desktop.app import DesktopApp

    entered = threading.Event()
    release = threading.Event()

    class Blocking:
        def stream(self, messages, on_token=None, interrupt_event=None):
            entered.set()
            assert release.wait(3)
            return LLMResponse(content="late", stop_reason="stop")

    qt = QApplication.instance() or QApplication([])
    store = ChatStore(tmp_path / "chat.sqlite3")
    cid = store.create_conversation("default", "default/fake")
    service = ChatService(store, client_factory=lambda _: Blocking())
    service.start(cid, "question", "default/fake", on_event=lambda event: None)
    assert entered.wait(3)
    desktop = DesktopApp(state_file=tmp_path / "qt_state.json")
    desktop._qapp = qt
    desktop._chat_service = service
    desktop._chat_window = Mock()
    desktop._lc = Mock()
    desktop.stop()
    assert desktop._chat_stop_timer.isActive()
    desktop._lc.stop.assert_not_called()
    release.set()
    assert service.wait_drained(3)
    desktop._finish_stop_if_drained()
    desktop._lc.stop.assert_called_once()
