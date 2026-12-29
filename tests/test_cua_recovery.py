from rivulet.desktop.chat_cua_retry import ComputerCallGate
from rivulet.stream.llm import MockStreamLLM
from rivulet.stream.runtime import StreamConfig, StreamRuntime
from tests.offline_guard import make_offline_egress_guard
from tests.test_stream import ScriptedScreen


class RejectKeyExecutor:
    def __init__(self, *, denied=False):
        self.calls = []
        self.denied = denied

    def execute(self, cmd, mapper):
        self.calls.append(cmd.name)
        if cmd.name == "key":
            return {"ok": False, "name": "key", "gui": False,
                    "detail": "按键不允许" if not self.denied else "授权已撤销",
                    "dispatched": False, "recoverable": not self.denied,
                    "denied": self.denied, "grant_denied": self.denied}
        return {"ok": True, "name": cmd.name, "gui": True, "detail": "已执行"}


def run_task(script, executor, goal="测试操作"):
    rt = StreamRuntime(stream_config=StreamConfig(max_steps=8, settle_s=0,
                       save_frames=False, mock=True, reflect=False),
                       llm=MockStreamLLM(script=script, chunk_delay=0),
                       executor=executor, screen_source=ScriptedScreen(),
                       auto_watch=False, egress_guard=make_offline_egress_guard())
    try:
        tid = rt.submit(goal)
        assert rt.wait_for(tid, timeout=10)
        return rt.status()["last_result"]
    finally:
        rt.close()


def test_browser_replans_after_each_input_and_limits_repeated_launches():
    from tests.fakes.desktop import FakeExecutor
    executor = FakeExecutor()
    script = ['key ctrl+esc\nuser 新截图\ntype "Firefox"\nkey enter\n'] * 3
    result = run_task(script, executor, "打开 Firefox 浏览器")
    assert result["status"] == "incomplete"
    assert [r["name"] for r in executor.records] == ["key", "key"]
    assert not result["retry_safe"]


def test_browser_input_does_not_clear_an_unrelated_chat():
    from rivulet.stream.actions import ActionCommand
    from rivulet.stream.browser_launch import browser_focus_error
    snapshot = ((1, "Codex.exe", 1, 1),)
    for key in ("ctrl+a", "backspace", "enter"):
        cmd = ActionCommand("key", {"keys": key}, "key " + key)
        assert browser_focus_error(cmd, "打开 Firefox", snapshot)
    assert not browser_focus_error(cmd, "打开 Firefox", ((2, "firefox.exe", 1, 2),))


def test_chat_keeps_original_goal_and_returns_terminal_answer(tmp_path):
    from rivulet.core import LLMResponse, ToolCallPayload
    from rivulet.desktop.chat import ChatService, ChatStore

    class Model:
        def chat_stream(self, messages, **kwargs):
            assert messages[-1]["role"] == "user"
            return LLMResponse(tool_calls=[ToolCallPayload(
                "1", "computer_task", '{"goal":"打开 Firefox，进入登录页"}')])

    class Computer:
        def run(self, goal, cancel, progress):
            assert goal == "打开 Firefox，进入我的邮箱"
            return {"status": "completed", "stop_reason": "agent_done", "summary": "已进入邮箱"}

    store = ChatStore(tmp_path / "chat.sqlite3")
    cid = store.create_conversation("default", "model")
    model = Model()
    model.client = model
    service = ChatService(store, client_factory=lambda _: model, computer=Computer())
    assert service.reply(cid, "打开 Firefox，进入我的邮箱", "model") == "已进入邮箱"


def test_recoverable_key_reobserves_and_discards_remaining_stream_actions():
    executor = RejectKeyExecutor()
    result = run_task(['key win+r\nclick 100 200\n', 'click 30 40\n',
                       'done "完成"\n'], executor)
    assert result["status"] == "completed"
    assert executor.calls == ["key", "click"]
    assert result["dispatched"] is True


def test_retry_limit_is_safe_only_before_any_dispatch():
    result = run_task(['key win+r\n'] * 3, RejectKeyExecutor())
    assert result["status"] == "incomplete"
    assert result["stop_reason"] == "recoverable_retry_limit"
    assert result["retry_safe"] is True and result["dispatched"] is False
    result = run_task(['click 10 10\n', 'key win+r\n', 'key win+r\n',
                       'key win+r\n'], RejectKeyExecutor())
    assert result["retry_safe"] is False and result["dispatched"] is True


def test_revoked_grant_stops_without_recovery():
    executor = RejectKeyExecutor(denied=True)
    result = run_task(['key win+r\n', 'click 30 40\n'], executor)
    assert result["stop_reason"] == "authorization_denied"
    assert not result["retry_safe"] and executor.calls == ["key"]


def test_chat_gate_retries_once_only_for_identical_safe_terminal_task():
    gate = ComputerCallGate()
    assert gate.may_call("打开浏览器")[0]
    gate.record({"status": "incomplete", "stop_reason": "recoverable_retry_limit",
                 "retry_safe": True, "dispatched": False})
    assert not gate.may_call("打开邮箱")[0]
    assert gate.may_call("打开浏览器")[0]
    gate.record({"status": "incomplete", "stop_reason": "recoverable_retry_limit",
                 "retry_safe": True, "dispatched": False})
    assert not gate.may_call("打开浏览器")[0]


def test_chat_gate_never_replays_unknown_stopped_denied_or_dispatched():
    for result in ({"status": "completed"}, {"status": "stopped"},
                   {"status": "incomplete", "stop_reason": "authorization_denied"},
                   {"status": "error"},
                   {"status": "incomplete", "stop_reason": "recoverable_retry_limit",
                    "retry_safe": True, "dispatched": True}):
        gate = ComputerCallGate()
        assert gate.may_call("打开浏览器")[0]
        gate.record(result)
        assert not gate.may_call("打开浏览器")[0]
    gate = ComputerCallGate()
    assert not gate.may_call("打开浏览器", cancelled=True)[0]


def test_chat_model_retry_is_bounded_and_requires_same_goal(tmp_path):
    import json
    from rivulet.core import LLMResponse, ToolCallPayload
    from rivulet.desktop.chat import ChatService, ChatStore

    class Model:
        def __init__(self):
            self.client = self
            self.turn = 0

        def chat_stream(self, messages, **kwargs):
            self.turn += 1
            if self.turn <= 3:
                return LLMResponse(tool_calls=[ToolCallPayload(
                    str(self.turn), "computer_task", '{"goal":"打开浏览器"}')],
                    stop_reason="tool_calls")
            return LLMResponse(content="已停止重试", stop_reason="stop")

    class Computer:
        def __init__(self):
            self.calls = 0

        def run(self, goal, cancel, progress):
            self.calls += 1
            return json.dumps({"status": "incomplete", "stop_reason": "recoverable_retry_limit",
                               "retry_safe": True, "dispatched": False})

    store = ChatStore(tmp_path / "chat.sqlite3")
    cid = store.create_conversation("default", "model")
    computer = Computer()
    service = ChatService(store, client_factory=lambda _: Model(), computer=computer)
    assert service.reply(cid, "打开浏览器", "model") == "已停止重试"
    assert computer.calls == 2
