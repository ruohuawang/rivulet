"""Synthetic regressions for scoped visual fallback and image delivery."""
import io
from types import SimpleNamespace

import pytest
from PIL import Image

from rivulet.core import expand_inline_tool_images
from rivulet.desktop.native_adapter import compact_cua_result
from rivulet.integrations.hybrid.authorization import HostAuthorization
from rivulet.integrations.hybrid.contracts import CoreError, HostScope, ObservationRequest
from rivulet.integrations.hybrid.observation import ObservationService
from rivulet.integrations.hybrid.service import SharedCuaService
from rivulet.vision.background_win32 import BackgroundError
from rivulet.vision import background_helper
from rivulet.vision.background import BackgroundDesktop
from rivulet.vision.background_win32 import WindowApi

WINDOW = {"hwnd": 12, "pid": 34, "process_started": 1.0, "exe": "test.exe",
          "dpi": 96, "title": "Test",
          "bounds": {"left": 10, "top": 20, "right": 410, "bottom": 220}}
ELEMENTS = [
    {"id": "password", "sensitive": True, "is_password": True,
     "bounds": {"left": 20, "top": 20, "right": 90, "bottom": 70}},
    {"id": "restricted", "restricted": True,
     "bounds": {"left": 120, "top": 20, "right": 190, "bottom": 70}},
]


def make_desktop(monkeypatch, complete=True):
    class Api:
        def require(self, window):
            return WINDOW

        def capture(self, window):
            return Image.new("RGB", (400, 200), "white")

    api = Api()
    requests = []
    monkeypatch.setattr(background_helper, "automation_call",
                        lambda *a, **k: (ELEMENTS, complete))
    desktop = BackgroundDesktop(api=api)
    def helper(request, cancelled=None):
        requests.append(request)
        return background_helper.process_window(api, request)
    monkeypatch.setattr(desktop, "_helper", helper)
    return desktop, api, requests


def decode(obs):
    return Image.open(io.BytesIO(obs.frame.jpeg)).convert("RGB")


def make_scope_service(tmp_path, consent, desktop):
    scope = HostScope(host="native", conversation_id="test", run_id="one")
    auth = HostAuthorization(scope, state_dir=tmp_path, consent=consent)
    auth.authorize_window(WINDOW)
    service = SharedCuaService.__new__(SharedCuaService)
    service._scope_key = lambda s: s.key
    service._scope_cancelled = lambda s: False
    service._authorizations = {scope.key: auth}
    service.authorization_for = lambda s: auth
    return service, scope, auth


def test_partial_mask_requires_separate_grant_and_delivers_image(tmp_path, monkeypatch):
    desktop, _, requests = make_desktop(monkeypatch, complete=False)
    prompts = []
    def consent(window, purpose):
        prompts.append(purpose)
        return True
    service, scope, auth = make_scope_service(tmp_path, consent, desktop)
    observer = ObservationService(provider=desktop)
    def capture(partial):
        return observer.observe(scope, WINDOW, ObservationRequest(mode="full"),
                                route="full", allow_partial_mask=partial)
    first = service._visual_capture(scope, WINDOW, capture)
    second = service._visual_capture(scope, WINDOW, capture)
    assert prompts == ["control", "visual_capture"]
    assert requests[-1]["allow_partial_mask"] is True
    assert not requests[-1]["allow_unmasked"]
    assert first["image"] and second["image"]
    result = compact_cua_result({"image": first["image"], "observation": first})
    messages = expand_inline_tool_images([{"role": "tool", "content": result}])
    assert messages[-1]["content"][1]["type"] == "image_url"
    # Partial captures still black out known password and restricted controls.
    obs = desktop.observe(WINDOW, mode="full", allow_partial_mask=True)
    with decode(obs) as image:
        assert max(image.getpixel((55, 45))) < 12
        assert max(image.getpixel((155, 45))) < 12
    assert auth.has_partial_visual_capture(WINDOW)
    assert not auth.has_partial_visual_capture({**WINDOW, "pid": 999})


def test_denial_is_cached_and_other_scopes_do_not_inherit(tmp_path, monkeypatch):
    desktop, _, _ = make_desktop(monkeypatch, complete=False)
    prompts = []
    def consent(window, purpose):
        prompts.append(purpose)
        return purpose == "control"
    service, scope, auth = make_scope_service(tmp_path, consent, desktop)
    def capture(partial):
        return desktop.observe(WINDOW, mode="full", allow_partial_mask=partial)
    for _ in range(2):
        with pytest.raises(CoreError) as exc:
            service._visual_capture(scope, WINDOW, capture)
        assert exc.value.code == "BLOCKED_POLICY"
    assert prompts == ["control", "visual_capture"]
    other = HostAuthorization(HostScope(host="native", conversation_id="test", run_id="two"),
                              state_dir=tmp_path, consent=consent)
    assert not other.has_partial_visual_capture(WINDOW)


def test_unrelated_capture_error_never_requests_visual_consent(tmp_path, monkeypatch):
    desktop, _, _ = make_desktop(monkeypatch)
    prompts = []
    service, scope, _ = make_scope_service(
        tmp_path, lambda w, p: prompts.append(p) or True, desktop)
    def capture(partial):
        raise BackgroundError("TIMEOUT", "capture timed out")
    with pytest.raises(BackgroundError):
        service._visual_capture(scope, WINDOW, capture)
    assert prompts == ["control"]


def test_focused_control_is_bound_to_selected_window():
    automation = background_helper.Automation.__new__(background_helper.Automation)
    focused = SimpleNamespace(id="edit")
    root = SimpleNamespace(id="root")
    outside = SimpleNamespace(id="other")
    automation.element_id = lambda element: element.id
    automation.describe = lambda element, bounds: {"id": element.id, "focused": True}
    parents = {"edit": root, "root": None, "other": None}
    automation.uia = SimpleNamespace(
        GetFocusedElement=lambda: focused, ElementFromHandle=lambda hwnd: root,
        RawViewWalker=SimpleNamespace(GetParentElement=lambda element: parents[element.id]))
    assert automation.focused(WINDOW)["id"] == "edit"
    automation.uia.GetFocusedElement = lambda: outside
    assert automation.focused(WINDOW) is None


def test_activation_detaches_input_queues_even_when_identity_changes():
    api = WindowApi.__new__(WindowApi)
    api.require = lambda window: {"hwnd": 12}
    api.base = SimpleNamespace(foreground_hwnd=lambda: 99)
    attached = []
    api.kernel = SimpleNamespace(GetCurrentThreadId=lambda: 1)
    api.user = SimpleNamespace(
        IsIconic=lambda hwnd: False, SetForegroundWindow=lambda hwnd: False,
        GetWindowThreadProcessId=lambda hwnd, ptr: {99: 2, 12: 3}[hwnd],
        AttachThreadInput=lambda a, b, state: attached.append((a, b, state)) or True)
    assert api.activate(WINDOW) is False
    assert attached == [(1, 2, True), (1, 3, True), (1, 3, False), (1, 2, False)]
