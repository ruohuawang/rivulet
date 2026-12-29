from dataclasses import replace
import json
import os
import threading

import pytest

from rivulet.desktop.chat_browser import (
    ChatBrowserTools, load_settings, normalize_settings, save_settings,
)
from rivulet.effects.desktop_authority import DesktopAuthority
from rivulet.stream.actions import ActionCommand
from rivulet.stream.daemon import ApprovalQueue
from rivulet.kernel.permissions import PermissionRequest
from rivulet.vision.desktop_actions import DesktopActionReader
from rivulet.vision.uia_context import UIAElementInfo, WindowsUIAProvider
from tests.fakes.desktop_session import FakeWin32, FakeUIA, _mapper
from tests.fakes.desktop_session import _Env, RUN


def authority_env():
    win = FakeWin32()
    element = UIAElementInfo(control_type="Edit", automation_id="SearchBox",
                            is_password=False, patterns=("ValuePattern",),
                            name="Search", pid=win.pid, hwnd=win.focus_hwnd)
    uia = FakeUIA(element=element, focus_element=element, point_element=element)
    provider = WindowsUIAProvider(win32=win, uia=uia)
    return DesktopAuthority(DesktopActionReader(provider=provider)), win, uia


def test_comtypes_reader_uses_real_uia_element_interface():
    from rivulet.vision.uia_context import _ComtypesUIABackend
    backend = _ComtypesUIABackend.__new__(_ComtypesUIABackend)
    backend._control_types = {50004: "Edit"}

    class Element:
        CurrentControlType = 50004
        CurrentAutomationId = "SearchBox"
        CurrentIsPassword = False
        CurrentProcessId = 42
        CurrentNativeWindowHandle = 12
        CurrentName = "Search"
        def GetCurrentPattern(self, pattern):
            return pattern == 10002

    info = backend._info(Element())
    assert info.control_type == "Edit"
    assert info.patterns == ("ValuePattern",)
    assert info.automation_id == "SearchBox"


def test_virtual_focused_control_is_used_before_native_window():
    auth, win, uia = authority_env()
    virtual = replace(uia.focus_element, automation_id="SearchBox", hwnd=0)
    container = replace(virtual, control_type="Window", automation_id="BrowserWindow")
    uia.focus_element = container
    uia.focused_element = lambda: virtual
    ctx = auth.verifier.provider.focused_control()
    assert ctx.verified
    assert ctx.automation_id == "SearchBox"
    assert "SearchBox" in ctx.focus_control_identity


def test_browser_navigation_shortcuts_are_scoped_to_browser():
    auth, win, _ = authority_env()
    cmd = ActionCommand("key", {"keys": "ctrl+l"}, "press ctrl+l")
    assert auth.inspect_session(cmd, _mapper(), "task", "run") is None
    win.exe = r"C:\Program Files\Mozilla Firefox\firefox.exe"
    assert auth.inspect_session(cmd, _mapper(), "task", "run") is not None


def test_named_browser_link_with_runtime_id_can_reuse_navigation_grant():
    auth, win, uia = authority_env()
    win.exe = r"C:\Program Files\Mozilla Firefox\firefox.exe"
    uia.point_element = replace(uia.point_element, control_type="Hyperlink",
                                automation_id="", runtime_id=(42, 7, 3),
                                name="Hugging Face documentation", patterns=("InvokePattern",))
    click = ActionCommand("click", {"x": 10, "y": 10}, "click 10 10")
    ev = auth.inspect_session(click, _mapper(), "task", "run")
    assert ev is not None and "uia-runtime:" in ev.control
    grant = auth.authorize(auth.task_evidence("task", "run"), "approval")
    uia.point_element = replace(uia.point_element, runtime_id=(42, 7, 4), name="Next page")
    next_ev = auth.inspect_session(click, _mapper(), "task", "run")
    assert auth.task_grant("task", "run") == grant
    assert not auth.verify(grant, ev, click, _mapper())
    uia.point_element = replace(uia.point_element, name="Delete account")
    assert auth.inspect_session(click, _mapper(), "task", "run") is None
    uia.point_element = replace(uia.point_element, name="Download file")
    assert auth.inspect_session(click, _mapper(), "task", "run") is None


@pytest.mark.skipif(os.name != "nt", reason="Windows focus restoration")
def test_restore_focus_only_from_rivulet_and_same_process(monkeypatch):
    import rivulet.vision.uia_context as uia_module
    from rivulet.effects.desktop_authority import restore_approved_window

    class SetForeground:
        def __call__(self, hwnd):
            api.foreground = hwnd
            return True

    class Api:
        foreground = 20
        def __init__(self):
            self.user32 = type("User32", (), {})()
            self.user32.SetForegroundWindow = SetForeground()
        def is_window(self, hwnd):
            return hwnd == 10
        def window_pid(self, hwnd):
            return 1, {10: 42, 20: os.getpid(), 30: 999}[hwnd]
        def process_identity(self, pid):
            return "app.exe", 123.0
        def foreground_hwnd(self):
            return self.foreground

    api = Api()
    monkeypatch.setattr(uia_module, "Win32Api", lambda: api)
    scope = {"window_handle": 10, "process_id": 42, "process_path": "app.exe",
             "process_created_at": 123.0}
    assert restore_approved_window(scope)
    assert api.foreground == 10
    api.foreground = 30
    assert not restore_approved_window(scope)
    api.foreground = 20
    assert not restore_approved_window({**scope, "process_created_at": 124.0})


def test_desktop_grant_reuses_only_verified_window_and_revokes(tmp_path):
    auth, win, _ = authority_env()
    prompts = []

    def approve(req):
        prompts.append(req)
        return "allow_task"

    env = _Env(tmp_path, approval_cb=approve)
    env.executor.desktop_authority = auth
    env.mapper = _mapper()
    click = ActionCommand("click", {"x": 10, "y": 10}, "click 10 10")
    typing = ActionCommand("type", {"text": "hello"}, 'type "hello"')
    try:
        assert env.run(click, step=1)["ok"]
        assert prompts[0].task_scope["app_identity"] == "Windows 桌面"
        assert prompts[0].task_scope["initial_app"] == "notepad.exe"
        assert env.run(typing, step=2)["ok"]
        assert len(prompts) == 1
        grant = auth.list_for("t-1")[0] if auth.list_for("t-1") else auth.list_active()[0]
        assert auth.revoke(grant["grant_id"])
        assert not auth.list_active()
        assert auth.is_task_revoked(grant["task_id"], RUN)
        win.created += 1
        assert auth.inspect_session(click, env.mapper, "task", "run").window[2] == win.created
        assert auth.task_grant("task", "run") is None
    finally:
        env.close()


def test_sensitive_unknown_and_changed_windows_never_match():
    auth, win, uia = authority_env()
    cmd = ActionCommand("click", {"x": 10, "y": 10}, "click 10 10")
    ev = auth.inspect_session(cmd, _mapper(), "task", "run")
    assert ev is not None
    grant = auth.authorize(auth.task_evidence("task", "run"), "approval")
    assert auth.verify(grant, ev, cmd, _mapper())
    win.created += 1
    assert not auth.verify(grant, ev, cmd, _mapper())
    uia.point_element = replace(uia.point_element, automation_id="Password", is_password=True)
    assert auth.inspect_session(cmd, _mapper(), "task", "run") is None


def test_queue_rejects_task_approval_without_server_scope():
    q = ApprovalQueue(timeout_s=2)
    req = PermissionRequest("gui_input", request_id="r")
    result = []
    thread = threading.Thread(target=lambda: result.append(q.request(req)))
    thread.start()
    for _ in range(100):
        if q.list_pending():
            break
        threading.Event().wait(.01)
    assert not q.resolve("r", "allow_task")
    assert not q.resolve("r", "allow_once")
    assert q.resolve("r", "deny")
    thread.join()
    assert result == ["deny"]


def test_task_approval_round_trip_through_daemon_queue(tmp_path):
    auth, _, _ = authority_env()
    queue = ApprovalQueue(timeout_s=3)
    env = _Env(tmp_path, approval_cb=queue.request)
    env.executor.desktop_authority = auth
    env.mapper = _mapper()
    click = ActionCommand("click", {"x": 10, "y": 10}, "click 10 10")
    typing = ActionCommand("type", {"text": "hello"}, 'type "hello"')
    results = []
    thread = threading.Thread(target=lambda: results.append(env.run(click, step=1)))
    try:
        thread.start()
        pending = []
        for _ in range(200):
            pending = queue.list_pending()
            if pending:
                break
            threading.Event().wait(.01)
        assert pending and pending[0]["task_scope"]["backend"] == "desktop"
        assert queue.resolve(pending[0]["request_id"], "allow_task")
        thread.join(timeout=3)
        assert results[0]["ok"]
        assert env.run(typing, step=2)["ok"]
        assert not queue.list_pending()
        grant = auth.list_active()[0]
        assert auth.revoke(grant["grant_id"])
        assert not env.run(typing, step=3)["ok"]
        assert not queue.list_pending()
    finally:
        queue.close()
        thread.join(timeout=3)
        env.close()


def test_chat_browser_settings_are_opt_in_and_exact_origin(tmp_path):
    path = tmp_path / "browser.json"
    assert not load_settings(path)["enabled"]
    with pytest.raises(ValueError):
        normalize_settings(True, "firefox", [])
    with pytest.raises(ValueError):
        normalize_settings(True, "firefox", ["https://user:pass@example.com"])
    settings = save_settings({"enabled": True, "engine": "firefox",
                              "origins": ["https://example.com/path"]}, path)
    assert load_settings(path) == settings
    tools = ChatBrowserTools(settings, "r", threading.Event())
    try:
        result = json.loads(tools.call("browser_navigate", {"url": "https://other.example"}))
        assert "不在" in result["error"]
        assert tools.runner is None
    finally:
        tools.close()


def test_chat_uses_computer_even_when_legacy_browser_settings_exist(tmp_path, monkeypatch):
    from rivulet.core import LLMResponse, ToolCallPayload
    from rivulet.desktop.chat import ChatService, ChatStore

    monkeypatch.setenv("RIVULET_WORKSPACE", str(tmp_path))
    save_settings({"enabled": True, "engine": "firefox",
                   "origins": ["https://example.com"]})
    calls = []

    class FakeComputer:
        def run(self, goal, cancel, progress):
            calls.append(goal)
            return '{"status":"completed"}'

    class FakeClient:
        def __init__(self):
            self.turn = 0
        def chat_stream(self, messages, tools=None, **kwargs):
            self.turn += 1
            assert [t["function"]["name"] for t in tools] == ["computer_task"]
            if self.turn == 1:
                return LLMResponse(tool_calls=[ToolCallPayload(
                    "call1", "computer_task", '{"goal":"读取示例网页"}')],
                    stop_reason="tool_calls")
            assert messages[-1]["role"] == "tool"
            return LLMResponse(content="完成", stop_reason="stop")

    class FakeLLM:
        client = FakeClient()

    store = ChatStore(tmp_path / "chat.sqlite3")
    cid = store.create_conversation("default", "test/model")
    service = ChatService(store, client_factory=lambda _: FakeLLM(), computer=FakeComputer())
    assert service.reply(cid, "读取示例网页", "test/model") == "完成"
    assert calls == ["读取示例网页"]


@pytest.mark.skipif(os.environ.get("CHAT_BROWSER_INTEGRATION") != "1",
                    reason="需要 Playwright Firefox 运行时")
def test_real_chat_browser_tool_on_local_page(monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from pathlib import Path
    if "PLAYWRIGHT_BROWSERS_PATH" not in os.environ:
        cache = (Path.home() / "AppData/Local/ms-playwright" if os.name == "nt"
                 else Path.home() / ".cache/ms-playwright")
        monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(cache))

    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            body = "<html><body>Rivulet local browser test</body></html>".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Page)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"
    settings = normalize_settings(True, "firefox", [origin])
    tools = ChatBrowserTools(settings, "real-test", threading.Event())
    try:
        result = json.loads(tools.call("browser_navigate", {"url": origin + "/"}))
        assert result["ok"], result
        result = json.loads(tools.call("browser_read", {}))
        assert result["ok"] and "Rivulet local browser test" in str(result)
    finally:
        tools.close()
        server.shutdown()
        server.server_close()
