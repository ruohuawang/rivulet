import json
import os
import sqlite3
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QFrame

from rivulet.desktop.chat import ChatService, ChatStore, direct_cua_goal
from rivulet.desktop.daemon_bridge import DaemonRuntimeProxy
from rivulet.desktop.widgets.command_bar import QuickCommand
from rivulet.desktop.windows.chat_window import ChatWindow
from rivulet.desktop.windows.chrome_shell import CloseButton


def test_daemon_event_delivered_to_each_subscriber():
    proxy = DaemonRuntimeProxy(client=None)
    first, second = [], []
    a, b = first.append, second.append
    event = {"type": "task.done", "data": {"task_id": "one"}}
    assert proxy._project(12, event, a, None)
    assert proxy._project(12, event, b, None)
    assert proxy._project(12, event, b, None)
    assert first == second and len(second) == 1


def test_orphaned_conversations_recovered_without_moving_valid_projects(tmp_path):
    path = tmp_path / "chat.sqlite3"
    store = ChatStore(path)
    project = store.create_project("研究")
    orphan = store.create_conversation("default", "model")
    valid = store.create_conversation(project, "model")
    with sqlite3.connect(path) as db:
        db.execute("UPDATE conversations SET project_id='missing' WHERE id=?", (orphan,))
    reopened = ChatStore(path)
    assert reopened.conversation(orphan)[1] == "default"
    assert reopened.conversation(valid)[1] == project
    assert reopened.projects()[0][0] == "default"


def test_pre_project_database_can_create_new_conversations(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE conversations(id TEXT PRIMARY KEY,title TEXT NOT NULL,
                model_id TEXT NOT NULL,updated REAL NOT NULL);
            INSERT INTO conversations VALUES ('old','Old','model',1);
        """)
    store = ChatStore(path)
    assert store.conversation("old")[1] == "default"
    cid = store.create_conversation("default", "model")
    assert store.conversation(cid)[1:] == ("default", "新对话", "model")


def test_explicit_cua_runs_without_chat_model_and_retries(tmp_path):
    goals = []

    class Computer:
        def run(self, goal, cancel, progress, attachments=()):
            goals.append(goal)
            return json.dumps({"status": "completed", "summary": "Opened"})

    def no_model(_):
        raise AssertionError("explicit CUA must not call the chat model")

    store = ChatStore(tmp_path / "chat.sqlite3")
    cid = store.create_conversation("default", "computer")
    service = ChatService(store, client_factory=no_model, computer=Computer())
    assert direct_cua_goal("/cua 打开浏览器") == "打开浏览器"
    assert direct_cua_goal("解释 CUA") is None
    assert service.reply(cid, "/cua 打开浏览器", "computer") == "Opened"
    assert service.regenerate(cid, store.last_user_message_id(cid), "computer") == "Opened"
    assert goals == ["打开浏览器", "打开浏览器"]


def test_failed_cua_is_not_marked_completed(tmp_path):
    class Computer:
        def run(self, *args, **kwargs):
            return '{"status":"unverified","summary":"无法验证"}'

    store = ChatStore(tmp_path / "chat.sqlite3")
    cid = store.create_conversation("default", "computer")
    service = ChatService(store, computer=Computer())
    import pytest
    with pytest.raises(RuntimeError, match="无法验证"):
        service.reply(cid, "cua 打开浏览器", "computer")
    assert store.requests(cid)[-1]["status"] == "failed"


def test_welcome_is_centered_and_quick_close_uses_chrome_glyph(tmp_path):
    app = QApplication.instance() or QApplication([])
    window = ChatWindow(ChatStore(tmp_path / "chat.sqlite3"), theme="light")
    window.resize(1100, 740)
    window.show()
    app.processEvents()
    panel = next(p for p in window.findChildren(QFrame, "ChatWelcome") if p.isVisible())
    center = panel.mapTo(window._scroll.viewport(), panel.rect().center())
    viewport_center = window._scroll.viewport().rect().center()
    assert abs(center.x() - viewport_center.x()) < 4
    assert abs(center.y() - viewport_center.y()) < 4
    quick = QuickCommand(theme="light")
    assert isinstance(quick._close_button, CloseButton)
    assert quick._close_button.property("chromeButtonRole") == "close"
    quick.close()
    window._exiting = True
    window.close()
