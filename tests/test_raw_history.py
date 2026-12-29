import json
from rivulet.core import AgentLoop, LLMConfig, LLMResponse, ToolCallPayload
from rivulet.raw_history import conversation_trace, raw_event, raw_history_dir, trace_stream_execution
from tests.offline_guard import ensure_session_guard


class Response:
    status_code = 200
    def __init__(self, stream):
        self.stream = stream
    def json(self):
        return {"choices": [{"message": {"content": "answer", "reasoning_content": "provider reasoning"},
                             "finish_reason": "stop"}], "usage": {"total_tokens": 12}}
    def iter_lines(self, decode_unicode=False):
        yield 'data: {"choices":[{"delta":{"reasoning_content":"reason"}}]}'
        yield 'data: {"choices":[{"delta":{"content":"answer"},"finish_reason":"stop"}]}'
        yield 'data: {"choices":[],"usage":{"total_tokens":12}}'
        yield 'data: [DONE]'
    def close(self):
        pass


class Transport:
    def send(self, **kwargs):
        assert kwargs['headers'].get('Authorization') == 'Bearer test-secret'
        return Response(kwargs['stream']), {}


def test_raw_history_captures_provider_and_tools_without_headers(tmp_path, monkeypatch):
    monkeypatch.setenv('RIVULET_WORKSPACE', str(tmp_path))
    cfg = LLMConfig(model='test', base_url='https://example.test/v1', api_key='test-secret')
    # The real constructor is used exclusively with an in-memory transport.
    # The suite's process-wide socket guard remains active.
    client = ensure_session_guard()._orig_llm_client(cfg, guarded_transport=Transport())
    with conversation_trace('request-1', 'conversation-1'):
        first = client.chat([{'role': 'user', 'content': 'question'}])
        streamed = client.chat_stream([{'role': 'user', 'content': 'follow-up'}])
        raw_event('tool_call', name='example', arguments='{}')
        raw_event('tool_result', result='output')
    assert first.reasoning == 'provider reasoning'
    assert streamed.reasoning == 'reason'
    file = raw_history_dir() / 'request-1.jsonl'
    raw = file.read_text(encoding='utf-8')
    events = [json.loads(line) for line in raw.splitlines()]
    assert 'test-secret' not in raw
    assert events[0]['event'] == 'request_start'
    assert events[-1]['event'] == 'request_end'
    assert any(e['event'] == 'model_response' and 'provider reasoning' in str(e) for e in events)
    assert any(e['event'] == 'model_stream_line' and 'reasoning_content' in str(e) for e in events)
    assert any(e['event'] == 'tool_result' and e['result'] == 'output' for e in events)
    ids = {e['model_call_id'] for e in events if e['event'] == 'model_request'}
    assert len(ids) == 2
    timeline = (file.parent.parent / "timing" / file.name).read_text(encoding="utf-8")
    assert "test-secret" not in timeline and "provider reasoning" not in timeline
    times = [json.loads(line) for line in timeline.splitlines()]
    assert any(r["phase"] == "首个正文片段" and r["duration_ms"] >= 0 for r in times)


def test_agent_loop_records_actual_parallel_tool_dispatch(tmp_path, monkeypatch):
    monkeypatch.setenv('RIVULET_WORKSPACE', str(tmp_path))
    class FakeModel:
        calls = 0
        def chat(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return LLMResponse(tool_calls=[ToolCallPayload('a', 'echo', '{"n":1}'),
                                               ToolCallPayload('b', 'echo', '{"n":2}')],
                                   stop_reason='tool_calls')
            return LLMResponse(content='finished', stop_reason='stop')
    with conversation_trace('agent-tools'):
        result = AgentLoop(FakeModel(), tool_dispatch=lambda name, args: str(args['n'])).run(
            [{'role': 'user', 'content': 'run'}], stream=False)
    assert result.content == 'finished'
    events = [json.loads(line) for line in (raw_history_dir() / 'agent-tools.jsonl').read_text().splitlines()]
    assert {e['tool_call_id'] for e in events if e['event'] == 'tool_call'} == {'a', 'b'}
    assert {e['result'] for e in events if e['event'] == 'tool_result'} == {'1', '2'}


def test_trace_ends_on_exception(tmp_path, monkeypatch):
    monkeypatch.setenv('RIVULET_WORKSPACE', str(tmp_path))
    try:
        with conversation_trace('cancelled'):
            raise RuntimeError('stop')
    except RuntimeError:
        pass
    events = [json.loads(line)['event'] for line in (raw_history_dir() / 'cancelled.jsonl').read_text().splitlines()]
    assert events == ['request_start', 'request_exception', 'request_end']


def test_http_error_is_recorded_without_echoed_key(tmp_path, monkeypatch):
    monkeypatch.setenv('RIVULET_WORKSPACE', str(tmp_path))
    class BadTransport:
        def send(self, **kwargs):
            r = Response(False)
            r.status_code = 403
            r.text = 'invalid Bearer test-secret'
            return r, {}
    cfg = LLMConfig(model='test', base_url='https://example.test/v1', api_key='test-secret', max_retries=1)
    client = ensure_session_guard()._orig_llm_client(cfg, guarded_transport=BadTransport())
    with conversation_trace('http-error'):
        client.chat_stream([{'role': 'user', 'content': 'hello'}])
    text = (raw_history_dir() / 'http-error.jsonl').read_text(encoding='utf-8')
    assert 'model_http_error' in text
    assert 'test-secret' not in text


def test_cua_trace_links_task_and_goal(tmp_path, monkeypatch):
    monkeypatch.setenv('RIVULET_WORKSPACE', str(tmp_path))
    class Runtime:
        @trace_stream_execution
        def run(self, item):
            raw_event('computer_event', type='action.result', data={'ok': True})
    Runtime().run({'id': 'task-123', 'task': 'open browser'})
    files = list(raw_history_dir().glob('cua-task-123-*.jsonl'))
    assert len(files) == 1
    events = [json.loads(line) for line in files[0].read_text(encoding='utf-8').splitlines()]
    assert events[1]['goal'] == 'open browser'
    assert events[2]['type'] == 'action.result'
    assert events[-1]['event'] == 'request_end'
