"""The CUA setting controls window and screenshot prompts in both hosts."""
from types import SimpleNamespace

import pytest

from rivulet.cua_preferences import save_cua_preferences
from rivulet.desktop.native_composition import native_control_consent
from rivulet.integrations import dsh_background
from rivulet.integrations.hybrid.service import SharedCuaService


@pytest.mark.parametrize("callback", [
    native_control_consent, dsh_background.request_desktop_consent,
])
def test_live_cua_setting_skips_only_cua_prompts(tmp_path, monkeypatch, callback):
    monkeypatch.setenv("RIVULET_WORKSPACE", str(tmp_path))
    prompts = []
    monkeypatch.setattr(dsh_background, "_prompt_desktop_consent",
                        lambda window, purpose: prompts.append(purpose) or False)
    save_cua_preferences(tmp_path, auto_approve=True, max_steps=9999)
    assert callback({"hwnd": 1}, "control")
    assert callback({"hwnd": 1}, "visual_capture")
    assert prompts == []
    assert not callback({"hwnd": 1}, "record")
    assert prompts == ["record"]
    save_cua_preferences(tmp_path, auto_approve=False, max_steps=9999)
    assert not callback({"hwnd": 1}, "control")
    assert not callback({"hwnd": 1}, "visual_capture")
    assert prompts == ["record", "control", "visual_capture"]


def test_wait_publishes_the_token_and_image_used_by_next_action():
    scope = SimpleNamespace(key="scope")
    service = SharedCuaService.__new__(SharedCuaService)
    service._scope_cancelled = lambda s: False
    service._scope_key = lambda s: s.key
    service._fresh_window = lambda s: {"hwnd": 1}
    service._visual_capture = lambda s, w, capture: capture(False)
    payload = {"token": "new-token", "mode": "full", "image": "jpeg-data",
               "frame": {"width": 100}}
    service.observation = SimpleNamespace(wait_for_change=lambda *a, **kw: {
        "status": "UNKNOWN", "code": "TIMEOUT", "changed": False,
        "diff": 0.0, "observation": payload})
    service._observations = {"scope": {"token": "old-token"}}
    service._native_obs = {}
    service._remember_native = lambda *a: None
    result = service.wait(scope)
    assert result.token == "new-token" and result.image == "jpeg-data"
    assert service.latest_visual_token(scope) == "new-token"
