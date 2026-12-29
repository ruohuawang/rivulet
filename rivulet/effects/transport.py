"""E01/E02：统一模型传输边界 GuardedTransport。

所有真实 HTTP 模型请求（CLI AgentLoop、上下文压缩、Stream 快循环、反思、fallback、
每次重试 attempt）最终都经由本边界发送：

- 序列化一次并冻结为不可变 ``bytes``，摘要覆盖实际发送字节；准入后绝不重新构造 payload。
- 禁止自动重定向（``allow_redirects=False``）与连接池/SDK 内置重试（``max_retries=0``）；
  上层若重试，每一次 HTTP 发送都以独立 request_id/attempt 重新经过原子准入。
- 发送前由 EgressGuard 持久化 SENDING；收到 HTTP 响应（含非 200）记 SENT；
  超时/断线等无法确认是否送达的情况记 UNKNOWN 并抛 :class:`EgressSendUnknownError`，
  上层不得盲目自动重发。
"""
from __future__ import annotations

import threading
import time
from rivulet.raw_history import timing
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Dict, Optional, Tuple

from rivulet.effects.egress_guard import (
    EgressDenied, EgressGuard, canonical_json_bytes, content_digest, scope_digest_of,
)

# 当前逻辑调用的外发上下文：task_id / run_id / cancel_token / attachments
EGRESS_CONTEXT: ContextVar[dict] = ContextVar("rivulet_egress_context", default={})


class EgressSendUnknownError(RuntimeError):
    """请求已准入并尝试发送，但传输结果未知（可能已外发）；禁止无授权盲目重试。"""


@contextmanager
def egress_context_scope(**ctx):
    cur = dict(EGRESS_CONTEXT.get() or {})
    for k, v in ctx.items():
        if v is not None:
            cur[k] = v
    tok = EGRESS_CONTEXT.set(cur)
    try:
        yield cur
    finally:
        EGRESS_CONTEXT.reset(tok)


def make_no_retry_session():
    """构造禁止底层重试、禁用环境代理的 requests.Session（重定向在请求级显式关闭）。"""
    import requests
    from requests.adapters import HTTPAdapter
    s = requests.Session()
    adapter = HTTPAdapter(max_retries=0)
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    s.trust_env = False  # 不继承 HTTP_PROXY 等环境代理，避免意外绕行/外泄
    return s


class GuardedTransport:
    """绑定 EgressGuard 的最终传输器；每次 HTTP 发送独立准入。"""

    def __init__(self, *, guard: EgressGuard, session=None,
                 default_endpoint: str = "", default_provider: str = "",
                 default_timeout: float = 60.0,
                 extra_approve: Optional[Callable[..., str]] = None):
        self.guard = guard
        self.session = session if session is not None else make_no_retry_session()
        self.default_endpoint = str(default_endpoint or "")
        self.default_provider = str(default_provider or "")
        self.default_timeout = float(default_timeout)
        self._lock = threading.Lock()
        self.total_http_attempts = 0
        self.blocked_redirects = 0

    def send(self, *, task_id: str = "", request_id: str = "",
             payload: Any = None, raw_bytes: Optional[bytes] = None,
             endpoint: Optional[str] = None, provider: Optional[str] = None,
             method: str = "POST", attachments: Optional[list] = None,
             cancel_token=None, headers: Optional[dict] = None,
             timeout: Optional[float] = None, stream: bool = False,
             run_id: str = "", attempt: int = 0,
             auto_authorize: bool = True) -> Tuple[Any, dict]:
        ctx = dict(EGRESS_CONTEXT.get() or {})
        tid = str(task_id or ctx.get("task_id") or "model-call")
        rid = str(request_id or uuid.uuid4().hex)
        run = str(run_id or ctx.get("run_id") or tid)
        ep = str(endpoint or self.default_endpoint or "")
        prov = str(provider or self.default_provider or "")
        method_u = str(method or "POST").upper()
        tok = cancel_token if cancel_token is not None else ctx.get("cancel_token")
        atts = attachments if attachments is not None else (
            ctx.get("attachments") if ctx.get("attachments") is not None
            else (self.guard.sources_for(tid) if hasattr(self.guard, "sources_for") else []))

        # 1) 冻结最终序列化请求：此后只使用 raw，不再访问可变 payload
        start = time.monotonic()
        raw = bytes(raw_bytes) if isinstance(raw_bytes, (bytes, bytearray)) else canonical_json_bytes(payload)
        dg = content_digest(raw)
        sc_dg = scope_digest_of(tuple(dict(a) for a in (atts or ())))

        # 2) 授权 + 原子准入（_admit 内部持久化 SENDING 并登记取消在途）
        # L02/G02：auto_authorize=False 且无预授权时直接拒绝，不得静默自动授权。
        timing("请求编码", start, http_request_id=rid, bytes=len(raw))
        start = time.monotonic()
        if auto_authorize:
            self.guard.authorize(
                task_id=tid, request_id=rid, endpoint=ep, provider=prov,
                payload=payload, attachments=list(atts or ()), once=True,
                ttl_s=300.0, cancel_token=tok, method=method_u,
                run_id=run, attempt=int(attempt), raw_bytes=raw)
        grant = self.guard._admit(
            rid, task_id=tid, endpoint=ep, provider=prov, payload_digest=dg,
            cancel_token=tok, method=method_u, scope_digest=sc_dg, raw_bytes=raw)

        # 3) 单次实际传输（allow_redirects=False、bytes 原样发送）
        timing("外发授权", start, http_request_id=rid)
        hdrs = dict(headers or {})
        hdrs.setdefault("Content-Type", "application/json")
        try:
            with self._lock:
                self.total_http_attempts += 1
            start = time.monotonic()
            timing("HTTP 发送", http_request_id=rid, attempt=attempt)
            resp = self.session.request(
                method_u, ep, data=raw, headers=hdrs,
                timeout=(self.default_timeout if timeout is None else timeout),
                stream=bool(stream), allow_redirects=False,
            )
        except EgressDenied:
            self.guard._finish_cancel_admission(grant)
            raise
        except Exception as e:
            timing("HTTP 传输失败", start, http_request_id=rid, error_type=type(e).__name__)
            self.guard._record_terminal(
                rid, grant, "UNKNOWN", f"{type(e).__name__}: {str(e)[:120]}")
            raise EgressSendUnknownError(
                f"传输结果未知，已记 UNKNOWN 且禁止盲目重发: {type(e).__name__}") from e

        # 4) 收到 HTTP 响应即证明请求已离开本机（业务码非 200 也记 SENT）
        sc = int(getattr(resp, "status_code", 0) or 0)
        timing("收到响应头", start, http_request_id=rid, status=sc)
        if 300 <= sc < 400:
            with self._lock:
                self.blocked_redirects += 1
        meta = {"state": "SENT", "request_id": rid, "evidence": f"http-{sc}",
                "status_code": sc, "endpoint": grant.endpoint,
                "payload_digest": dg, "attempt": int(attempt), "run_id": run}
        self.guard._record_terminal(rid, grant, "SENT", f"http-{sc}")
        return resp, meta
