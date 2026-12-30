"""Regression checks for window-scoped input without touching the desktop."""
import io
import time

from PIL import Image
import pytest

from rivulet.stream.screen import ScreenFrame
from rivulet.vision.background import BackgroundDesktop, BackgroundError, WindowObservation


def observation():
    image = Image.new("RGB", (200, 100), "white")
    data = io.BytesIO()
    image.save(data, "JPEG")
    frame = ScreenFrame(data.getvalue(), 200, 100, 400, 200)
    window = {"hwnd": 12, "pid": 34, "process_started": 1.0, "exe": "test.exe", "dpi": 96,
              "title": "Test", "bounds": {"left": 10, "top": 20, "right": 410, "bottom": 220}}
    return WindowObservation(frame, window, [], uia_available=False)


class FakeWindowApi:
    def __init__(self, obs):
        self.window = dict(obs.window)
        self.messages = []

    def require(self, ref):
        return self.window

    def target_busy(self, hwnd):
        return False

    def require_visual_target(self, hwnd, x, y):
        return 99

    def recipient(self, hwnd, x, y):
        return 99, x, y

    def post(self, ref, recipient, message, flags, x, y):
        self.messages.append((recipient, message, flags, x, y))


def test_pixel_mapping_and_background_click_without_uia(monkeypatch):
    obs = observation()
    api = FakeWindowApi(obs)
    desktop = BackgroundDesktop(api=api)
    monkeypatch.setattr(desktop, "observe", lambda *a, **kw: obs)
    result = desktop.dispatch(obs.window, "click", {"x": 50, "y": 25}, observation=obs)
    assert result["status"] == "UNKNOWN"
    assert result["dispatched"]
    assert api.messages == [(99, 0x200, 0, 100, 50), (99, 0x201, 1, 100, 50),
                            (99, 0x202, 0, 100, 50)]


def test_stale_identity_and_expired_frame_are_rejected(monkeypatch):
    obs = observation()
    api = FakeWindowApi(obs)
    api.window = {**api.window, "pid": 55}
    desktop = BackgroundDesktop(api=api)
    monkeypatch.setattr(desktop, "observe", lambda *a, **kw: obs)
    with pytest.raises(BackgroundError, match="identity"):
        desktop.validate(obs.window, obs, "click", {"x": 1, "y": 1})
    api.window = obs.window
    obs.ts = time.time() - 30
    result = desktop.dispatch(obs.window, "click", {"x": 1, "y": 1}, observation=obs)
    assert result["status"] == "NOT_EXECUTED"
    assert not api.messages


def test_cancelled_drag_releases_original_button(monkeypatch):
    obs = observation()
    api = FakeWindowApi(obs)
    desktop = BackgroundDesktop(api=api)
    monkeypatch.setattr(desktop, "observe", lambda *a, **kw: obs)
    result = desktop.dispatch(obs.window, "drag", {"x1": 10, "y1": 10, "x2": 60, "y2": 40},
                              observation=obs, cancelled=lambda: len(api.messages) >= 3)
    assert result["status"] == "UNKNOWN"
    assert api.messages[-1][0:3] == (99, 0x202, 0)


def test_ambiguous_or_absent_semantic_target_cannot_verify():
    obs = observation()
    obs.elements = [{"id": "1", "name": "Save", "role": "Button"},
                    {"id": "2", "name": "Save", "role": "Button"}]
    assert BackgroundDesktop._check_expectation(obs, {"target": {"name": "Save"}, "exists": True}) is None
    assert BackgroundDesktop._check_expectation(obs, {"element_id": "3", "exists": False}) is None
    assert BackgroundDesktop._check_expectation(obs, {
        "target": {"name": "Save", "control_type": "Edit"}, "exists": True}) is None


def test_invalid_coordinates_never_dispatch(monkeypatch):
    obs = observation()
    api = FakeWindowApi(obs)
    desktop = BackgroundDesktop(api=api)
    monkeypatch.setattr(desktop, "observe", lambda *a, **kw: obs)
    for x in (float("nan"), -1, 200, True):
        result = desktop.dispatch(obs.window, "click", {"x": x, "y": 1}, observation=obs)
        assert result["status"] == "NOT_EXECUTED"
    assert not api.messages


def test_post_observation_is_private_and_opt_in(monkeypatch):
    obs = observation()
    api = FakeWindowApi(obs)
    desktop = BackgroundDesktop(api=api)
    calls = []

    def capture(*args, **kwargs):
        calls.append(1)
        return obs

    monkeypatch.setattr(desktop, "observe", capture)
    receipt = desktop.dispatch(obs.window, "click", {"x": 10, "y": 10}, obs,
                               return_observation=True)
    assert receipt["_observation"] is obs
    assert len(calls) == 2
    receipt = desktop.dispatch(obs.window, "click", {"x": 10, "y": 10}, obs)
    assert "_observation" not in receipt
    assert len(calls) == 3


def test_failed_post_capture_preserves_dispatched_status(monkeypatch):
    obs = observation()
    api = FakeWindowApi(obs)
    desktop = BackgroundDesktop(api=api)
    calls = []

    def capture(*args, **kwargs):
        calls.append(1)
        if len(calls) > 1:
            raise BackgroundError("NO_DESKTOP", "Capture failed")
        return obs

    monkeypatch.setattr(desktop, "observe", capture)
    receipt = desktop.dispatch(obs.window, "click", {"x": 10, "y": 10}, obs,
                               return_observation=True)
    assert receipt["status"] == "UNKNOWN"
    assert receipt["dispatched"] is True
    assert "_observation" not in receipt
