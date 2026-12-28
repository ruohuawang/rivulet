"""Desktop mode contract against the real runtime and loopback IPC, using dry-run only."""
import urllib.error
import json
import urllib.request

import pytest

from rivulet.desktop.controller import DesktopController
from rivulet.desktop.models import TaskDraft
from rivulet.stream.daemon import DaemonClient
from rivulet.stream.runtime import StreamConfig, StreamRuntime
from rivulet.stream.server import StreamServer
from rivulet.kernel.journal import Journal
from tests.offline_guard import make_offline_egress_guard


@pytest.fixture
def ipc_controller(tmp_path, monkeypatch):
    monkeypatch.setenv("RIVULET_WORKSPACE", str(tmp_path))
    runtime = StreamRuntime(
        stream_config=StreamConfig(mock=True, save_frames=False, auto_watch=False,
                                   settle_s=0.01, max_steps=4),
        auto_watch=False, egress_guard=make_offline_egress_guard(),
    )
    server = StreamServer(runtime, port=0, allow_screenshots=False).start_background()
    client = DaemonClient({"host": "127.0.0.1", "port": server.port,
                           "token": server.auth_token})

    class RemoteRuntime:
        def next_task_id(self):
            return runtime.next_task_id()

        def submit(self, request, source, *, task_id):
            return client.submit(request, source=source, task_id=task_id)

    try:
        yield DesktopController(RemoteRuntime()), client, runtime
    finally:
        server.shutdown()
        runtime.close()


@pytest.mark.parametrize("mode", ["computer", "stream", "auto"])
def test_desktop_modes_submit_over_ipc(ipc_controller, mode):
    controller, _, runtime = ipc_controller
    goal = "用记事本输入你好" if mode == "auto" else "进入huggingface"
    task_id = controller.submit(TaskDraft(text=goal, mode=mode))
    assert task_id
    assert runtime.wait_for(task_id, timeout=10)
    assert controller.route_metadata(task_id)["route"] == "desktop_cua"


def test_invalid_mode_reports_server_reason(ipc_controller):
    _, client, _ = ipc_controller
    with pytest.raises(urllib.error.HTTPError) as caught:
        client.submit("test", mode="invalid")
    assert caught.value.code == 400
    assert "不支持的任务模式" in str(caught.value)


def test_workbench_browser_words_use_desktop_even_with_browser_service(ipc_controller):
    controller, _, runtime = ipc_controller

    class BrowserService:
        def should_route(self, *args, **kwargs):
            return True, "explicit browser"

    controller.set_browser_task_service(BrowserService())
    task_id = controller.submit(TaskDraft(text="打开 https://huggingface.co", mode="browser"))
    assert runtime.wait_for(task_id, timeout=10)
    assert controller.route_metadata(task_id)["route"] == "desktop_cua"


def test_sse_replays_beyond_memory_window(tmp_path):
    journal = Journal(tmp_path / "events.sqlite3")
    runtime = StreamRuntime(stream_config=StreamConfig(mock=True, save_frames=False),
                            auto_watch=False, egress_guard=make_offline_egress_guard())
    runtime._journal = journal
    server = StreamServer(runtime, port=0).start_background()
    try:
        for i in range(1205):
            runtime._emit("test.event", index=i)
        # 模拟重启后的空内存窗口，Journal 仍保留历史。
        runtime._recent.clear()
        req = urllib.request.Request(server.base_url + "/v1/events?since=5&replay=1",
                                     headers={"X-Rivulet-Token": server.auth_token})
        with urllib.request.urlopen(req, timeout=5) as response:
            sequences = []
            while len(sequences) < 1200:
                line = response.readline().decode("utf-8")
                if line.startswith("data: "):
                    sequences.append(json.loads(line[6:])["seq"])
            assert sequences == list(range(6, 1206))
    finally:
        server.shutdown()
        runtime.close()
        journal.close()
