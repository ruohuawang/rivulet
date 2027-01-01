"""Regression coverage for visual observations and internal UIA safety checks."""
import json
from types import SimpleNamespace

import pytest

from rivulet.desktop.native_adapter import NativeAdapter, compact_cua_result
from rivulet.integrations.hybrid.service import SharedCuaService
from rivulet.vision.background import BackgroundDesktop


def test_native_observation_defaults_to_image_and_hides_candidates():
    adapter = NativeAdapter.__new__(NativeAdapter)
    adapter._cancel_check = lambda: False
    adapter.scope = SimpleNamespace(to_dict=lambda: {})
    requests = []
    adapter.service = SimpleNamespace(observe=lambda scope, request, **kw:
        requests.append(request) or SimpleNamespace(to_dict=lambda: {"status": "VERIFIED"}))
    adapter.execute("cua_observe")
    assert requests[0].mode == "full" and requests[0].requires_image
    adapter.execute("cua_observe", {"mode": "semantic"})
    assert requests[1].mode == "semantic" and not requests[1].requires_image
    visual = compact_cua_result({"image": "YWJj", "observation": {"mode": "full",
        "ui_elements": [{"name": "Save"}], "uia_candidates": [{"name": "Save"}],
        "dom_candidates": [{"name": "Save"}], "token": "t"}})
    data = json.loads(visual)["observation"]
    assert data["token"] == "t" and "ui_elements" not in data and "dom_candidates" not in data
    assert visual.image_uri
    semantic = compact_cua_result({"observation": {"mode": "semantic", "ui_elements": [{"name": "Save"}]}})
    assert json.loads(semantic)["observation"]["ui_elements"][0]["name"] == "Save"


def test_router_view_uses_observed_uia_completeness():
    service = SharedCuaService.__new__(SharedCuaService)
    service._local = SimpleNamespace()
    service.capabilities = {"full": True}
    service._observations = {}
    service._scope_key = lambda scope: "scope"
    service.authorization_for = lambda scope: SimpleNamespace(is_authorized=lambda w: True)
    views = []
    service.router = SimpleNamespace(decide=lambda view, **kw: views.append(view))
    service._decide(object(), {"hwnd": 1})
    assert not views[-1]["uia_available"] and not views[-1]["uia_complete"]
    service._observations["scope"] = {"uia_available": True, "uia_complete": False}
    service._decide(object(), {"hwnd": 1})
    assert views[-1]["uia_available"] and not views[-1]["uia_complete"]


@pytest.mark.parametrize("change", [None, "sensitive", "restricted", "is_password", "id", "focus"])
def test_visual_keyboard_requires_same_safe_focused_control(monkeypatch, change):
    from rivulet.vision import act
    control = {"id": "edit", "name": "Address", "role": "Edit", "focused": True,
               "enabled": True, "bounds": {"left": 1, "top": 1, "right": 20, "bottom": 10}}
    new = dict(control)
    if change in ("sensitive", "restricted", "is_password"):
        new[change] = True
    elif change == "id":
        new["id"] = "other"
    elif change == "focus":
        new["focused"] = False
    before = SimpleNamespace(elements=[control])
    after = SimpleNamespace(elements=[new], window={"hwnd": 1})
    desktop = BackgroundDesktop.__new__(BackgroundDesktop)
    desktop.validate = lambda *a, **k: (True, "current", after)
    desktop.api = SimpleNamespace(target_busy=lambda hwnd: False,
                                  base=SimpleNamespace(foreground_hwnd=lambda: 1))
    calls = []
    monkeypatch.setattr(act, "type_text", lambda value: calls.append(value) or '{"ok":true}')
    result = desktop.dispatch({"hwnd": 1}, "type", {"foreground": True, "value": "hello"}, observation=before)
    assert bool(calls) == (change is None)
    assert bool(result.get("dispatched")) == (change is None)


@pytest.mark.parametrize("diff, expected", [(0.2, "VERIFIED"), (0.0, "UNKNOWN")])
def test_visual_dispatch_reports_change_without_claiming_goal(monkeypatch, diff, expected):
    from rivulet.vision import act
    frame = SimpleNamespace(width=100, height=100)
    before = SimpleNamespace(frame=frame, elements=[], crop=None, mode="full")
    after = SimpleNamespace(frame=frame, elements=[], window={"hwnd": 1})
    desktop = BackgroundDesktop.__new__(BackgroundDesktop)
    desktop.validate = lambda *a, **k: (True, "current", after)
    desktop.observe = lambda *a, **k: after
    desktop._image_change = lambda *a: diff
    desktop._observation_point = lambda *a: (10, 20)
    desktop.api = SimpleNamespace(target_busy=lambda hwnd: False,
        require_foreground_point=lambda ref, x, y: (x, y), require_visual_target=lambda *a: None)
    monkeypatch.setattr(act, "click", lambda *a: '{"ok":true}')
    result = desktop.dispatch({"hwnd": 1}, "click", {"foreground": True, "x": 10, "y": 20},
                              observation=before, return_observation=True)
    assert result["status"] == expected and result["dispatched"]
    assert result["evidence"]["visual_change"] == diff
