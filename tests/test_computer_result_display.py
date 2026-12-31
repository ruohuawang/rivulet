import os
import sqlite3

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from rivulet.desktop.chat import ChatService, ChatStore


def test_computer_result_is_independent_and_survives_archive(tmp_path):
    store = ChatStore(tmp_path / "chat.sqlite3")
    cid = store.create_conversation("default", "default/demo")

    class Computer:
        def run(self, goal, cancel, progress):
            return '{"status":"incomplete","summary":"浏览器未打开"}'

    service = ChatService(store, computer=Computer())
    try:
        service.reply(cid, "/cua 打开浏览器", "default/demo")
    except RuntimeError:
        pass
    request = store.requests(cid)[0]
    assert request["computer_status"] == "incomplete"
    assert request["computer_reason"] == "浏览器未打开"
    assert ChatStore(store.path).requests(cid)[0]["computer_status"] == "incomplete"
    with store._write() as db:
        archive = store._save_archive(db, cid, "test")
    revision = store.archive_revision(cid)
    store.restore_archive("default", cid, archive, expected_revision=revision)
    assert store.requests(cid)[0]["computer_reason"] == "浏览器未打开"


def test_computer_result_schema_upgrade(tmp_path):
    path = tmp_path / "chat.sqlite3"
    ChatStore(path)
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE chat_computer_results")
        db.execute("PRAGMA user_version=7")
    store = ChatStore(path)
    with store._read() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == ChatStore.SCHEMA_VERSION
        assert db.execute("SELECT count(*) FROM chat_computer_results").fetchone()[0] == 0


def test_settings_and_result_widgets(tmp_path):
    import pytest
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication, QLabel
    from rivulet.desktop.windows.settings import SettingsWindow
    from rivulet.desktop.windows.chat_window import ChatWindow
    app = QApplication.instance() or QApplication([])
    settings = SettingsWindow(theme="light")
    settings.set_cua_preferences({"max_steps": 20, "blocked_combos": ["win+r"]})
    assert "win+r" in settings._blocked_summary.text()
    settings.set_emergency_hotkey_status("registration_failed")
    assert "注册失败" in settings._emergency_status.text()
    store = ChatStore(tmp_path / "ui.sqlite3")
    window = ChatWindow(store, theme="light")
    window._append_message("assistant", "对话结束", usage_request={
        "computer_status": "incomplete", "computer_reason": "浏览器未打开"})
    labels = window.findChildren(QLabel, "ComputerTaskStatus")
    assert labels and "未完成" in labels[-1].text() and "浏览器未打开" in labels[-1].text()
    window.close()
    settings.close()
    app.processEvents()


def test_unicode_typing_uses_clipboard_backend(monkeypatch):
    from types import SimpleNamespace
    from rivulet.vision import act
    copied = []
    keys = []
    monkeypatch.setattr(act, "_import_pyautogui", lambda: SimpleNamespace())
    monkeypatch.setattr(act, "_clipboard_backend", lambda: SimpleNamespace(copy=copied.append))
    monkeypatch.setattr(act, "press_key", lambda key: keys.append(key) or '{"ok":true}')
    assert '"ok": true' in act.type_text("浏览器")
    assert copied == ["浏览器"] and keys == ["ctrl+v"]
