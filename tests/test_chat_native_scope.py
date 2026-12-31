"""Regression coverage for desktop chat's native CUA scope binding."""

from types import SimpleNamespace

import pytest

from rivulet.core import LoopResult
from rivulet.desktop.chat import ChatService, ChatStore
from rivulet.desktop.native_adapter import NativeAdapter


@pytest.mark.parametrize("fail", [False, True])
def test_native_scope_uses_conversation_and_request_ids(tmp_path, monkeypatch, fail):
    monkeypatch.setenv("RIVULET_WORKSPACE", str(tmp_path / "workspace"))
    store = ChatStore(tmp_path / "chat.sqlite3")
    conversation_id = store.create_conversation("default", "default/demo")
    bound, released, loops = [], [], []
    core_service = SimpleNamespace(
        bind_cancel=lambda scope, check: bound.append((scope, check)),
        release_scope=lambda scope: released.append(scope),
    )
    adapter = NativeAdapter(service=core_service)

    class FakeLoop:
        def __init__(self, client, **kwargs):
            loops.append(kwargs)

        def run(self, messages, **kwargs):
            if fail:
                raise RuntimeError("simulated model failure")
            return LoopResult(content="完成", stop_reason="stop")

    monkeypatch.setattr("rivulet.core.AgentLoop", FakeLoop)
    service = ChatService(
        store, client_factory=lambda _: SimpleNamespace(client=object()),
        computer=object(), cua_adapter=adapter,
    )
    if fail:
        with pytest.raises(RuntimeError, match="simulated model failure"):
            service.reply(conversation_id, "打开浏览器", "default/demo")
    else:
        assert service.reply(conversation_id, "打开浏览器", "default/demo") == "完成"

    request = store.requests(conversation_id)[0]
    scope, cancelled = bound[0]
    assert scope.conversation_id == conversation_id
    assert scope.run_id == request["id"]
    assert not cancelled()
    assert released == [scope]
    assert any(tool["function"]["name"] == "cua_windows" for tool in loops[0]["tool_defs"])
    assert request["status"] == ("failed" if fail else "completed")
