"""零网络假 HTTP 会话（F01–F06 / E01 / E02）：驱动真实 LLMClient + GuardedTransport。

捕获最终 HTTP method、URL、原始字节、请求头（断言用副本，绝不写入持久化审计库）以及
``allow_redirects`` 参数；可编排状态码、SSE 流、超时/断线异常、302 重定向响应等。
"""
from __future__ import annotations

import json
import threading
from typing import Any, Callable, Dict, List, Optional

import requests


class FakeHttpResponse:
    def __init__(self, status_code: int = 200, body: bytes = b"",
                 headers: Optional[Dict[str, str]] = None,
                 lines: Optional[List[str]] = None):
        self.status_code = int(status_code)
        self._body = body
        self.headers = dict(headers or {})
        self._lines = lines
        self.encoding = "utf-8"
        self.closed = False

    def json(self):
        return json.loads(self._body.decode("utf-8"))

    def iter_lines(self, decode_unicode=True):
        for ln in (self._lines or []):
            yield ln

    def close(self):
        self.closed = True


class FakeSession:
    """模拟 requests.Session 的 request 接口；支持 Handler 函数或预编排脚本队列。"""

    def __init__(self, handler: Optional[Callable[..., Any]] = None,
                 script: Optional[List[Any]] = None):
        self.headers: Dict[str, str] = {}
        self.trust_env = True
        self.calls: List[dict] = []
        self._handler = handler
        self.script = list(script or [])
        self._lock = threading.Lock()
        self.mounted_adapters = {}

    def mount(self, prefix, adapter):
        self.mounted_adapters[prefix] = adapter

    def _default_json_body(self, status: int, content: str) -> FakeHttpResponse:
        body = json.dumps({"choices": [{"message": {"role": "assistant", "content": content}}]},
                          ensure_ascii=False).encode("utf-8")
        return FakeHttpResponse(status, body=body)

    def request(self, method: str, url: str, **kwargs) -> FakeHttpResponse:
        with self._lock:
            data = kwargs.get("data")
            raw = bytes(data) if isinstance(data, (bytes, bytearray)) else b""
            rec = {
                "method": method, "url": url, "data": raw,
                "headers": dict(kwargs.get("headers") or {}),
                "allow_redirects": kwargs.get("allow_redirects", True),
                "stream": bool(kwargs.get("stream", False)),
                "timeout": kwargs.get("timeout"),
            }
            self.calls.append(rec)
            idx = len(self.calls) - 1
            script = self.script
            handler = self._handler
        # handler 在锁外执行，支持阻塞/并发模拟
        if handler is not None:
            out = handler(rec, idx)
        elif script:
            item = script[min(idx, len(script) - 1)]
            out = item(rec, idx) if callable(item) else item
        else:
            out = None
        if isinstance(out, Exception):
            raise out
        if isinstance(out, FakeHttpResponse):
            return out
        if isinstance(out, dict):
            if "status_code" in out:
                return FakeHttpResponse(int(out["status_code"]),
                                        body=out.get("body", b""),
                                        headers=out.get("headers"),
                                        lines=out.get("lines"))
            return self._default_json_body(200, str(out.get("content", "ok")))
        return self._default_json_body(200, "ok")


def make_real_llm_client(llm_cfg, *, guard, fake_session: FakeSession):
    """绕开 OfflineGuard 对 core.LLMClient 类名的替换，显式构造真实 LLMClient 类并注入 FakeSession。"""
    from tests import offline_guard as og
    from rivulet import core as core_mod
    orig_cls = getattr(og._SESSION_GUARD, "_orig_llm_client", None) or core_mod.LLMClient
    if getattr(orig_cls, "__name__", "") == "forbid_real_provider":
        from rivulet.core import LLMClient as real_cls
        orig_cls = real_cls
    return orig_cls(llm_cfg, egress_guard=guard, session=fake_session)


def make_real_stream_llm(*, llm_cfg, guard, fake_session):
    """构造真实 StreamLLM 类但注入 FakeSession（绕开离线防护对类名的替换）。"""
    from tests import offline_guard as og
    from rivulet.stream import llm as stream_llm_mod
    orig_cls = getattr(og._SESSION_GUARD, "_orig_stream_llm", None) or stream_llm_mod.StreamLLM
    client = make_real_llm_client(llm_cfg, guard=guard, fake_session=fake_session)
    sllm = orig_cls(client=client, llm_config=llm_cfg)
    sllm.model_label = llm_cfg.model
    return sllm
