"""Track one chat-owned desktop task until its authoritative terminal event."""
from __future__ import annotations

import json
import threading
import time

from rivulet.desktop.models import TaskDraft

_TERMINAL = {"completed", "done", "stopped", "error", "failed", "unverified",
             "incomplete", "max_steps", "cancelled"}


class ChatComputer:
    def __init__(self, controller):
        self.controller = controller

    def run(self, goal, cancel, progress=None, attachments=(), *, bind=None,
            retry_cancel=None, detach=None, model_client=None, preview_enabled=None):
        runtime = self.controller.runtime
        tid = runtime.next_task_id()
        if cancel.is_set():
            return json.dumps({"status": "stopped"})
        if bind:
            bind(tid)
        if progress:
            progress("正在提交电脑任务…")
        # Subscribe before submission. The ID is allocated locally, so even a
        # terminal event arriving before submit returns can be matched safely.
        return self._track(tid, cancel, progress, retry_cancel, detach,
            submit=lambda: self.controller.submit(TaskDraft(text=goal,
                attachments=tuple(attachments)), source="chat", task_id=tid,
                **({"model_client": model_client} if model_client is not None else {}),
                **({"on_activity": progress, "preview_enabled": preview_enabled}
                   if progress is not None else {})))

    def resume(self, tid, cancel, progress=None, *, retry_cancel=None, detach=None):
        return self._track(tid, cancel, progress, retry_cancel, detach)

    def _track(self, tid, cancel, progress, retry_cancel, detach, submit=None):
        runtime = self.controller.runtime
        condition = threading.Condition()
        terminal = None
        run_id = None
        seen = set()
        label = None
        stopping_sent = False
        cancel_failed = False

        def notify(text):
            nonlocal label
            if text != label:
                label = text
                if progress:
                    progress(text)

        def receive(raw):
            nonlocal terminal, run_id
            data = raw.get("payload") or raw.get("data") or {}
            if (raw.get("task_id") or data.get("task_id")) != tid:
                return
            rid = raw.get("run_id") or data.get("run_id")
            with condition:
                if run_id and rid and run_id != rid:
                    return
                if rid:
                    run_id = rid
                key = raw.get("event_id") or raw.get("seq")
                if key is not None and key in seen:
                    return
                if key is not None:
                    seen.add(key)
                if raw.get("type") == "state" and not cancel.is_set():
                    phase = data.get("state")
                    labels = {
                        "observing": "正在观察屏幕…",
                        "thinking": "正在等待视觉模型输出…",
                        "acting": "正在执行桌面动作…",
                        "reflecting": "正在验证任务结果…",
                    }
                    if phase in labels:
                        notify(labels[phase])
                if raw.get("type") == "task.done" and terminal is None:
                    if str(data.get("status", "")) in _TERMINAL:
                        terminal = dict(data)
                        condition.notify_all()

        unsubscribe = runtime.subscribe(receive)
        try:
            if submit:
                # A transport error may mean the daemon accepted the task.
                # Query the allocated ID instead of submitting a second time.
                try:
                    if not submit():
                        return json.dumps({"status": "failed", "summary": "电脑任务提交失败"})
                except (OSError, RuntimeError, ValueError):
                    notify("连接中断，电脑任务状态待确认…")
            if not cancel.is_set() and label is None:
                notify("电脑任务执行中…")
            next_query = time.monotonic()
            while True:
                with condition:
                    if terminal is not None:
                        result = terminal
                        break
                if detach is not None and detach.is_set():
                    return json.dumps({"status": "pending", "task_id": tid})
                if cancel.is_set() and not stopping_sent:
                    notify("正在停止电脑任务，等待后台确认…")
                    if not cancel_failed or (retry_cancel and retry_cancel.is_set()):
                        if retry_cancel:
                            retry_cancel.clear()
                        stopping_sent = False
                        core_cancel = getattr(self.controller, "cancel_task", None)
                        try:
                            if callable(core_cancel):
                                stopping_sent = bool(core_cancel(tid, reason="chat_cancel"))
                        except (OSError, RuntimeError, ValueError):
                            stopping_sent = False
                        if not stopping_sent:
                            try:
                                stopping_sent = bool(runtime.cancel_task(tid))
                            except (OSError, RuntimeError, ValueError):
                                stopping_sent = False
                        cancel_failed = not stopping_sent
                        if cancel_failed:
                            notify("停止请求发送失败，请重试停止")
                if time.monotonic() >= next_query:
                    next_query = time.monotonic() + 2
                    try:
                        state = None
                        core_status = getattr(self.controller, "core_task_status", None)
                        if callable(core_status):
                            try:
                                state = core_status(tid)
                            except Exception:
                                state = None
                        if not state:
                            if hasattr(runtime, "task_status"):
                                state = runtime.task_status(tid)
                            else:
                                status = runtime.status()
                                state = status.get("last_result") or {}
                        if state and state.get("task_id") == tid:
                            rid = state.get("run_id")
                            with condition:
                                if not run_id or not rid or run_id == rid:
                                    if rid:
                                        run_id = rid
                                    if state.get("status") in _TERMINAL:
                                        terminal = dict(state)
                        elif not cancel.is_set():
                            notify("连接中断，电脑任务状态待确认…")
                    except (OSError, RuntimeError, ValueError, AttributeError):
                        notify("连接中断，电脑任务状态待确认…")
                with condition:
                    if terminal is None:
                        condition.wait(.25)
            status = result.get("status")
            if status == "done":
                result["status"] = "completed"
            return json.dumps(result, ensure_ascii=False)
        finally:
            unsubscribe()
