from dataclasses import replace

import pytest

from rivulet.desktop.daemon_bridge import (
    DaemonProtocolError, require_desktop_cua_protocol,
)
from rivulet.stream.actions import ActionCommand
from rivulet.stream.protocol import DESKTOP_CUA_PROTOCOL
from tests.fakes.desktop_session import OTHER_HWND, OTHER_CHILD, _mapper
from tests.fakes.desktop_session import _Env
from tests.test_unified_cua_chat_browser import authority_env


def test_protocol_rejects_old_daemon():
    require_desktop_cua_protocol({"desktop_cua_protocol": DESKTOP_CUA_PROTOCOL})
    with pytest.raises(DaemonProtocolError, match="daemon-shutdown"):
        require_desktop_cua_protocol({"state": "idle"})


def test_status_advertises_desktop_protocol_over_authenticated_http():
    from rivulet.stream.daemon import DaemonClient
    from rivulet.stream.server import StreamServer
    from types import SimpleNamespace

    runtime = SimpleNamespace(status=lambda: {"state": "idle"})
    authority = SimpleNamespace(list_active=lambda: [])
    server = StreamServer(runtime, port=0, auth_token="test-token",
                          desktop_authority=authority).start_background()
    try:
        client = DaemonClient({"host": "127.0.0.1", "port": server.port, "token": "test-token"})
        require_desktop_cua_protocol(client.status())
        assert client.desktop_grants() == []
    finally:
        server.shutdown()


def test_session_grant_spans_windows_without_uia_ids_and_revokes(tmp_path):
    auth, win, uia = authority_env()
    uia.point_element = replace(uia.point_element, automation_id="", name="")
    uia.focus_element = replace(uia.focus_element, automation_id="", name="")
    prompts = []
    env = _Env(tmp_path, approval_cb=lambda req: prompts.append(req) or "allow_task")
    env.executor.desktop_authority = auth
    env.mapper = _mapper()
    click = ActionCommand("click", {"x": 10, "y": 10}, "click 10 10")
    key = ActionCommand("key", {"keys": "alt+tab"}, "press alt+tab")
    typing = ActionCommand("type", {"text": "hello"}, 'type "hello"')
    try:
        assert env.run(click, step=1)["ok"]
        assert prompts[0].task_scope["mode"] == "session"
        assert env.run(key, step=2)["ok"]
        win.hwnd, win.focus_hwnd, win.point_hwnd = OTHER_HWND, OTHER_CHILD, OTHER_CHILD
        win.exe = r"C:\Program Files\Mozilla Firefox\firefox.exe"
        assert env.run(typing, step=3)["ok"]
        assert len(prompts) == 1
        assert auth.revoke(auth.list_active()[0]["grant_id"])
        assert not env.run(typing, step=4)["ok"]
        assert len(prompts) == 1
    finally:
        env.close()


def test_session_does_not_cover_sensitive_or_terminal_actions():
    auth, win, uia = authority_env()
    click = ActionCommand("click", {"x": 10, "y": 10}, "click 10 10")
    uia.point_element = replace(uia.point_element, name="Delete account")
    assert auth.inspect_session(click, _mapper(), "task", "run") is None
    win.exe = r"C:\Windows\System32\cmd.exe"
    typing = ActionCommand("type", {"text": "hello"}, 'type "hello"')
    assert auth.inspect_session(typing, _mapper(), "task", "run") is None
    hotkey = ActionCommand("key", {"keys": "win+l"}, "press win+l")
    assert auth.inspect_session(hotkey, _mapper(), "task", "run") is None


def test_dialog_screen_change_keeps_consent_but_never_dispatches_stale_action(tmp_path):
    auth, _, uia = authority_env()
    prompts = []
    def approve(req):
        prompts.append(req)
        uia.point_element = replace(uia.point_element, name="Changed control")
        return "allow_task"
    env = _Env(tmp_path, approval_cb=approve)
    env.executor.desktop_authority = auth
    env.mapper = _mapper()
    click = ActionCommand("click", {"x": 10, "y": 10}, "click 10 10")
    try:
        result = env.run(click, step=1)
        assert not result["ok"] and result["stale"]
        assert not env.inner.records
        assert env.run(click, step=2)["ok"]
        assert len(prompts) == 1
    finally:
        env.close()


def test_task_consent_does_not_depend_on_first_control_or_repeat(tmp_path):
    auth, win, uia = authority_env()
    prompts = []
    env = _Env(tmp_path, approval_cb=lambda req: prompts.append(req) or 'allow_task')
    env.executor.desktop_authority = auth
    env.mapper = _mapper()
    blocked = ActionCommand('key', {'keys': 'win+l'}, 'press win+l')
    click = ActionCommand('click', {'x': 10, 'y': 10}, 'click 10 10')
    try:
        assert not env.run(blocked, step=1)['ok']
        assert len(prompts) == 0
        assert env.run(click, step=2)['ok']
        assert len(prompts) == 1
        assert prompts[0].task_scope['mode'] == 'session'
        uia.point_element = replace(uia.point_element, name='Delete account')
        assert not env.run(click, step=3)['ok']
        assert len(prompts) == 1
        assert auth.revoke(auth.list_active()[0]['grant_id'])
        assert not env.run(click, step=4)['ok']
        assert len(prompts) == 1
    finally:
        env.close()


def test_desktop_queue_rejects_single_action_consent(tmp_path):
    from rivulet.stream.daemon import ApprovalQueue
    from rivulet.kernel.permissions import PermissionRequest
    import threading
    q = ApprovalQueue(timeout_s=2)
    req = PermissionRequest(action='gui_input', request_id='desktop-test',
                            task_scope={'backend': 'desktop', 'mode': 'session'})
    result = []
    thread = threading.Thread(target=lambda: result.append(q.request(req)))
    thread.start()
    try:
        import time
        for _ in range(100):
            if q.list_pending():
                break
            time.sleep(.01)
        assert not q.resolve('desktop-test', 'allow_once')
        assert q.resolve('desktop-test', 'allow_task')
    finally:
        q.close()
        thread.join(timeout=3)
    assert result == ['allow_task']
