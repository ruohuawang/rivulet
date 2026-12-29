import threading
import time

from rivulet.core import LLMResponse
from rivulet.effects.cancel import CancelToken
from rivulet.stream.interruptible import visual_reflect, visual_stream


class BlockedModel:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()

    def stream(self, messages, *, on_token, interrupt_event, max_tokens):
        self.entered.set()
        self.release.wait(3)
        try:
            on_token('click 10 20\n')
            return LLMResponse(content='click 10 20\n')
        finally:
            self.finished.set()


def test_cancel_blocked_request_never_dispatches_late_output():
    model = BlockedModel()
    interrupt = threading.Event()
    token = CancelToken()
    actions = []
    result = []
    caller = threading.Thread(target=lambda: result.append(visual_stream(
        model, [], on_token=actions.append, interrupt_event=interrupt,
        cancel_token=token, timeout_s=2)))
    caller.start()
    assert model.entered.wait(1)
    token.cancel()
    interrupt.set()
    caller.join(1)
    assert not caller.is_alive()
    assert result[0].stop_reason == 'interrupted'
    model.release.set()
    assert model.finished.wait(1)
    assert actions == []


def test_timeout_cancels_pending_admission_and_drops_late_actions():
    model = BlockedModel()
    token = CancelToken()
    actions = []
    start = time.monotonic()
    result = visual_stream(model, [], on_token=actions.append,
                           interrupt_event=threading.Event(), cancel_token=token,
                           timeout_s=.1)
    assert time.monotonic() - start < 1
    assert result.failed and result.stop_reason == 'timeout'
    assert token.cancelled
    model.release.set()
    assert model.finished.wait(1)
    assert actions == []


def test_stream_callbacks_run_in_order_on_caller():
    class Model:
        def stream(self, messages, *, on_token, interrupt_event, max_tokens):
            on_token('one')
            on_token('two')
            return LLMResponse(content='onetwo')

    seen = []
    caller_id = threading.get_ident()
    result = visual_stream(Model(), [], on_token=lambda x: seen.append(
        (x, threading.get_ident())), interrupt_event=threading.Event(),
        cancel_token=CancelToken(), timeout_s=1)
    assert result.content == 'onetwo'
    assert seen == [('one', caller_id), ('two', caller_id)]


def test_blocked_http_headers_return_without_late_dispatch():
    from rivulet.effects.transport import GuardedTransport
    from tests.offline_guard import make_offline_egress_guard

    class Session:
        def __init__(self):
            self.headers = {}
            self.entered = threading.Event()
            self.release = threading.Event()

        def request(self, *args, **kwargs):
            self.entered.set()
            self.release.wait(3)
            class Response:
                status_code = 200
                def close(self):
                    pass
                def iter_lines(self, **kwargs):
                    yield 'data: {"choices":[{"delta":{"content":"click 1 2\\n"}}]}'
            return Response()

    session = Session()
    guard = make_offline_egress_guard()
    transport = GuardedTransport(guard=guard, session=session,
                                 default_endpoint="http://127.0.0.1/v1")
    token = CancelToken()
    class Model:
        def stream(self, messages, *, on_token, **kwargs):
            response, _ = transport.send(task_id="slow-headers", request_id="test",
                                         payload={"messages": messages},
                                         cancel_token=token, stream=True)
            try:
                on_token("click 1 2\n")
                return LLMResponse()
            finally:
                response.close()
    actions = []
    result = visual_stream(Model(), [], on_token=actions.append,
                           interrupt_event=threading.Event(), cancel_token=token,
                           timeout_s=.2)
    assert session.entered.is_set()
    assert result.stop_reason == "timeout"
    assert token.cancelled and not actions
    # The transport remains accountable until the actual HTTP call exits.
    assert token.inflight == 1
    session.release.set()
    deadline = time.monotonic() + 2
    while token.inflight and time.monotonic() < deadline:
        time.sleep(.01)
    assert token.inflight == 0
    assert not actions


def test_reflection_wait_is_bounded():
    release = threading.Event()
    class Model:
        def reflect(self, messages):
            release.wait(2)
            return LLMResponse(content='{}')
    token = CancelToken()
    try:
        result = visual_reflect(Model(), [], interrupt_event=threading.Event(),
                                cancel_token=token, timeout_s=.1)
        assert result.stop_reason == 'timeout' and token.cancelled
    finally:
        release.set()


def test_stalled_stream_after_output_is_bounded():
    release = threading.Event()
    class Model:
        def stream(self, messages, *, on_token, **kwargs):
            on_token('say "working"\n')
            release.wait(2)
            return LLMResponse()
    seen = []
    try:
        result = visual_stream(Model(), [], on_token=seen.append,
                               interrupt_event=threading.Event(),
                               cancel_token=CancelToken(), timeout_s=.1)
        assert seen == ['say "working"\n']
        assert result.stop_reason == 'timeout' and '后续输出' in result.error
    finally:
        release.set()
