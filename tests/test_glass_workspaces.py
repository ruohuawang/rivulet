import json
import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def test_activity_receipts_survive_restart_without_images(tmp_path):
    from rivulet.desktop.chat import ChatStore
    store = ChatStore(tmp_path / "chat.db")
    cid = store.create_conversation("default", "computer")
    rid, _ = store.begin_request(cid, "整理目录", "computer")
    store.save_activity(rid, [{"kind": "result", "tool": "cua_action", "status": "VERIFIED",
                              "route": "uia", "image": "private image", "arguments": {"text": "secret"}}])
    restored = ChatStore(tmp_path / "chat.db").requests(cid)[0]
    receipt = json.loads(restored["activity_json"])[0]
    assert receipt == {"kind": "result", "tool": "cua_action", "status": "VERIFIED", "route": "uia"}


def test_journal_recent_is_task_scoped(tmp_path):
    from rivulet.kernel.journal import Journal
    from rivulet.kernel.event_bus import make_event
    journal = Journal(tmp_path / "events.db")
    try:
        for task, seq in (("a", 1), ("b", 1), ("a", 2), ("a", 3)):
            journal.append(make_event(task, seq, "task.created"))
        assert [(e.task_id, e.seq) for e in journal.read_recent("a", 2)] == [("a", 2), ("a", 3)]
        assert journal.read_recent("missing") == []
    finally:
        journal.close()


def test_preview_checks_scope_authorization_and_cancellation():
    from rivulet.integrations.hybrid.service import SharedCuaService
    service = SharedCuaService.__new__(SharedCuaService)
    calls = []
    service._scope_cancelled = lambda scope: scope == "cancelled"
    service._fresh_window = lambda scope: {"hwnd": scope}
    service.authorization_for = lambda scope: SimpleNamespace(is_authorized=lambda window: scope == "allowed")
    service.provider = SimpleNamespace(observe=lambda window, **kwargs:
        calls.append((window, kwargs)) or SimpleNamespace(frame=SimpleNamespace(jpeg=b"image")))
    assert service.preview_window("cancelled") == ""
    assert service.preview_window("denied") == ""
    assert calls == []
    assert service.preview_window("allowed") == "aW1hZ2U="
    assert calls[0][0] == {"hwnd": "allowed"}
    assert calls[0][1]["include_uia"] is False


def test_structured_step_editor_preserves_other_fields():
    from PySide6.QtWidgets import QApplication, QPlainTextEdit
    from rivulet.desktop.windows.skill_step_editor import SkillStepEditor
    app = QApplication.instance() or QApplication([])
    document = QPlainTextEdit()
    editor = SkillStepEditor(document)
    document.setPlainText(json.dumps({"steps": [{"action": "type", "target": {"role": "edit"},
                                                 "parameters": {"text": "old"}, "confidence": 0.8}]}))
    editor.name.setText("路径")
    editor._parameter_fields["text"][0].setText("new")
    editor.expectation.setText('{"value_matches": "new"}')
    editor._apply()
    step = json.loads(document.toPlainText())["steps"][0]
    assert step["target"] == {"role": "edit", "name": "路径"}
    assert step["parameters"]["text"] == "new" and step["confidence"] == 0.8
    assert step["expectation"] == {"value_matches": "new"}
    document.setPlainText('{"steps": [null]}')
    assert editor.steps.count() == 0
    editor.close()


def test_workbench_creates_command_and_displays_task_events(monkeypatch):
    from PySide6.QtWidgets import QApplication
    from rivulet.desktop.windows.v3_workbench import V3Workbench
    app = QApplication.instance() or QApplication([])
    window = V3Workbench(theme="light")
    commands = []
    window.commandRequested.connect(commands.append)
    monkeypatch.setattr("rivulet.desktop.windows.surface_dialogs.get_text", lambda *args: ("整理目录", True))
    window._create_task()
    assert commands[0]["type"] == "task.create"
    assert commands[0]["payload"]["goal"] == "整理目录"
    window.set_state(tasks=[{"id": "a", "goal": "整理目录", "state": "RUNNING"}],
                     events=[{"task_id": "a", "type": "tool.completed", "timestamp": 1,
                              "payload": {"tool": "<unsafe>"}}])
    assert "<unsafe>" in window._detail_text.toPlainText()
    window.close()
