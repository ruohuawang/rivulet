"""Headless unit tests for the persistent helper pool and serve protocol."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import threading
from contextlib import contextmanager

import pytest

from rivulet.vision import background_helper
from rivulet.vision.background import BackgroundDesktop, BackgroundError
from rivulet.vision.background_pool import PersistentHelperPool


class FakeApi:
    def require(self, ref):
        return ref


class _Pipe:
    def __init__(self):
        self.closed = False
        self._buf = bytearray()
        self._ready = threading.Event()

    def write(self, data):
        if self.closed:
            raise OSError("closed pipe")
        self._buf.extend(data)
        self._ready.set()
        return len(data)

    def flush(self):
        pass

    def push(self, data):
        self._buf.extend(data)
        self._ready.set()

    def close(self):
        self.closed = True
        self._ready.set()

    def readline(self):
        while True:
            idx = self._buf.find(b"\n")
            if idx >= 0:
                line = bytes(self._buf[:idx + 1])
                del self._buf[:idx + 1]
                if not self._buf:
                    self._ready.clear()
                return line
            if self.closed:
                return b""
            self._ready.wait(0.02)


class FakeProcess:
    """Deterministic in-process stand-in for ``--serve`` helper subprocess."""

    def __init__(self, handler):
        self.pid = 1000
        self.handler = handler
        self.stdin = _Pipe()
        self.stdout = _Pipe()
        self.stderr = _Pipe()
        self.requests = []
        self.exit_code = None
        self.killed = False
        self._loop = threading.Thread(target=self._loop, name="fake-helper", daemon=True)
        self._loop.start()

    def _loop(self):
        while True:
            line = self.stdin.readline()
            if not line:
                break
            request = json.loads(line.decode("ascii"))
            self.requests.append(request)
            response = self.handler(request, self)
            if response is not None:
                self.stdout.push(json.dumps(response, ensure_ascii=True).encode("utf-8") + b"\n")
        if self.exit_code is None:
            self.exit_code = 0
        self.stdout.close()
        self.stderr.close()

    def poll(self):
        return self.exit_code

    def kill(self):
        self.killed = True
        self.exit_code = -9
        self.stdin.close()
        self.stdout.close()
        self.stderr.close()

    def wait(self, timeout=None):
        self._loop.join(timeout=timeout)
        return self.exit_code


def ok_response(request, proc=None):
    return {"ok": True, "request_id": request["request_id"],
            "result": {"timings_ns": {"capture": 100, "uia_walk": 200, "encode": 300}}}


@pytest.fixture
def fake_spawn(monkeypatch):
    processes = []

    def install(handler):
        def popen(command, **kwargs):
            assert command == [sys.executable, "-m", "rivulet.vision.background_helper", "--serve"]
            assert kwargs.get("creationflags", 0) == getattr(subprocess, "CREATE_NO_WINDOW", 0)
            assert kwargs.get("env") is not None
            proc = FakeProcess(handler)
            processes.append(proc)
            return proc
        monkeypatch.setattr(subprocess, "Popen", popen)
        return processes

    return install


def test_pool_reuses_helper_with_sequential_ids_and_timings(fake_spawn):
    processes = fake_spawn(ok_response)
    pool = PersistentHelperPool(helper_timeout=2)
    try:
        results = [pool.command({"operation": "observe"}) for _ in range(3)]
    finally:
        pool.close()
    assert len(processes) == 1
    assert [r["request_id"] for r in processes[0].requests] == [1, 2, 3]
    first = results[0]["timings_ns"]
    assert (first["capture"], first["uia_walk"], first["encode"]) == (100, 200, 300)
    assert first["pool_spawn_ns"] >= 0
    assert first["helper_spawn_ipc"] >= first["pool_spawn_ns"]
    for later in results[1:]:
        assert "pool_spawn_ns" not in later["timings_ns"]
        assert later["timings_ns"]["helper_spawn_ipc"] >= 0
    assert processes[0].poll() == 0  # EOF shutdown


def test_response_id_mismatch_kills_and_rebuilds_without_replay(fake_spawn):
    def handler(request, proc):
        if proc is processes[0]:
            return {"ok": True, "request_id": request["request_id"] + 99,
                    "result": {"timings_ns": {}}}
        return ok_response(request)

    processes = fake_spawn(handler)
    pool = PersistentHelperPool(helper_timeout=2)
    with pytest.raises(BackgroundError) as exc:
        pool.command({"operation": "observe"})
    assert exc.value.code == "WORKER_ERROR"
    assert processes[0].killed
    result = pool.command({"operation": "observe"})
    assert result["timings_ns"]["pool_spawn_ns"] >= 0
    pool.close()
    assert len(processes) == 2
    assert [r["request_id"] for r in processes[0].requests] == [1]
    assert [r["request_id"] for r in processes[1].requests] == [2]


def test_timeout_kills_rebuilds_and_never_replays_action(fake_spawn):
    def handler(request, proc):
        return None if proc is processes[0] else ok_response(request)

    processes = fake_spawn(handler)
    pool = PersistentHelperPool(helper_timeout=0.08)
    with pytest.raises(BackgroundError) as exc:
        pool.command({"operation": "action", "window": {"hwnd": 1}})
    assert exc.value.code == "TIMEOUT" and exc.value.dispatched is True
    assert processes[0].killed
    pool.command({"operation": "observe"})
    pool.close()
    assert len(processes) == 2
    assert [r["request_id"] for r in processes[0].requests] == [1]
    assert processes[0].requests[0]["operation"] == "action"
    assert [r["request_id"] for r in processes[1].requests] == [2]
    assert processes[1].requests[0]["operation"] == "observe"


def test_cancel_kills_and_never_replays_action(fake_spawn):
    def handler(request, proc):
        return None if proc is processes[0] else ok_response(request)

    processes = fake_spawn(handler)
    pool = PersistentHelperPool(helper_timeout=5)
    cancelled = lambda: bool(processes) and bool(processes[0].requests)
    with pytest.raises(BackgroundError) as exc:
        pool.command({"operation": "action", "window": {"hwnd": 1}}, cancelled=cancelled)
    assert exc.value.code == "CANCELLED" and exc.value.dispatched is True
    assert processes[0].killed
    pool.command({"operation": "observe"})
    pool.close()
    assert len(processes) == 2
    assert [r["request_id"] for r in processes[1].requests] == [2]
    assert processes[1].requests[0]["operation"] == "observe"


def test_persistent_helper_false_preserves_one_shot_path(monkeypatch):
    calls = []

    class OneShotProcess:
        def __init__(self, command, **kwargs):
            calls.append((list(command), kwargs))
            self.returncode = 0

        def communicate(self, payload):
            calls.append(("payload", json.loads(payload.decode("ascii"))))
            return (json.dumps({"ok": True, "result": {"timings_ns": {"capture": 7}}}).encode("utf-8"),
                    b"")

        def poll(self):
            return self.returncode

        def kill(self):
            pass

    monkeypatch.setattr(subprocess, "Popen", OneShotProcess)
    desktop = BackgroundDesktop(api=FakeApi(), persistent_helper=False)
    assert desktop.pool is None
    for _ in range(2):
        result = desktop._helper({"operation": "observe"})
        assert result["timings_ns"]["capture"] == 7
        assert desktop._last_timings_ns["helper_spawn_ipc"] >= 0
    commands = [c for c in calls if isinstance(c[0], list)]
    payloads = [c[1] for c in calls if c[0] == "payload"]
    assert len(commands) == 2 and len(payloads) == 2
    assert all("--serve" not in cmd for cmd in commands)
    assert all("request_id" not in payload for payload in payloads)


def test_desktop_persistent_helper_delegates_and_closes(fake_spawn):
    processes = fake_spawn(ok_response)
    desktop = BackgroundDesktop(api=FakeApi(), persistent_helper=True, helper_timeout=2)
    try:
        first = desktop._helper({"operation": "observe"})
        second = desktop._helper({"operation": "observe"})
    finally:
        desktop.close()
    assert len(processes) == 1
    assert [r["request_id"] for r in processes[0].requests] == [1, 2]
    assert first["timings_ns"]["pool_spawn_ns"] >= 0
    assert "pool_spawn_ns" not in second["timings_ns"]
    assert processes[0].poll() == 0


def test_serve_dispatches_serially_on_one_mta_thread(monkeypatch):
    init_calls, uninit_calls = [], []

    class FakeFunc:
        def __init__(self, callback):
            self.argtypes = None
            self.restype = None
            self.callback = callback

        def __call__(self, *args):
            return self.callback(*args)

    class FakeOle:
        def __init__(self, name):
            assert name == "ole32"
            self.CoInitializeEx = FakeFunc(lambda reserved, flags: (
                init_calls.append((reserved, flags)) or 0))
            self.CoUninitialize = FakeFunc(lambda: uninit_calls.append(1))

    monkeypatch.setattr(background_helper.ctypes, "WinDLL", lambda name: FakeOle(name))

    class DummyApi:
        @contextmanager
        def physical_pixels(self):
            yield

    monkeypatch.setattr(background_helper, "WindowApi", DummyApi)
    seen = []

    def fake_process_window(api, request, reuse_mta=False):
        seen.append((request.get("operation"), threading.get_ident(), reuse_mta))
        if request.get("operation") == "fail":
            raise BackgroundError("INVALID_PARAMETERS", "bad request", dispatched=False)
        return {"timings_ns": {"uia_walk": 10}}

    monkeypatch.setattr(background_helper, "process_window", fake_process_window)
    lines = [
        {"request_id": 1, "operation": "observe"},
        {"request_id": 2, "operation": "fail"},
        {"request_id": 3, "operation": "observe"},
    ]
    monkeypatch.setattr(sys, "stdin", io.StringIO("".join(json.dumps(x) + "\n" for x in lines)))
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    monkeypatch.setattr(sys, "argv", ["prog", "--serve"])
    monkeypatch.setattr(sys, "coinit_flags", 0, raising=False)

    assert background_helper.main() == 0
    out = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert [r["request_id"] for r in out] == [1, 2, 3]
    assert out[0]["ok"] is True and out[0]["result"]["timings_ns"]["uia_walk"] == 10
    assert out[1]["ok"] is False and out[1]["code"] == "INVALID_PARAMETERS"
    assert out[1]["dispatched"] is False and out[1]["error"] == "bad request"
    assert out[2]["ok"] is True
    assert len({tid for _, tid, _ in seen}) == 1 and seen[0][1] != threading.get_ident()
    assert all(reuse is True for _, _, reuse in seen)
    assert init_calls == [(None, 0)] and len(uninit_calls) == 1


def test_serve_exits_nonzero_when_mta_thread_dies(monkeypatch):
    def broken_mta():
        raise RuntimeError("COM initialization failed")

    monkeypatch.setattr(background_helper, "_mta_init", broken_mta)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"request_id": 1}) + "\n"))
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    monkeypatch.setattr(sys, "argv", ["prog", "--serve"])
    assert background_helper.main() == 1
    assert stdout.getvalue() == ""


def test_automation_call_reuse_mta_skips_thread_spawn(monkeypatch):
    class DummyApi:
        @contextmanager
        def physical_pixels(self):
            yield

    class DummyAutomation:
        complete = True

        def tree(self, window):
            return [{"id": "1"}]

        def act(self, window, request):
            return {"dispatched": True}

    monkeypatch.setattr(background_helper, "Automation", DummyAutomation)
    monkeypatch.setattr(background_helper.threading, "Thread",
                        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("thread spawned")))
    background_helper._MTA_STATE.ready = True
    try:
        assert background_helper.automation_call(DummyApi(), "tree", {"hwnd": 1},
                                                 reuse_mta=True) == ([{"id": "1"}], True)
        assert background_helper.automation_call(DummyApi(), "act", {"hwnd": 1},
                                                 {"action": "invoke"}, reuse_mta=True) == (
                                                     {"dispatched": True}, True)
    finally:
        background_helper._MTA_STATE.ready = False
