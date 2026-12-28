import json
import threading

from rivulet.core import LLMResponse, ToolCallPayload
from rivulet.desktop.chat import ChatService, ChatStore
from rivulet.desktop.chat_computer import ChatComputer
from rivulet.effects.cancel import CancelToken
from rivulet.stream.runtime import StreamRuntime


def test_chat_agent_selects_computer_only_when_model_calls_it(tmp_path):
    calls = []

    class Model:
        def __init__(self, use_computer):
            self.client = self
            self.use_computer = use_computer

        def chat_stream(self, messages, tools=None, **kwargs):
            assert tools[0]["function"]["name"] == "computer_task"
            if self.use_computer and messages[-1]["role"] == "user":
                return LLMResponse(tool_calls=[ToolCallPayload(
                    "call1", "computer_task", json.dumps({"goal": "打开浏览器"}) )],
                    stop_reason="tool_calls")
            return LLMResponse(content="完成", stop_reason="stop")

    class Computer:
        def run(self, goal, cancel, progress):
            calls.append(goal)
            return '{"status":"completed"}'

    store = ChatStore(tmp_path / "chat.sqlite3")
    cid = store.create_conversation("default", "model")
    service = ChatService(store, client_factory=lambda _: Model(False), computer=Computer())
    assert service.reply(cid, "你好", "model") == "完成"
    assert not calls
    service.client_factory = lambda _: Model(True)
    assert service.reply(cid, "打开浏览器", "model") == "完成"
    assert calls == ["打开浏览器"]


def test_computer_collects_early_terminal_event():
    class Runtime:
        def next_task_id(self):
            return "abc"

        def subscribe(self, callback):
            self.callback = callback
            return lambda: setattr(self, "closed", True)

    class Controller:
        runtime = Runtime()

        def submit(self, draft, source, task_id):
            assert task_id == "abc"
            assert source == "chat" and draft.text == "打开浏览器"
            self.runtime.callback({"type": "task.done", "data": {
                "task_id": "abc", "status": "completed", "summary": "已打开"}})
            return "abc"

    controller = Controller()
    result = json.loads(ChatComputer(controller).run("打开浏览器", threading.Event()))
    assert result["summary"] == "已打开" and controller.runtime.closed


def test_scoped_cancel_does_not_cancel_other_task():
    runtime = StreamRuntime.__new__(StreamRuntime)
    runtime._state_lock = threading.RLock()
    runtime._cancel_tokens = {"a": CancelToken(), "b": CancelToken()}
    runtime._current = {"id": "a"}
    runtime._cancel = threading.Event()
    runtime._interrupt = threading.Event()
    assert runtime.cancel_task("b")
    assert runtime._cancel_tokens["b"].cancelled
    assert not runtime._cancel.is_set() and not runtime._cancel_tokens["a"].cancelled
    assert runtime.cancel_task("a") and runtime._interrupt.is_set()
    assert not runtime.cancel_task("missing")


def test_desktop_attachment_reaches_computer_only_for_this_request(tmp_path):
    received = []

    class Model:
        def __init__(self):
            self.client = self

        def chat_stream(self, messages, **kwargs):
            if messages[-1]["role"] == "user":
                return LLMResponse(tool_calls=[ToolCallPayload(
                    "c", "computer_task", '{"goal":"读取附件"}')], stop_reason="tool_calls")
            return LLMResponse(content="完成", stop_reason="stop")

    class Computer:
        def run(self, goal, cancel, progress, attachments=()):
            received.extend(attachments)
            return '{"status":"completed"}'

    store = ChatStore(tmp_path / "chat.sqlite3")
    cid = store.create_conversation("default", "model")
    service = ChatService(store, client_factory=lambda _: Model(), computer=Computer())
    service.start(cid, "读取附件", "model", on_event=lambda event: None, attachments=("test-ref",))
    assert service.wait_drained(3)
    assert received == ["test-ref"]
