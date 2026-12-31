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
