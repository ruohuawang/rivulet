import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from rivulet.desktop.native_adapter import register_native_cua_tools


def test_native_activity_reports_only_verified_receipts():
    class Registry:
        def __init__(self):
            self.tools = {}

        def register(self, name, description, parameters, handler):
            self.tools[name] = handler

    class Adapter:
        def execute(self, name, args):
            if name == "cua_batch":
                return {"status": "FAILED", "details": {"steps": [
                    {"action_id": "a", "status": "VERIFIED", "route": "uia"},
                    {"action_id": "b", "status": "UNKNOWN"}]}}
            return {"status": "VERIFIED", "action_id": "c", "route": "dom"}

    events = []
    registry = Registry()
    register_native_cua_tools(registry, Adapter(), on_activity=events.append)
    registry.tools["cua_batch"]({"steps": [{}, {}]})
    assert events[0]["count"] == 2
    assert events[1]["verified_ids"] == ["a"]
    assert events[1]["route"] == "uia"
    registry.tools["cua_action"]({})
    assert events[-1]["verified_ids"] == ["c"]


@pytest.fixture
def qt_app():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_monitor_counts_receipts_and_collapses(qt_app):
    from rivulet.desktop.windows.execution_monitor import ExecutionMonitor
    monitor = ExecutionMonitor()
    monitor.set_active(True)
    monitor.activity({"kind": "start", "tool": "cua_batch", "count": 2})
    assert monitor.pending == 2
    monitor.activity({"kind": "result", "tool": "cua_batch", "count": 2,
                      "verified_ids": ["a"], "route": "uia"})
    monitor.activity({"kind": "result", "tool": "cua_action", "count": 1,
                      "verified_ids": ["a"]})
    assert monitor.pending == 0 and monitor.verified == 1
    assert "uia" in monitor.route.text()
    monitor._toggle()
    assert not monitor.expanded and monitor.width() == 44
    monitor.set_active(False)
    assert not monitor.pause.isEnabled()
    monitor.close()


def test_workbench_filters_and_escapes_real_runs(qt_app):
    from rivulet.desktop.windows.v3_workbench import V3Workbench
    window = V3Workbench(theme="light")
    window.set_state(tasks=[{"id": "a", "goal": "<script>task</script>", "state": "RUNNING"},
                            {"id": "b", "goal": "other", "state": "COMPLETED"}],
                     runs=[{"id": "r", "task_id": "a", "state": "RUNNING",
                            "created_at": "2026-01-01", "outcome": "<b>evidence</b>"}])
    window._filter.setCurrentIndex(1)
    assert window._task_list.count() == 1
    assert "<script>task</script>" in window._detail_text.toPlainText()
    assert "<b>evidence</b>" in window._detail_text.toPlainText()
    window._filter.setCurrentIndex(3)
    assert window._task_list.count() == 1
    assert window._selected_task_id() == "b"
    window.close()


def test_control_cua_is_bound_to_request():
    from types import SimpleNamespace
    from rivulet.desktop.chat import ChatService
    service = ChatService.__new__(ChatService)
    import threading
    service._lock = threading.RLock()
    calls = []
    service.cua_adapter = SimpleNamespace(service=SimpleNamespace(
        pause=lambda scope: calls.append(scope) or {"paused": True}))
    service._active = SimpleNamespace(id="one", cua_scope="scope", cancel=threading.Event())
    assert "error" in service.control_cua("other")
    assert service.control_cua("one") == {"paused": True}
    assert calls == ["scope"]
