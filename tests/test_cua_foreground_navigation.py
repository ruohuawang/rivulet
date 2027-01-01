"""Regression tests for desktop-only navigation and grounded input."""
from types import SimpleNamespace
import json

from rivulet.integrations.hybrid.service import SharedCuaService
from rivulet.vision.background import BackgroundDesktop
from rivulet.vision.background_helper import validate_region
from rivulet.vision.background_win32 import BackgroundError


def test_region_accepts_edges_and_validates_bounds():
    assert validate_region({"left": 0, "top": 0, "right": 400, "bottom": 200}, 500, 300) == {
        "left": 0, "top": 0, "width": 400, "height": 200}


def test_unrelated_postcondition_cannot_clear_pending_action():
    service = SharedCuaService.__new__(SharedCuaService)
    service.observe = lambda *a: SimpleNamespace(status="VERIFIED", observation={},
        route="uia", reason="", reason_code="OK", mode="semantic", capability="uia",
        token="token", frame=None, elapsed_ms=0)
    service._check_expectation = lambda *a, **k: True
    service._fresh_window = lambda s: {"hwnd": 1}
    pending = SimpleNamespace(action_id="a1", verification={
        "expected_postcondition": {"element_id": "address", "property": "focused", "equals": True}})
    service.recovery = SimpleNamespace(get=lambda *a: pending, unresolved=lambda *a: [pending],
        recover=lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not recover")))
    service._metrics = []
    result = service.verify(object(), {"window_title": "Existing page"}, "a1")
    assert result.status == "UNKNOWN"
    assert result.details["pending_action_ids"] == ["a1"]


def test_foreground_click_uses_selected_window_coordinates(monkeypatch):
    from rivulet.vision import act
    desktop = BackgroundDesktop.__new__(BackgroundDesktop)
    element = {"id": "target", "bounds": {"left": 10, "top": 20, "right": 30, "bottom": 40}}
    fresh = SimpleNamespace(window={"hwnd": 1}, elements=[element])
    desktop.validate = lambda *a, **k: (True, "current", fresh)
    calls = []
    desktop.api = SimpleNamespace(target_busy=lambda hwnd: False,
        require_foreground_point=lambda ref, x, y: (x + 100, y + 200),
        require_visual_target=lambda *a: None)
    monkeypatch.setattr(act, "click", lambda x, y: calls.append((x, y)) or json.dumps({"ok": True}))
    result = desktop.dispatch({"hwnd": 1}, "click", {"element_id": "target", "foreground": True},
                              observation=fresh)
    assert calls == [(120, 230)]
    assert result["dispatched"] and result["route"] == "foreground"


def test_foreground_click_rejects_nonforeground_window(monkeypatch):
    from rivulet.vision import act
    desktop = BackgroundDesktop.__new__(BackgroundDesktop)
    element = {"id": "target", "bounds": {"left": 10, "top": 20, "right": 30, "bottom": 40}}
    fresh = SimpleNamespace(window={"hwnd": 1}, elements=[element])
    desktop.validate = lambda *a, **k: (True, "current", fresh)
    def reject(*args):
        raise BackgroundError("FOREGROUND_AUTHORIZATION_REQUIRED", "not foreground")
    desktop.api = SimpleNamespace(target_busy=lambda hwnd: False, require_foreground_point=reject)
    monkeypatch.setattr(act, "click", lambda *a: (_ for _ in ()).throw(AssertionError("unexpected input")))
    result = desktop.dispatch({"hwnd": 1}, "click", {"element_id": "target", "foreground": True},
                              observation=fresh)
    assert result["status"] == "NOT_EXECUTED" and not result["dispatched"]


def test_native_actions_require_visible_input():
    from rivulet.desktop.native_adapter import NativeAdapter
    adapter = NativeAdapter.__new__(NativeAdapter)
    adapter._cancel_check = lambda: False
    calls = []
    adapter.service = SimpleNamespace(latest_visual_token=lambda scope: "visual-token",
                                    action=lambda scope, params: calls.append(params) or
                                    SimpleNamespace(to_dict=lambda: {"status": "VERIFIED"}))
    adapter.scope = SimpleNamespace(to_dict=lambda: {})
    for action in ("invoke", "set_value", "select", "toggle", "expand"):
        assert adapter.execute("cua_action", {"action": action})["code"] == "USE_VISIBLE_CUA_INPUT"
    assert not calls
    adapter.execute("cua_action", {"action": "click", "x": 10, "y": 20, "foreground": False})
    assert calls[0]["foreground"] is True
    assert calls[0]["observation_token"] == "visual-token"
    assert calls[0]["include_image"] is True
    assert adapter.execute("cua_action", {"action": "click", "element_id": "x"})["code"] == "USE_VISIBLE_CUA_INPUT"
