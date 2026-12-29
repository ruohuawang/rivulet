"""Local, per-request JSONL traces for inspecting model and tool activity.

Only message bodies and provider responses are recorded. HTTP headers and
configuration objects are deliberately excluded. Provider-supplied reasoning
is preserved verbatim when present in the response.
"""
from __future__ import annotations

import contextvars
import functools
from dataclasses import asdict, is_dataclass
import json
import logging
import os
import re
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from rivulet.paths import resolve_workspace_dir

_trace = contextvars.ContextVar('rivulet_raw_trace', default=None)
_model_call = contextvars.ContextVar('rivulet_raw_model_call', default=None)
_lock = threading.RLock()
_log = logging.getLogger(__name__)


def raw_history_dir() -> Path:
    return resolve_workspace_dir() / 'history' / 'raw'


def _safe_id(value) -> str:
    return re.sub(r'[^a-zA-Z0-9_-]', '_', str(value))[:100] or uuid.uuid4().hex


@contextmanager
def conversation_trace(request_id, conversation_id=''):
    """Group all records for a request, including multi-turn tool calls."""
    trace = {'id': _safe_id(request_id), 'conversation_id': str(conversation_id)}
    trace['path'] = raw_history_dir() / (trace['id'] + '.jsonl')
    token = _trace.set(trace)
    try:
        raw_event('request_start')
        yield
    except BaseException as exc:
        raw_event('request_exception', error_type=type(exc).__name__)
        raise
    finally:
        raw_event('request_end')
        _trace.reset(token)


def raw_event(event: str, **data) -> None:
    """Append one event. A disk failure must not interrupt the user's task."""
    trace = _trace.get()
    if trace is None:
        return
    record = {'time': datetime.now(timezone.utc).isoformat(), 'event': event,
              'request_id': trace['id'], 'conversation_id': trace['conversation_id'],
              'model_call_id': _model_call.get(), **data}
    try:
        line = (json.dumps(record, ensure_ascii=False, default=str) + '\n').encode('utf-8')
        path = trace['path']
        with _lock:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, 'ab') as f:
                f.write(line)
    except (OSError, TypeError, ValueError) as exc:
        _log.warning('Local raw history could not be written (%s)', type(exc).__name__)


def trace_chat_execution(fn):
    @functools.wraps(fn)
    def wrapped(self, run, *args, **kwargs):
        with conversation_trace(run.id, run.conversation_id):
            result = fn(self, run, *args, **kwargs)
            raw_event('request_answer', content=result)
            return result
    return wrapped


def trace_stream_execution(fn):
    @functools.wraps(fn)
    def wrapped(self, item, *args, **kwargs):
        task_id = _safe_id(item.get('id') or 'task')
        with conversation_trace(f'cua-{task_id}-{uuid.uuid4().hex[:12]}', f'cua:{task_id}'):
            raw_event('computer_task_start', task_id=task_id, goal=item.get('task', ''))
            return fn(self, item, *args, **kwargs)
    return wrapped


def trace_agent_execution(fn):
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        if _trace.get() is not None:
            return fn(*args, **kwargs)
        with conversation_trace(uuid.uuid4().hex, 'cli-agent'):
            result = fn(*args, **kwargs)
            if is_dataclass(result):
                raw_event('agent_result', body=asdict(result))
            return result
    return wrapped


def trace_model_call(fn):
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        # Desktop execution already supplies a request scope. CLI callers get
        # their own local trace when invoking a model directly.
        @contextmanager
        def scope():
            if _trace.get() is not None:
                yield
            else:
                with conversation_trace(kwargs.get('run_id') or uuid.uuid4().hex,
                                        kwargs.get('task_id') or ''):
                    yield
        with scope():
            token = _model_call.set(uuid.uuid4().hex)
            try:
                result = fn(*args, **kwargs)
                if is_dataclass(result):
                    raw_event('model_call_result', body=asdict(result))
                return result
            finally:
                _model_call.reset(token)
    return wrapped
