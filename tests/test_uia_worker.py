from io import StringIO
from types import SimpleNamespace
import json
import queue

from rivulet.vision import uia_context, uia_worker


def test_worker_only_accepts_read_only_queries(monkeypatch):
    class Backend:
        def element_for_point(self, x, y):
            return uia_context.UIAElementInfo(
                control_type="Edit", automation_id="search", is_password=False,
                patterns=("ValuePattern",), name="Search", pid=42, hwnd=1)
    monkeypatch.setattr(uia_worker, "_ComtypesUIABackend", Backend)
    source = StringIO('["element_for_point", [1, 2]]\n["execute", []]\ninvalid\n')
    output = StringIO()
    monkeypatch.setattr(uia_worker.sys, "stdin", source)
    monkeypatch.setattr(uia_worker.sys, "stdout", output)
    uia_worker.main()
    rows = [json.loads(line) for line in output.getvalue().splitlines()]
    assert rows[0]["automation_id"] == "search"
    assert rows[1:] == [None, None]


def test_service_returns_plain_values_and_discards_broken_worker(monkeypatch):
    service = uia_context._UIAProcessService()
    writes = []
    class Input:
        def write(self, text):
            writes.append(text)
        def flush(self):
            pass
    class Proc:
        stdin = Input()
        def poll(self):
            return None
    proc = Proc()
    responses = queue.Queue()
    responses.put(json.dumps({"control_type": "Edit", "automation_id": "search",
                              "is_password": False, "patterns": ["ValuePattern"],
                              "name": "Search", "pid": 42, "hwnd": 1}))
    service._proc, service._responses = proc, responses
    stopped = []
    monkeypatch.setattr(service, "_stop", lambda: stopped.append(True))
    result = service.call("element_for_point", 1, 2)
    assert result.automation_id == "search"
    assert result.patterns == ("ValuePattern",)
    assert json.loads(writes[0]) == ["element_for_point", [1, 2]]
    responses.put("invalid json")
    assert service.call("focused_element") is None
    assert stopped == [True]
