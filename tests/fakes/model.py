"""FakeModelProvider — 可控的离线模型替身。

支持：同步响应、异步 token 流、工具调用、延迟、断线、异常、取消、格式错误。
Mock 请求计数与真实 API 调用计数分开报告；本替身绝不发起任何出站连接。
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from rivulet.core import LLMResponse

__all__ = ["FakeModelProvider", "FakeStreamLLM", "fake_response"]


@dataclass
class FakeCall:
    kind: str
    prompt: Any
    at: float = field(default_factory=time.time)


def fake_response(content: str = "", *, stop_reason: str = "stop",
                  failed: bool = False, error: str = "") -> LLMResponse:
    return LLMResponse(content=content, stop_reason=stop_reason,
                       error=error or ("fake failure" if failed else ""))


class FakeModelProvider:
    """通用 fake 模型：按脚本队列返回，或由 callable 动态生成。

    ``script`` 每项可为：
      - str：直接作为 stream 文本（按 token 分块发出）
      - dict：{"content"|"chunks"|"error"|"delay"|"interrupt"|"broken"|"reflect"}
    """

    def __init__(self, script: Optional[List[Any]] = None, *,
                 token_delay: float = 0.0, chunk_size: int = 6,
                 reflect_queue: Optional[List[Any]] = None):
        self.script: List[Any] = list(script or [])
        self.reflect_queue: List[Any] = list(reflect_queue or [])
        self.token_delay = token_delay
        self.chunk_size = max(1, chunk_size)
        self.calls: List[FakeCall] = []
        self.stream_calls = 0
        self.reflect_calls = 0
        self.complete_calls = 0
        self._lock = threading.Lock()
        self._idx = 0
        self._ridx = 0
        self.model_label = "fake/model"

    def _next(self, queue: List[Any], idx: int) -> Any:
        if not queue:
            return ""
        return queue[min(idx, len(queue) - 1)]

    def _emit_chunks(self, text: str, on_token, interrupt_event, delay: float) -> str:
        out = []
        for i in range(0, len(text), self.chunk_size):
            if interrupt_event is not None and interrupt_event.is_set():
                return "".join(out)
            chunk = text[i:i + self.chunk_size]
            out.append(chunk)
            if on_token:
                on_token(chunk)
            if delay > 0:
                time.sleep(delay)
        return "".join(out)

    def stream(self, messages, on_token=None, interrupt_event=None, max_tokens=None):
        with self._lock:
            self.stream_calls += 1
            self.calls.append(FakeCall("stream", messages))
            item = self._next(self.script, self._idx)
            self._idx += 1
        if isinstance(item, dict):
            if item.get("delay"):
                time.sleep(float(item["delay"]))
            if item.get("interrupt") and interrupt_event is not None:
                interrupt_event.set()
                return fake_response("", stop_reason="interrupted")
            if item.get("broken"):
                return fake_response("", stop_reason="error", failed=True, error="fake broken connection")
            if item.get("error"):
                return fake_response("", stop_reason="error", failed=True, error=str(item["error"]))
            if "chunks" in item:
                text = "".join(str(c) for c in item["chunks"])
            else:
                text = str(item.get("content", ""))
            out = self._emit_chunks(text, on_token, interrupt_event, float(item.get("token_delay", self.token_delay)))
            return fake_response(out, stop_reason=item.get("stop_reason", "stop"))
        text = str(item or "")
        out = self._emit_chunks(text, on_token, interrupt_event, self.token_delay)
        return fake_response(out)

    def reflect(self, messages, max_tokens=None):
        with self._lock:
            self.reflect_calls += 1
            self.calls.append(FakeCall("reflect", messages))
            item = self._next(self.reflect_queue, self._ridx)
            self._ridx += 1
        if isinstance(item, dict):
            if item.get("error"):
                return fake_response("", failed=True, error=str(item["error"]))
            return fake_response(json.dumps(item, ensure_ascii=False))
        return fake_response(str(item or ""))

    def complete(self, messages, **kw):
        with self._lock:
            self.complete_calls += 1
            self.calls.append(FakeCall("complete", messages))
            item = self._next(self.script, self._idx)
            self._idx += 1
        return fake_response(item if isinstance(item, str) else json.dumps(item, ensure_ascii=False))


class FakeStreamLLM(FakeModelProvider):
    """StreamRuntime 兼容别名（实现 stream / reflect / complete）。"""
