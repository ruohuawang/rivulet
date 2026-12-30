"""Hybrid observation mode, region geometry, masking and timing checks (no real desktop)."""
import base64
import io
import math

from PIL import Image
import pytest

from rivulet.stream.screen import ScreenFrame
from rivulet.vision import background_helper
from rivulet.vision.background import (
    BackgroundDesktop,
    BackgroundError,
    WindowObservation,
    map_frame_to_window_point,
    map_region_point,
)


WINDOW = {"hwnd": 12, "pid": 34, "process_started": 1.0, "exe": "test.exe", "dpi": 96,
          "title": "Test", "bounds": {"left": 10, "top": 20, "right": 410, "bottom": 220}}

UIA_ELEMENTS = [
    {"id": "1", "name": "Name", "role": "Edit", "bounds": {"left": 200, "top": 100, "right": 260, "bottom": 150},
     "sensitive": False, "restricted": False, "is_password": False, "enabled": True},
    {"id": "2", "name": "Password", "role": "Edit", "bounds": {"left": 20, "top": 20, "right": 90, "bottom": 70},
     "sensitive": True, "restricted": False, "is_password": True, "enabled": True},
    {"id": "3", "name": "Pay", "role": "Button", "bounds": {"left": 120, "top": 20, "right": 190, "bottom": 70},
     "sensitive": False, "restricted": True, "is_password": False, "enabled": True},
]


class FakeWindowApi:
    def __init__(self, window=None):
        self.window = dict(window or WINDOW)
        self.captures = 0
        self.messages = []
        self.require_calls = 0
        self.on_require = None

    @property
    def width(self):
        return self.window["bounds"]["right"] - self.window["bounds"]["left"]

    @property
    def height(self):
        return self.window["bounds"]["bottom"] - self.window["bounds"]["top"]

    def require(self, ref):
        self.require_calls += 1
        if self.on_require:
            self.on_require(self.require_calls)
        return self.window

    def capture(self, reference):
        self.captures += 1
        w, h = self.width, self.height
        image = Image.new("RGB", (w, h))
        pixels = image.load()
        for y in range(h):
            for x in range(w):
                pixels[x, y] = (x % 256, y % 256, (x // 8 + y // 8) % 256)
        return image

    def physical_pixels(self):
        class _Ctx:
            def __enter__(self):
                return None

            def __exit__(self, *_):
                return False
        return _Ctx()

    def target_busy(self, hwnd):
        return False

    def require_visual_target(self, hwnd, x, y):
        return 99

    def recipient(self, hwnd, x, y):
        return 99, x, y

    def post(self, ref, recipient, message, flags, x, y):
        self.messages.append((recipient, message, flags, x, y))


def make_desktop(monkeypatch, *, api=None, elements=None, complete=True, uia_error=None):
    api = api or FakeWindowApi()
    elements = UIA_ELEMENTS if elements is None else elements
    helper_requests = []

    def fake_automation_call(_api, method, _window, request=None):
        if method == "tree":
            if uia_error:
                raise uia_error
            return elements, complete
        return {"dispatched": True, "verified": False, "matches": True}, True

    def fake_helper(request, cancelled=None):
        helper_requests.append(dict(request))
        return background_helper.process_window(api, request)

    monkeypatch.setattr(background_helper, "automation_call", fake_automation_call)
    desktop = BackgroundDesktop(api=api)
    monkeypatch.setattr(desktop, "_helper", fake_helper)
    return desktop, api, helper_requests


def decode(obs):
    return Image.open(io.BytesIO(obs.frame.jpeg)).convert("RGB")


@pytest.mark.parametrize("expectation,alive,expected", [
    ({"window_dismissed": True}, False, "VERIFIED"),
    ({"window_dismissed": True}, True, "UNKNOWN"),
    ({"window_dismissed": True, "window_title": "Saved"}, False, "UNKNOWN"),
    (None, False, "UNKNOWN"),
])
def test_closing_dialog_requires_explicit_native_postcondition(monkeypatch, expectation, alive, expected):
    desktop, api, _ = make_desktop(monkeypatch)
    obs = desktop.observe(WINDOW, mode="semantic")
    observe = desktop.observe
    calls = 0

    def observe_until_closed(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise BackgroundError("STALE_OBSERVATION", "Window closed or inaccessible")
        return observe(*args, **kwargs)

    monkeypatch.setattr(desktop, "observe", observe_until_closed)
    monkeypatch.setattr(api, "is_window_dismissed", lambda hwnd: not alive, raising=False)
    receipt = desktop.dispatch(WINDOW, "invoke", {"element_id": "1"}, obs,
                               expectation=expectation, return_observation=True)
    assert receipt["status"] == expected
    assert receipt["dispatched"] is True
    if expected == "VERIFIED":
        assert receipt["evidence"] == {"window_dismissed": True}
        assert receipt["_observation"] is None


def test_helper_preserves_dispatch_when_invoked_window_closes(monkeypatch):
    api = FakeWindowApi()
    calls = 0

    def require(ref):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise BackgroundError("STALE_OBSERVATION", "Window gone")
        return WINDOW

    monkeypatch.setattr(api, "require", require)
    monkeypatch.setattr(api, "is_window_dismissed", lambda hwnd: True, raising=False)
    monkeypatch.setattr(background_helper, "automation_call",
                        lambda *args, **kwargs: ({"dispatched": True, "verified": False}, True))
    result = background_helper.process_window(api, {"operation": "action", "window": WINDOW})
    assert result["dispatched"] is True
    assert result["verified"] is False


def test_semantic_mode_never_captures_or_encodes(monkeypatch):
    desktop, api, requests = make_desktop(monkeypatch)
    obs = desktop.observe(WINDOW, mode="semantic")
    assert api.captures == 0
    assert requests[0]["mode"] == "semantic"
    assert obs.frame is None
    assert obs.image_bytes == 0
    assert obs.mode == "semantic"
    assert obs.crop is None
    assert obs.window == WINDOW
    assert obs.uia_available is True and obs.uia_complete is True
    assert [e["id"] for e in obs.elements] == ["1", "2", "3"]
    assert obs.timings_ns["capture"] == 0
    assert obs.timings_ns["encode"] == 0
    assert obs.timings_ns["uia_walk"] >= 0
    assert obs.timings_ns["helper_spawn_ipc"] >= 0
    # Direct helper call also emits no image bytes.
    result = background_helper.process_window(api, requests[0])
    assert result.get("image") is None
    assert result["width"] == 0 and result["height"] == 0


def test_region_crop_geometry_and_coordinate_round_trip(monkeypatch):
    desktop, api, _ = make_desktop(monkeypatch)
    region = {"left": 80, "top": 40, "width": 160, "height": 80}
    obs = desktop.observe(WINDOW, mode="region", region=region, max_edge=1600)
    assert obs.mode == "region"
    assert obs.frame is not None
    assert obs.image_bytes == len(obs.frame.jpeg)
    assert obs.crop == {"left": 80, "top": 40, "width": 160, "height": 80,
                        "scale_x": 1.0, "scale_y": 1.0, "orig_width": 400, "orig_height": 200}
    assert (obs.frame.width, obs.frame.height) == (160, 80)
    assert (obs.frame.phys_width, obs.frame.phys_height) == (400, 200)
    # Pixel content comes from the real crop, not the full window.
    with decode(obs) as cropped:
        r, g, _ = cropped.getpixel((12, 18))
        assert abs(r - 92) <= 12 and abs(g - 58) <= 12
    for wx, wy in ((80, 40), (239, 119), (160, 80), (81, 41)):
        fx, fy = map_region_point(obs, wx, wy)
        rx, ry = map_frame_to_window_point(obs, fx, fy)
        assert abs(rx - wx) <= 1 and abs(ry - wy) <= 1
        assert abs(BackgroundDesktop.map_region_point(obs, wx, wy)[0] - fx) <= 1e-9
    assert all(obs.timings_ns[k] >= 0 for k in ("capture", "encode", "uia_walk", "helper_spawn_ipc"))


def test_dpi_scaled_region_downscale_round_trip(monkeypatch):
    # 150% DPI: logical 533x267 -> physical 800x400; region in physical pixels.
    dpi_window = {**WINDOW, "dpi": 144,
                  "bounds": {"left": 10, "top": 20, "right": 810, "bottom": 420}}
    desktop, api, _ = make_desktop(monkeypatch, api=FakeWindowApi(dpi_window))
    region = {"left": 100, "top": 50, "width": 600, "height": 300}
    obs = desktop.observe(dpi_window, mode="region", region=region, max_edge=256)
    assert obs.crop["orig_width"] == 800 and obs.crop["orig_height"] == 400
    assert (obs.frame.width, obs.frame.height) == (256, 128)
    assert math.isclose(obs.crop["scale_x"], 256 / 600, rel_tol=1e-9)
    assert math.isclose(obs.crop["scale_y"], 128 / 300, rel_tol=1e-9)
    for wx in (100, 250, 400, 699):
        for wy in (50, 175, 349):
            fx, fy = map_region_point(obs, wx, wy)
            rx, ry = map_frame_to_window_point(obs, fx, fy)
            assert abs(rx - wx) <= 1 and abs(ry - wy) <= 1
    assert api.captures == 1


def test_region_dispatch_and_image_change_use_crop_offset(monkeypatch):
    desktop, api, _ = make_desktop(monkeypatch, elements=[])
    region = {"left": 80, "top": 40, "width": 320, "height": 160}
    obs = desktop.observe(WINDOW, mode="region", region=region, max_edge=256)
    assert (obs.frame.width, obs.frame.height) == (256, 128)
    fx, fy = 40, 30
    expected = map_frame_to_window_point(obs, fx, fy)
    assert expected == (130, 77)
    assert desktop._contains({"left": 120, "top": 70, "right": 150, "bottom": 100}, expected)
    assert desktop._contains({"left": 120, "top": 70, "right": 150, "bottom": 100},
                             (50, 38), crop=obs.crop)
    receipt = desktop.dispatch(obs.window, "click", {"x": fx, "y": fy}, observation=obs)
    assert receipt["status"] == "UNKNOWN" and receipt["dispatched"] is True
    assert api.messages[0][3:5] == expected
    assert receipt["timings_ns"]["helper_spawn_ipc"] >= 0
    # Same crop -> diff near zero; a changed region -> diff significant.
    assert desktop._image_change(obs, obs, expected) < 0.001
    with Image.open(io.BytesIO(obs.frame.jpeg)) as img:
        inverted = Image.eval(img.convert("RGB"), lambda v: 255 - v)
        buf = io.BytesIO()
        inverted.save(buf, "JPEG")
    changed_frame = ScreenFrame(buf.getvalue(), obs.frame.width, obs.frame.height,
                                obs.frame.phys_width, obs.frame.phys_height)
    changed = WindowObservation(changed_frame, obs.window, [], mode="region", crop=dict(obs.crop))
    assert desktop._image_change(obs, changed, expected) > 0.035


def test_sensitive_and_restricted_elements_are_masked(monkeypatch):
    desktop, api, _ = make_desktop(monkeypatch)
    obs = desktop.observe(WINDOW, mode="full")
    with decode(obs) as img:
        for center in ((55, 45), (155, 45)):  # sensitive and restricted
            assert all(c < 12 for c in img.getpixel(center))
        assert any(c > 60 for c in img.getpixel((230, 125)))  # non-sensitive control
    region = {"left": 10, "top": 10, "width": 200, "height": 100}
    roi = desktop.observe(WINDOW, mode="region", region=region)
    with decode(roi) as img:
        assert all(c < 12 for c in img.getpixel((45, 35)))   # sensitive
        assert all(c < 12 for c in img.getpixel((145, 35)))  # restricted


@pytest.mark.parametrize("case", ["no_uia", "unavailable", "incomplete"])
@pytest.mark.parametrize("mode", ["full", "region"])
def test_conservative_refusal_and_allow_unmasked(monkeypatch, case, mode):
    kwargs = {}
    observe_kwargs = {}
    if case == "no_uia":
        observe_kwargs["include_uia"] = False
    elif case == "unavailable":
        kwargs["uia_error"] = RuntimeError("COM unavailable")
    else:
        kwargs["complete"] = False
    region = {"left": 40, "top": 20, "width": 160, "height": 80} if mode == "region" else None
    desktop, api, _ = make_desktop(monkeypatch, **kwargs)
    with pytest.raises(BackgroundError) as exc:
        desktop.observe(WINDOW, mode=mode, region=region, **observe_kwargs)
    assert exc.value.code == "SENSITIVE_MASK_INCOMPLETE"
    # The helper itself refuses to emit image bytes before encoding.
    with pytest.raises(BackgroundError) as direct:
        background_helper.process_window(api, {"operation": "observe", "window": WINDOW,
                                               "mode": mode, "region": region,
                                               "include_uia": observe_kwargs.get("include_uia", True)})
    assert direct.value.code == "SENSITIVE_MASK_INCOMPLETE"
    obs = desktop.observe(WINDOW, mode=mode, region=region, allow_unmasked=True, **observe_kwargs)
    assert obs.frame is not None and obs.image_bytes > 0
    assert obs.uia_complete is False
    assert obs.uia_available is (case == "incomplete")


def test_semantic_mode_reports_uia_status_without_image_restriction(monkeypatch):
    desktop, api, _ = make_desktop(monkeypatch, uia_error=RuntimeError("COM unavailable"))
    obs = desktop.observe(WINDOW, mode="semantic")
    assert obs.frame is None and obs.image_bytes == 0
    assert obs.uia_available is False and obs.uia_complete is False
    assert api.captures == 0


def test_invalid_region_and_mode_rejected(monkeypatch):
    desktop, api, _ = make_desktop(monkeypatch)
    bad_regions = [
        None,
        {"left": -1, "top": 0, "width": 40, "height": 40},
        {"left": 380, "top": 0, "width": 40, "height": 40},
        {"left": 0, "top": 180, "width": 40, "height": 40},
        {"left": 0, "top": 0, "width": 8, "height": 40},
        {"left": 0, "top": 0, "width": 40, "height": 5000},
        {"left": True, "top": 0, "width": 40, "height": 40},
        {"left": float("nan"), "top": 0, "width": 40, "height": 40},
        {"left": 0, "top": 0, "width": 40},
    ]
    for region in bad_regions:
        with pytest.raises(BackgroundError) as exc:
            desktop.observe(WINDOW, mode="region", region=region)
        assert exc.value.code == "INVALID_PARAMETERS"
    with pytest.raises(BackgroundError) as exc:
        desktop.observe(WINDOW, mode="unknown")
    assert exc.value.code == "INVALID_PARAMETERS"
    # Only the two out-of-bounds regions needed a capture to check window bounds.
    assert api.captures == 2


def test_stale_identity_dpi_and_unknown_status_enforced(monkeypatch):
    desktop, api, _ = make_desktop(monkeypatch)
    obs = desktop.observe(WINDOW, mode="full")
    api.require_calls = 0

    def change_during_capture(call):
        if call == 4:  # parent's post-capture api.require
            api.window = {**api.window, "dpi": 144}

    api.on_require = change_during_capture
    with pytest.raises(BackgroundError) as exc:
        desktop.observe(WINDOW, mode="full")
    assert exc.value.code == "STALE_OBSERVATION"
    api.on_require = None
    api.window = {**api.window, "dpi": 96, "pid": 99}
    with pytest.raises(BackgroundError) as exc:
        desktop.validate(obs.window, obs, "click", {"x": 230, "y": 125})
    assert exc.value.code == "STALE_OBSERVATION"
    api.window = {**api.window, "pid": 34, "dpi": 144}
    with pytest.raises(BackgroundError) as exc:
        desktop.validate(obs.window, obs, "click", {"x": 230, "y": 125})
    assert exc.value.code == "STALE_OBSERVATION"
    api.window = dict(WINDOW)
    # Pointer actions stay UNKNOWN (no independent confirmation) and never hit sensitive controls.
    receipt = desktop.dispatch(obs.window, "click", {"x": 230, "y": 125}, observation=obs)
    assert receipt["status"] == "UNKNOWN" and receipt["dispatched"] is True
    assert "timings_ns" in receipt
    blocked = desktop.dispatch(obs.window, "click", {"x": 55, "y": 45}, observation=obs)
    assert blocked["status"] == "NOT_EXECUTED" and blocked["code"] == "STALE_OBSERVATION"
    assert blocked["evidence"].get("expectation") is None
    assert desktop.check_expectation(obs, {"value_matches": "secret", "element_id": "2"}) is None
