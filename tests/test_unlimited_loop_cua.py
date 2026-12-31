import threading
from types import SimpleNamespace

from rivulet.core import AgentLoop, LLMResponse, ToolCallPayload, TurnBudget
from rivulet.desktop.chat_computer import ChatComputer
from rivulet.integrations.hybrid.service import SharedCuaService
from rivulet.vision.background_win32 import BackgroundError


class ManyTurns:
    def __init__(self, count):
        self.count = count
        self.calls = 0

    def chat(self, messages, tools=None):
        self.calls += 1
        if self.calls <= self.count:
            return LLMResponse(tool_calls=[ToolCallPayload(str(self.calls), "probe", "{}")])
        return LLMResponse(content="finished", stop_reason="stop")


def test_default_loop_continues_past_old_limits():
    llm = ManyTurns(35)
    result = AgentLoop(llm, tool_dispatch=lambda name, args: "ok").run(
        [{"role": "user", "content": "test"}], stream=False)
    assert result.content == "finished"
    assert result.turns_used == 36
    assert not result.error


def test_explicit_budget_and_cancellation_remain_available():
    budget = TurnBudget(2)
    assert budget.consume() and budget.consume() and not budget.consume()
    assert TurnBudget().remaining is None
    cancelled = threading.Event()
    cancelled.set()
    llm = ManyTurns(35)
    result = AgentLoop(llm, interrupt_event=cancelled).run([])
    assert result.stop_reason == "interrupted"
    assert llm.calls == 0
    limited = AgentLoop(ManyTurns(5), max_turns=2,
                        tool_dispatch=lambda name, args: "ok").run([], stream=False)
    assert "Exceeded max_turns (2)" in limited.error


def test_chat_computer_forwards_task_owned_client():
    seen = {}
    runtime = SimpleNamespace(next_task_id=lambda: "test", subscribe=lambda fn: lambda: None)
    def submit(draft, **kwargs):
        seen.update(kwargs)
        return None
    computer = ChatComputer(SimpleNamespace(runtime=runtime, submit=submit))
    client = object()
    computer.run("goal", threading.Event(), model_client=client)
    assert seen["model_client"] is client
    assert seen["task_id"] == "test"


def test_observation_timeout_preserves_code_and_cancellation():
    service = SharedCuaService.__new__(SharedCuaService)
    service._scope_cancelled = lambda scope: False
    service._fresh_window = lambda scope: {}
    service._decide = lambda *a, **k: SimpleNamespace(unsupported=False, route="uia", reason_code="OK")
    service._scope_key = lambda scope: "scope"
    def fail(*a, **k):
        raise BackgroundError("TIMEOUT", "Window helper did not finish")
    service.observation = SimpleNamespace(observe=fail)
    receipt = service.observe(object())
    assert receipt.code == "TIMEOUT"
    assert receipt.status == "FAILED"
    assert receipt.details["stage"] == "window_observation"
    def cancel(*a, **k):
        raise BackgroundError("CANCELLED", "cancelled")
    service.observation = SimpleNamespace(observe=cancel)
    assert service.observe(object()).status == "CANCELLED"

def test_chat_service_passes_selected_client_to_core(tmp_path):
    import json
    from rivulet.desktop.chat import ChatService, ChatStore

    class Model:
        def __init__(self):
            self.client = self
            self.calls = 0

        def chat_stream(self, messages, tools=None, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return LLMResponse(tool_calls=[ToolCallPayload(
                    "call", "computer_task", json.dumps({"goal": "打开浏览器"}))])
            return LLMResponse(content="已完成", stop_reason="stop")

    class Runtime:
        def next_task_id(self):
            return "task"

        def subscribe(self, callback):
            self.callback = callback
            return lambda: None

    class Controller:
        runtime = Runtime()
        def submit(self, draft, **kwargs):
            self.client = kwargs["model_client"]
            self.runtime.callback({"type": "task.done", "data": {
                "task_id": "task", "status": "done", "summary": "已完成"}})
            return "task"

    model, controller = Model(), Controller()
    store = ChatStore(tmp_path / "chat.sqlite3")
    cid = store.create_conversation("default", "test")
    service = ChatService(store, client_factory=lambda _: model, computer=ChatComputer(controller))
    assert service.reply(cid, "打开浏览器", "test") == "已完成"
    assert controller.client is model


def test_incomplete_tree_cannot_claim_unique_target():
    service = SharedCuaService.__new__(SharedCuaService)
    service.observe = lambda *a, **k: SimpleNamespace(
        status="VERIFIED", route="uia", mode="semantic", capability="uia",
        token="token", frame=None, elapsed_ms=1,
        observation={"uia_complete": False, "ui_elements": [{"name": "Button"}]})
    receipt = service.find(object(), {"name": "Button"})
    assert receipt.status == "UNKNOWN"
    assert receipt.reason_code == "UIA_INCOMPLETE"
