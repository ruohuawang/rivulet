"""Regression tests for preserving CUA dispatch receipts when observation fails."""
from types import SimpleNamespace

import pytest

from rivulet.integrations.hybrid.contracts import HostScope, ObservationRequest
from rivulet.integrations.hybrid.service import SharedCuaService
from rivulet.vision.background_win32 import BackgroundError


@pytest.fixture
def env():
    scope = HostScope(host="native", conversation_id="test", run_id="run")
    key = scope.key
    window = {"hwnd": 10, "pid": 20, "process_started": 1, "exe": "test.exe"}
    service = SharedCuaService.__new__(SharedCuaService)
    service._scope_cancelled = lambda scope: False
    service.authorization_for = lambda scope: SimpleNamespace(
        authorize_partial_visual_capture=lambda window: False)
    service._scope_key = lambda scope: key
    service._fresh_window = lambda scope: window
    service._token_valid = lambda *a: (True, "OK")
    service._native_observation = lambda scope: object()
    service._remember_native = lambda *a: None
    service._identity = lambda window: [window["hwnd"]]
    service._observations = {key: {"token": "old", "mode": "semantic", "frame": {}}}
    service._native_obs = {key: object()}
    service._metrics = []
    service._decide = lambda *a, **k: SimpleNamespace(
        unsupported=False, route="uia", reason="test", reason_code="OK", capability="uia")
    service.lease = None
    events = []
    service.recovery = SimpleNamespace(
        unresolved=lambda *a: [],
        begin=lambda *a, **k: SimpleNamespace(action_id="a1", verification={}),
        mark_dispatched=lambda *a, **k: events.append("dispatched"),
        mark_verified=lambda *a, **k: events.append("closed"))
    requests = []
    def observe(scope, window, request, **kwargs):
        requests.append(request)
        if request.requires_image:
            raise BackgroundError("SENSITIVE_MASK_INCOMPLETE", "mask incomplete")
        return {"token": "new", "mode": "semantic"}
    service.observation = SimpleNamespace(observe=observe)
    service.provider = SimpleNamespace(dispatch=lambda *a, **k: {
        "status": "NOT_EXECUTED", "dispatched": False, "code": "STALE_OBSERVATION",
        "error": "semantic_target_changed"})
    return service, scope, requests, events


def test_failed_click_does_not_request_screenshot(env):
    service, scope, requests, events = env
    result = service.action(scope, {"action": "click", "observation_token": "old", "element_id": "x"})
    assert result.status == "NOT_EXECUTED"
    assert result.code == "STALE_OBSERVATION"
    assert result.error == "semantic_target_changed"
    assert result.lifecycle == "UNDISPATCHED"
    assert len(requests) == 1 and requests[0].mode == "semantic"
    assert not requests[0].requires_image


def test_image_failure_preserves_original_receipt_and_invalidates_token(env):
    service, scope, requests, events = env
    result = service.action(scope, {"action": "click", "observation_token": "old",
                                    "element_id": "x", "include_image": True})
    assert result.status == "NOT_EXECUTED" and result.code == "STALE_OBSERVATION"
    assert result.error == "semantic_target_changed"
    assert result.details["observation_error"]["code"] == "BLOCKED_POLICY"
    assert result.token == "" and scope.key not in service._observations


def test_uncertain_dispatch_stays_pending_when_observation_fails(env):
    service, scope, requests, events = env
    service.provider.dispatch = lambda *a, **k: {
        "status": "UNKNOWN", "dispatched": True, "error": "readback failed"}
    result = service.action(scope, {"action": "click", "observation_token": "old",
                                    "element_id": "x", "include_image": True})
    assert result.status == "UNKNOWN" and result.lifecycle == "DISPATCHED_UNKNOWN"
    assert events == ["dispatched"] and result.token == ""
    assert result.error == "readback failed"


def test_provider_exception_is_treated_as_possible_dispatch(env):
    service, scope, requests, events = env
    def fail(*a, **k):
        raise RuntimeError("transport lost")
    service.provider.dispatch = fail
    result = service.action(scope, {"action": "click", "observation_token": "old", "element_id": "x"})
    assert result.status == "UNKNOWN" and result.lifecycle == "DISPATCHED_UNKNOWN"
    assert events == ["dispatched"]


def test_find_exact_observed_id_on_partial_tree(env):
    service, scope, _, _ = env
    elements = [{"id": "x", "name": "Address"}, {"id": "y", "name": "Address"}]
    service.observe = lambda *a, **k: SimpleNamespace(
        status="VERIFIED", observation={"uia_complete": False, "ui_elements": elements},
        route="uia", reason="", mode="semantic", capability="uia", token="t",
        frame=None, elapsed_ms=0)
    result = service.find(scope, {"element_id": "x"})
    assert result.status == "VERIFIED" and result.observation["ui_elements"][0]["id"] == "x"
    by_name = service.find(scope, {"name": "Address"})
    assert by_name.status == "UNKNOWN" and by_name.details["observed_matches"] == 2


def test_activation_failure_keeps_selected_window_but_invalidates_old_observation():
    scope = HostScope(host="native", conversation_id="test", run_id="run")
    key = scope.key
    window = {"hwnd": 10, "pid": 20}
    service = SharedCuaService.__new__(SharedCuaService)
    service._scope_cancelled = lambda s: False
    service._scope_key = lambda s: key
    service._windows = {key: {"hwnd": 99}}
    service._observations = {key: {"token": "old"}}
    service._native_obs = {key: object()}
    service.provider = SimpleNamespace(select_window=lambda hwnd: window,
        api=SimpleNamespace(activate=lambda w: False))
    service.authorization_for = lambda s: SimpleNamespace(
        authorize_window=lambda w, purpose: {"scope": "test"})
    result = service.select(scope, 10, activate=True)
    assert result.status == "BLOCKED" and result.observation["authorized"]
    assert result.observation["activated"] is False
    assert service._windows[key] == window
    assert key not in service._observations and key not in service._native_obs
