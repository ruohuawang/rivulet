"""Recyclable persistent window-helper process pool."""
from __future__ import annotations

import json
import subprocess
import threading
import time

from rivulet.vision.background_win32 import BackgroundError

__all__ = ["PersistentHelperPool"]


class PersistentHelperPool:
    """Serial, thread-safe pool around a long-lived ``--serve`` helper process."""

    POLL_INTERVAL = 0.02

    def __init__(self, helper_timeout=20):
        self.helper_timeout = helper_timeout
        self._lock = threading.Lock()
        self._process = None
        self._spawn_ns = 0
        self._next_request_id = 0
        self._closed = False
        # Lifecycle counters/pids for regression diagnostics (no secrets, no I/O).
        self.spawn_count = 0
        self.discard_count = 0
        self.pids: list[int] = []

    @property
    def helper_pid(self):
        process = self._process
        if process is not None and process.poll() is None:
            return int(process.pid)
        return None

    @staticmethod
    def _spawn_spec():
        from rivulet.vision.background import BackgroundDesktop
        return (BackgroundDesktop._helper_command() + ["--serve"],
                BackgroundDesktop._helper_env(),
                getattr(subprocess, "CREATE_NO_WINDOW", 0))

    @staticmethod
    def _close_stream(pipe):
        try:
            if pipe is not None and not getattr(pipe, "closed", False):
                pipe.close()
        except OSError:
            pass

    @classmethod
    def _stop_process(cls, process, graceful=False):
        if graceful:
            cls._close_stream(getattr(process, "stdin", None))
            try:
                if process.wait(timeout=1) == 0:
                    cls._close_stream(getattr(process, "stdout", None))
                    cls._close_stream(getattr(process, "stderr", None))
                    return
            except Exception:
                pass
        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
        try:
            process.wait(timeout=2)
        except Exception:
            pass
        for name in ("stdin", "stdout", "stderr"):
            cls._close_stream(getattr(process, name, None))

    def _ensure_process(self):
        """Return True if a new helper was spawned for the current call."""
        if self._closed:
            raise BackgroundError("WORKER_ERROR", "Persistent helper pool is closed")
        process = self._process
        if process is not None and process.poll() is None:
            return False
        if process is not None:
            self._stop_process(process)
            self._process = None
        command, env, flags = self._spawn_spec()
        spawn_start = time.monotonic_ns()
        try:
            # stderr is diagnostics only (responses arrive as JSON on stdout).
            # An unread stderr PIPE could fill its buffer and deadlock the helper,
            # so it is discarded instead of piped.
            process = subprocess.Popen(command, stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                       creationflags=flags, env=env)
        except OSError as exc:
            raise BackgroundError("WORKER_ERROR", str(exc)) from exc
        self._process = process
        self._spawn_ns = time.monotonic_ns() - spawn_start
        self.spawn_count += 1
        self.pids.append(int(process.pid))
        return True

    def _discard(self, process):
        if self._process is process:
            self._process = None
            self._spawn_ns = 0
            self.discard_count += 1
        self._stop_process(process)

    def command(self, request, cancelled=None):
        start_ns = time.monotonic_ns()
        dispatched = request.get("operation") == "action"
        with self._lock:
            lock_acquired_ns = time.monotonic_ns()
            if self._closed:
                raise BackgroundError("WORKER_ERROR", "Persistent helper pool is closed",
                                      dispatched=dispatched)
            if cancelled and cancelled():
                raise BackgroundError("CANCELLED", "Operation cancelled", dispatched=dispatched)
            spawned = self._ensure_process()
            spawn_ns = self._spawn_ns if spawned else 0
            process = self._process
            self._next_request_id += 1
            request_id = self._next_request_id
            payload = json.dumps({**request, "request_id": request_id},
                                 ensure_ascii=True).encode("ascii") + b"\n"
            deadline = time.monotonic() + self.helper_timeout
            state = {}
            done = threading.Event()

            def exchange():
                try:
                    process.stdin.write(payload)
                    process.stdin.flush()
                    state["line"] = process.stdout.readline()
                except Exception as exc:
                    state["error"] = exc
                finally:
                    done.set()

            # Keep deadline/cancel checks on the calling thread; a blocked pipe
            # write or read is unblocked by killing the process.
            io_thread = threading.Thread(target=exchange, name="persistent-helper-io", daemon=True)
            io_thread.start()
            try:
                while not done.wait(self.POLL_INTERVAL):
                    if cancelled and cancelled():
                        self._discard(process)
                        raise BackgroundError("CANCELLED", "Operation cancelled",
                                              dispatched=dispatched)
                    if time.monotonic() >= deadline:
                        self._discard(process)
                        raise BackgroundError("TIMEOUT", "Window helper did not finish",
                                              dispatched=dispatched)
                if "error" in state:
                    self._discard(process)
                    raise BackgroundError("WORKER_ERROR", str(state["error"]),
                                          dispatched=dispatched)
                raw = state.get("line")
                if not raw:
                    self._discard(process)
                    raise BackgroundError("WORKER_ERROR", "Persistent helper closed unexpectedly",
                                          dispatched=dispatched)
                try:
                    response = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeError) as exc:
                    self._discard(process)
                    raise BackgroundError("WORKER_ERROR", "Invalid window helper response",
                                          dispatched=dispatched) from exc
                if (not isinstance(response, dict)
                        or response.get("request_id") != request_id
                        or not isinstance(response.get("ok"), bool)):
                    self._discard(process)
                    raise BackgroundError("WORKER_ERROR", "Invalid window helper response",
                                          dispatched=dispatched)
                if not response["ok"]:
                    raise BackgroundError(response.get("code", "WORKER_ERROR"),
                                          response.get("error", "Window helper failed"),
                                          dispatched=dispatched and bool(response.get("dispatched")))
                result = response.get("result")
                if not isinstance(result, dict):
                    self._discard(process)
                    raise BackgroundError("WORKER_ERROR", "Invalid window helper result",
                                          dispatched=dispatched)
            finally:
                io_thread.join(timeout=1)

        result = dict(result)
        timings = {k: int(v) for k, v in (result.get("timings_ns") or {}).items()
                   if isinstance(v, (int, float)) and not isinstance(v, bool)}
        if spawned:
            timings["pool_spawn_ns"] = spawn_ns
        timings["queue_wait_ns"] = max(0, lock_acquired_ns - start_ns)
        timings["helper_spawn_ipc"] = time.monotonic_ns() - start_ns
        result["timings_ns"] = timings
        return result

    def close(self):
        with self._lock:
            self._closed = True
            process = self._process
            self._process = None
            self._spawn_ns = 0
            if process is not None:
                self._stop_process(process, graceful=True)
