import json
import threading
from types import SimpleNamespace

import pytest

from rivulet.core import LLMConfig, LLMResponse
from rivulet.desktop.chat import ChatService, ChatStore
from rivulet.desktop.windows.usage_details import request_usage, usage_button_text
from rivulet.usage import normalize_usage, UsageAccumulator


def test_provider_usage_shapes_and_unknowns():
    deepseek = normalize_usage({"prompt_tokens": 1000, "completion_tokens": 20,
        "prompt_cache_hit_tokens": 900, "prompt_cache_miss_tokens": 100})
    assert deepseek["cache_hit_tokens"] == 900
    assert deepseek["cache_miss_tokens"] == 100
    assert deepseek["total_tokens"] == 1020
    assert "cache_write_tokens" not in deepseek
    openai = normalize_usage({"prompt_tokens": 1000, "completion_tokens": 20,
        "prompt_tokens_details": {"cached_tokens": 600, "cache_write_tokens": 100},
        "completion_tokens_details": {"reasoning_tokens": 7}})
    assert openai["cache_miss_tokens"] == 300
    assert openai["reasoning_tokens"] == 7
    assert normalize_usage(openai) == openai
    assert "cache_hit_tokens" not in normalize_usage({"prompt_tokens": 10})
    assert normalize_usage({"prompt_tokens": 10, "prompt_cache_hit_tokens": 11}).get("cache_hit_tokens") is None


def test_multiple_calls_do_not_invent_missing_cache_counts():
    acc = UsageAccumulator()
    acc.add({"prompt_tokens": 10, "completion_tokens": 2, "prompt_cache_hit_tokens": 5})
    acc.add({"prompt_tokens": 20, "completion_tokens": 3})
    assert acc.result()["total_tokens"] == 35
    assert "cache_hit_tokens" not in acc.result()


def test_usage_persists_and_legacy_records_remain_readable(tmp_path):
    store = ChatStore(tmp_path / "chat.db")
    cid = store.create_conversation("default", "default/test")
    rid, _ = store.begin_request(cid, "问题", "default/test", resolved_model="model",
                                 provider_label="api.example.com")
    store.finish_request(rid, "completed", "回答", usage={
        "prompt_tokens": 100, "completion_tokens": 5, "prompt_cache_hit_tokens": 80})
    request = store.requests(cid)[0]
    assert request["provider_label"] == "api.example.com"
    assert request_usage(request)["cache_hit_tokens"] == 80
    assert usage_button_text(request) == "用量 105 tok"
    assert usage_button_text({"prompt_tokens": None, "completion_tokens": None}) == "用量未知"
    assert request_usage({"prompt_tokens": 4, "completion_tokens": 2})["total_tokens"] == 6


@pytest.mark.parametrize("cancelled", [False, True])
def test_chat_saves_reported_usage_even_on_cancel(tmp_path, cancelled):
    class Fake:
        model_label = "test-model"
        def stream(self, messages, on_token=None, interrupt_event=None):
            on_token("回答")
            if cancelled:
                interrupt_event.set()
            return LLMResponse(content="回答", stop_reason="interrupted" if cancelled else "stop",
                usage={"prompt_tokens": 50, "completion_tokens": 3, "prompt_cache_hit_tokens": 25})
    store = ChatStore(tmp_path / "chat.db")
    cid = store.create_conversation("default", "default/test")
    service = ChatService(store, client_factory=lambda _: Fake())
    if cancelled:
        with pytest.raises(RuntimeError, match="取消"):
            service.reply(cid, "问题", "default/test", cancel=threading.Event())
    else:
        assert service.reply(cid, "问题", "default/test") == "回答"
    assert request_usage(store.requests(cid)[0])["cache_hit_tokens"] == 25


def test_usage_popover_shows_cache_breakdown():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QWidget
    from rivulet.desktop.windows.usage_details import show_usage_details
    app = QApplication.instance() or QApplication([])
    owner = QWidget()
    owner.resize(700, 600)
    button = QPushButton("用量", owner)
    button.move(200, 500)
    owner.show()
    app.processEvents()
    show_usage_details(button, {"resolved_model": "deepseek-flash", "provider_label": "api.deepseek.com",
        "usage_json": json.dumps({"prompt_tokens": 1000, "completion_tokens": 20,
                                  "prompt_cache_hit_tokens": 900})})
    app.processEvents()
    labels = [label.text() for label in button._usage_popup.findChildren(QLabel)]
    assert "90.0%" in labels and "900 tok" in labels and "100 tok" in labels
    assert "未知" in labels and "api.deepseek.com / deepseek-flash" in labels
    assert button._usage_popup.isVisible()
    show_usage_details(button, {})
    assert not button._usage_popup.isVisible()
    owner.close()


class Response:
    def __init__(self, status=200, text="", lines=()):
        self.status_code, self.text, self.lines = status, text, lines
        self.closed = False
    def close(self):
        self.closed = True
    def iter_lines(self, decode_unicode=True):
        return iter(self.lines)


def fake_client():
    # Use the production parser with an injected in-memory transport. The
    # session's socket and real-provider guards remain installed.
    from tests import offline_guard
    cls = offline_guard.ensure_session_guard()._orig_llm_client
    client = object.__new__(cls)
    client.config = LLMConfig(max_retries=1)
    return client


def test_stream_requests_usage_and_reads_empty_choices_chunk(monkeypatch):
    client = fake_client()
    calls = []
    response = Response(lines=[
        "data: " + json.dumps({"choices": [{"delta": {"content": "回答"}, "finish_reason": "stop"}]}),
        "data: " + json.dumps({"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2}}),
        "data: [DONE]",
    ])
    def post(payload, **kwargs):
        calls.append(dict(payload))
        return response
    monkeypatch.setattr(client, "_post", post)
    result = client._stream_impl([], None, None, None, None)
    assert calls[0]["stream_options"] == {"include_usage": True}
    assert result.usage["completion_tokens"] == 2
    assert response.closed


def test_unsupported_stream_options_falls_back_once(monkeypatch):
    client = fake_client()
    calls = []
    responses = [Response(400, "unsupported parameter: stream_options"), Response()]
    def post(payload, **kwargs):
        calls.append(dict(payload))
        return responses[len(calls) - 1]
    monkeypatch.setattr(client, "_post", post)
    result = client._stream_impl([], None, None, None, None)
    assert not result.error and not result.usage
    assert "stream_options" in calls[0] and "stream_options" not in calls[1]
    assert all(r.closed for r in responses)
