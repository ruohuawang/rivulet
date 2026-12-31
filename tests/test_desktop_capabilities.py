import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QTabWidget
from PySide6.QtTest import QTest
from PySide6.QtCore import Qt

from rivulet.desktop.chat import ChatStore, ChatService
from rivulet.desktop.context import desktop_context
from rivulet.desktop.windows.capabilities import CapabilitiesDialog, RawHistoryDialog
from rivulet.desktop.windows.chat_window import ChatWindow
from rivulet.knowledge import KnowledgeStore


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_context_and_project_directory(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    monkeypatch.setenv("RIVULET_WORKSPACE", str(workspace))
    project = tmp_path / "project"
    project.mkdir()
    (project / "AGENTS.md").write_text("Run pytest before delivery", encoding="utf-8")
    skill = project / ".rivulet" / "skills" / "report-review"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: report-review\ndescription: Review reports\n---\nCheck report totals.",
        encoding="utf-8")
    KnowledgeStore(workspace).put("report", "Use Chinese headings", use_in_context=True)
    store = ChatStore(tmp_path / "chat.sqlite3")
    store.set_project_directory("default", str(project))
    assert store.project_directory("default") == str(project.resolve())
    context = desktop_context("report $report-review", store.project_directory("default"), workspace)
    assert "Run pytest" in context
    assert "Check report totals" in context
    assert "Use Chinese headings" in context
    store.set_project_directory("default", None)
    assert store.project_directory("default") is None


def test_desktop_chat_sends_selected_context(tmp_path, monkeypatch):
    from rivulet.core import LLMResponse
    monkeypatch.setenv("RIVULET_WORKSPACE", str(tmp_path / "workspace"))
    project = tmp_path / "project"
    project.mkdir()
    (project / "AGENTS.md").write_text("Use project test suite", encoding="utf-8")
    store = ChatStore(tmp_path / "chat.sqlite3")
    store.set_project_directory("default", str(project))
    cid = store.create_conversation("default", "default/test")
    captured = []
    class Model:
        def stream(self, messages, **kwargs):
            captured.extend(messages)
            return LLMResponse(content="OK", stop_reason="stop")
    service = ChatService(store, client_factory=lambda _: Model())
    assert service.reply(cid, "检查项目", "default/test") == "OK"
    assert any(m["role"] == "system" and "Use project test suite" in m["content"] for m in captured)


def test_new_chat_menu_and_capabilities(app, tmp_path, monkeypatch):
    monkeypatch.setenv("RIVULET_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setattr("rivulet.desktop.windows.chat_window.available_models", lambda: [])
    store = ChatStore(tmp_path / "chat.sqlite3")
    window = ChatWindow(store, theme="light", service=ChatService(store))
    window.show()
    app.processEvents()
    button = window._conversation_menu_button
    assert button.isEnabled()
    assert all(not action.isEnabled() for action in window._conversation_actions)
    seen = []
    def inspect_menu():
        seen.append(button.menu().isVisible())
        button.menu().close()
    QTimer.singleShot(100, inspect_menu)
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    QTest.qWait(200)
    assert seen == [True]
    dialog = CapabilitiesDialog(store, "default", window)
    tabs = dialog.findChild(QTabWidget)
    assert [tabs.tabText(i) for i in range(tabs.count())] == ["记忆", "知识库", "技能", "电脑控制", "项目约定"]
    assert window._capabilities_button.text() == "能力"
    assert not window._capabilities_button.icon().isNull()
    dialog.close()
    window.close()


def test_raw_history_browser(app, tmp_path):
    record = tmp_path / "request.jsonl"
    record.write_text('{"role":"assistant","content":"你好"}\n', encoding="utf-8")
    dialog = RawHistoryDialog(tmp_path)
    assert dialog.files.count() == 1
    assert dialog.content.isReadOnly()
    assert "你好" in dialog.content.toPlainText()
    dialog.close()
