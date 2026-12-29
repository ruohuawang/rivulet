"""Run a visual model stream with bounded waits and caller-owned actions.

The HTTP client may block before returning headers or while reading a chunk.
Only the caller invokes on_token. A late worker can never dispatch an action.
"""
from __future__ import annotations

import contextvars
import queue
import threading
import time

from rivulet.core import LLMResponse
from rivulet.raw_history import raw_event, timing

_slots = threading.BoundedSemaphore(4)


def visual_stream(llm, messages, *, on_token, interrupt_event, cancel_token,
                  max_tokens=None, timeout_s=60.0, step_finished=None):
    timeout_s = max(0.05, float(timeout_s))
    if not _slots.acquire(blocking=False):
        return LLMResponse(error="视觉请求仍在收尾，请稍后重试", stop_reason="error")
    events = queue.Queue()
    abandoned = threading.Event()
    completed_step = threading.Event()
    context = contextvars.copy_context()
    start = time.monotonic()

    def receive(delta):
        if abandoned.is_set():
            return False
        ack = threading.Event()
        events.put(("token", delta, ack))
        # Preserve streaming action ordering. Never execute callbacks on the
        # network thread, including after a timeout or cancellation.
        while not ack.wait(0.05):
            if abandoned.is_set():
                return False
        return not (abandoned.is_set() or completed_step.is_set())

    def work():
        try:
            from rivulet.effects.transport import egress_context_scope
            with egress_context_scope(visual_timeout_s=timeout_s):
                result = llm.stream(messages, on_token=receive,
                                    interrupt_event=abandoned, max_tokens=max_tokens)
            events.put(("result", result, None))
        except Exception as exc:
            events.put(("error", exc, None))
        finally:
            _slots.release()

    timing("等待视觉模型", timeout_s=timeout_s)
    worker = threading.Thread(target=lambda: context.run(work),
                              name="rivulet-visual-http", daemon=True)
    try:
        worker.start()
    except Exception:
        _slots.release()
        raise
    deadline = start + timeout_s
    first = True
    raw_event("visual_model_phase", phase="waiting", timeout_s=timeout_s)
    try:
        while True:
            if interrupt_event.is_set():
                timing("视觉请求取消", start)
                raw_event("visual_model_phase", phase="cancelled",
                          elapsed_s=round(time.monotonic() - start, 3))
                return LLMResponse(stop_reason="interrupted")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timing("视觉请求超时", start, first_output=first)
                # Prevent a worker still in authorization from sending later.
                if cancel_token is not None:
                    cancel_token.cancel()
                raw_event("visual_model_phase", phase="timeout",
                          elapsed_s=round(time.monotonic() - start, 3))
                label = "首个有效输出" if first else "后续输出"
                return LLMResponse(error=f"等待视觉模型{label}超时（{timeout_s:g} 秒）。"
                                   "本轮已停止，未自动重发请求。", stop_reason="timeout")
            try:
                kind, value, ack = events.get(timeout=min(0.05, remaining))
            except queue.Empty:
                continue
            if kind == "result":
                timing("视觉请求结束", start, reason=value.stop_reason, failed=value.failed)
                return value
            if kind == "error":
                timing("视觉请求异常", start, error_type=type(value).__name__)
                raise value
            if first:
                timing("视觉首个输出", start)
                raw_event("visual_model_phase", phase="first_output",
                          elapsed_s=round(time.monotonic() - start, 3))
                first = False
            try:
                if interrupt_event.is_set():
                    return LLMResponse(stop_reason="interrupted")
                token_time = time.monotonic()
                on_token(value)
                if step_finished is not None and step_finished():
                    completed_step.set()
                    timing("本步指令结束", start, callback_ms=round((time.monotonic() - token_time) * 1000))
                    return LLMResponse(stop_reason="step_finished")
            finally:
                ack.set()
            deadline = time.monotonic() + timeout_s
    finally:
        abandoned.set()


def visual_reflect(llm, messages, *, interrupt_event, cancel_token, timeout_s):
    """Apply the same bounded wait to the non-streaming verification call."""
    class Reflection:
        def stream(self, messages, **kwargs):
            return llm.reflect(messages)

    return visual_stream(Reflection(), messages, on_token=lambda _: None,
                         interrupt_event=interrupt_event, cancel_token=cancel_token,
                         timeout_s=timeout_s)
