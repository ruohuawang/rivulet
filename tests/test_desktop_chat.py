from __future__ import annotations

from rivulet.core import LLMResponse
from rivulet.desktop.chat import ChatService, ChatStore, available_models, model_config


def test_projects_and_multiturn_conversation_survive_reopen(tmp_path):
    path = tmp_path / "chat.sqlite3"
    store = ChatStore(path)
    project_id = store.create_project("研究")
    conversation_id = store.create_conversation(project_id, "default/demo")
    requests = []

    class FakeModel:
        def stream(self, messages, on_token=None, interrupt_event=None):
            requests.append(messages)
            answer = f"回复 {len(requests)}"
            if on_token:
                on_token(answer)
            return LLMResponse(content=answer, stop_reason="stop")

    service = ChatService(store, client_factory=lambda model_id: FakeModel())
    assert service.reply(conversation_id, "第一问", "default/demo") == "回复 1"
    assert service.reply(conversation_id, "第二问", "default/demo") == "回复 2"
    assert requests[1] == [
        {"role": "user", "content": "第一问"},
        {"role": "assistant", "content": "回复 1"},
        {"role": "user", "content": "第二问"},
    ]
    reopened = ChatStore(path)
    assert reopened.messages(conversation_id)[-1] == ("assistant", "回复 2")
    assert reopened.conversations(project_id)[0][1] == "第一问"
    reopened.rename_project(project_id, "资料")
    assert (project_id, "资料") in reopened.projects()
    reopened.move_conversation(conversation_id, "default")
    assert reopened.conversations(project_id) == []
    assert reopened.conversations("default")[0][0] == conversation_id


def test_model_selection_uses_configured_alias():
    cfg = {"llm": {"mode": "default", "model": "a", "models": {
        "a": {"model": "first", "base_url": "https://example.com/v1", "api_key": "key"},
        "b": {"model": "second", "base_url": "https://example.com/v1", "api_key": "key"},
    }}}
    assert available_models(cfg) == [("default/a", "first"), ("default/b", "second")]
    assert model_config("default/b", cfg).model == "second"


def test_desktop_submit_contains_backend_error_and_reports_it():
    from unittest.mock import Mock
    from rivulet.desktop.app import DesktopApp
    from rivulet.desktop.models import TaskDraft

    app = DesktopApp()
    app._controller = Mock()
    app._controller.submit.side_effect = RuntimeError("服务未连接")
    app._ambient = Mock()
    app._workbench = Mock()
    app._ipc = Mock()
    pending = []
    app._ipc.submit.side_effect = lambda key, work, callback, **kwargs: (
        pending.append((work, callback)) or True)
    app._on_submit(TaskDraft("hello"), from_workbench=True)
    work, callback = pending.pop()
    try:
        work()
    except RuntimeError as exc:
        callback(None, str(exc), None)
    assert "服务未连接" in app._workbench.set_submit_status.call_args.args[0]

    app._controller.submit.side_effect = None
    app._controller.submit.return_value = "task1234"
    app._on_submit(TaskDraft("hello"), from_workbench=True)
    work, callback = pending.pop()
    callback(work(), None, None)
    assert app._workbench.set_submit_status.call_args.kwargs["accepted"] is True
