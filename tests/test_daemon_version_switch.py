import queue
import threading
from types import SimpleNamespace

import pytest

from rivulet import __version__
from rivulet.desktop.daemon_bridge import DaemonConnector, DaemonProtocolError
from rivulet.stream.runtime import LIFECYCLE_RUNNING, StreamRuntime
from rivulet.always_on.scheduler import Scheduler
from rivulet.stream.daemon import DaemonClient, DaemonServer
from rivulet.stream.server import StreamServer


def _status(**overrides):
    return {"rivulet_version": "older", "state": "idle", "busy": False,
            "queue": 0, "current": None, "idle_shutdown_protocol": 1,
            "daemon_pid": 123, **overrides}


class Client:
    token = "test"

    def __init__(self, status, accepted=True):
        self.data, self.accepted, self.calls = status, accepted, 0

    def status(self):
        return self.data

    def shutdown_if_idle(self):
        self.calls += 1
        return {"accepted": self.accepted, "completed": self.accepted}


def test_matching_version_reuses_without_shutdown(tmp_path):
    client = Client(_status(rivulet_version=__version__))
    assert DaemonConnector(tmp_path)._verified_or_reconnect(client) is client
    assert client.calls == 0


@pytest.mark.parametrize("overrides", [
    {"busy": True}, {"queue": 1}, {"current": {"id": "task"}},
    {"state": "draining"}, {"busy": None},
])
def test_busy_unknown_or_legacy_daemon_is_never_stopped(tmp_path, overrides):
    client = Client(_status(**overrides))
    with pytest.raises(DaemonProtocolError):
        DaemonConnector(tmp_path)._verified_or_reconnect(client)
    assert client.calls == 0


def test_server_refusal_never_falls_back_to_unconditional_shutdown(tmp_path):
    client = Client(_status(), accepted=False)
    with pytest.raises(DaemonProtocolError, match="仍有任务"):
        DaemonConnector(tmp_path)._verified_or_reconnect(client)
    assert client.calls == 1


def test_idle_version_switch_reconnects(tmp_path, monkeypatch):
    connector = DaemonConnector(tmp_path)
    old = Client(_status())
    new = Client(_status(rivulet_version=__version__))
    monkeypatch.setattr(connector, "_read_info_raw", lambda: None)
    monkeypatch.setattr(connector, "connect", lambda: new)
    assert connector._verified_or_reconnect(old) is new
    assert old.calls == 1


def test_legacy_idle_switch_checks_both_systems(tmp_path, monkeypatch):
    connector = DaemonConnector(tmp_path)
    old = Client(_status(rivulet_version="1.0.1", idle_shutdown_protocol=None))
    new = Client(_status(rivulet_version=__version__))
    old.v3_get = lambda path, **kw: {"items": [], "total": 0}
    old.shutdown_result = lambda **kw: (old.shutdown_if_idle() and 200, {"completed": True})
    infos = iter([{"pid": 123, "token": "test"}, None])
    monkeypatch.setattr(connector, "_read_info_raw", lambda: next(infos))
    monkeypatch.setattr(connector, "connect", lambda: new)
    assert connector._verified_or_reconnect(old) is new
    assert old.calls == 1


@pytest.mark.parametrize("path,items,total", [
    ("tasks", [{"state": "RUNNING"}], 1),
    ("tasks", [{"state": "PAUSED"}], 1),
    ("tasks", [], 201),
    ("intents", [{"enabled": 1}], 1),
])
def test_legacy_switch_preserves_work_or_unknown_state(tmp_path, path, items, total):
    old = Client(_status(rivulet_version="1.0.1", idle_shutdown_protocol=None))
    old.v3_get = lambda p, **kw: ({"items": items, "total": total} if p == path
                                  else {"items": [], "total": 0})
    old.shutdown_result = lambda **kw: pytest.fail("must not stop legacy daemon")
    with pytest.raises(DaemonProtocolError):
        DaemonConnector(tmp_path)._verified_or_reconnect(old)


def test_runtime_idle_reservation_rejects_submissions_and_preserves_busy_work():
    runtime = StreamRuntime.__new__(StreamRuntime)
    runtime._lifecycle = LIFECYCLE_RUNNING
    runtime._lifecycle_lock = threading.RLock()
    runtime._drain_cv = threading.Condition(threading.RLock())
    runtime._idle_shutdown_reserved = False
    runtime._inflight = {}
    runtime._cancel_tokens = {"task": object()}
    runtime._busy = False
    runtime._queue = queue.Queue()
    assert not runtime.reserve_idle_shutdown()
    runtime._cancel_tokens.clear()
    assert runtime.reserve_idle_shutdown()
    with pytest.raises(RuntimeError):
        with runtime._admit_external("submit"):
            pass
    runtime.release_idle_shutdown()
    with runtime._admit_external("submit"):
        assert not runtime.reserve_idle_shutdown()


def test_scheduler_reservation_preserves_queued_work():
    scheduler = Scheduler.__new__(Scheduler)
    scheduler._tick_lock = threading.Lock()
    scheduler._cond = threading.Condition()
    scheduler._stop = threading.Event()
    scheduler._lifecycle = "RUNNING"
    scheduler._pending = []
    scheduler._active_runs = {}
    scheduler._sync_runs = {}
    rows = [{"task_id": "queued"}]
    scheduler.store = SimpleNamespace(list_task_queue=lambda **kwargs: rows)
    assert not scheduler.reserve_idle_shutdown()
    assert scheduler._lifecycle == "RUNNING"
    rows.clear()
    assert scheduler.reserve_idle_shutdown()
    assert scheduler._lifecycle == "DRAINING" and scheduler._stop.is_set()


def test_daemon_releases_stream_reservation_if_v3_busy():
    events = []
    daemon = DaemonServer.__new__(DaemonServer)
    daemon.runtime = SimpleNamespace(reserve_idle_shutdown=lambda: True,
                                     release_idle_shutdown=lambda: events.append("release"))
    daemon.v3 = SimpleNamespace(scheduler=SimpleNamespace(reserve_idle_shutdown=lambda: False))
    assert not daemon.shutdown_if_idle()["accepted"]
    assert events == ["release"]


def test_idle_shutdown_http_protocol_reports_refusal():
    runtime = SimpleNamespace(status=lambda: {"state": "idle", "busy": False, "queue": 0})
    server = StreamServer(runtime, port=0, auth_token="test-token",
                          idle_shutdown_callback=lambda: {"accepted": False, "completed": False})
    server.start_background()
    try:
        client = DaemonClient({"host": "127.0.0.1", "port": server.port, "token": "test-token"})
        assert client.status()["idle_shutdown_protocol"] == 1
        assert client.shutdown_if_idle()["accepted"] is False
    finally:
        server.shutdown()


def test_idle_shutdown_real_daemon_with_v3(tmp_path):
    from tests.fakes.desktop import FakeExecutor, FakeScreen
    from tests.fakes.model import FakeStreamLLM

    daemon = DaemonServer(workspace=tmp_path, llm=FakeStreamLLM(script=['done "ok"']),
                          executor=FakeExecutor(), screen_source=FakeScreen(), auth_token="test")
    daemon.start()
    client = DaemonClient({"host": "127.0.0.1", "port": daemon.server.port, "token": "test"})
    try:
        result = client.shutdown_if_idle()
        assert result["accepted"] and result["completed"]
    finally:
        daemon.stop()
