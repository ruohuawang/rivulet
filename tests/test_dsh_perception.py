"""Headless tests for observation ring and postcondition evidence."""
import io

from PIL import Image

from rivulet.integrations.dsh_perception import ObservationRing
from rivulet.stream.screen import ScreenFrame
from rivulet.vision.uia_context import DesktopTrustedContext


class FakeProvider:
    def __init__(self, ctx=None):
        self.ctx = ctx or DesktopTrustedContext(verified=False, reason="CONTEXT_UNKNOWN")
        self.points = []

    def foreground_context(self):
        return self.ctx

    def context_at(self, px, py):
        self.points.append((px, py))
        return self.ctx


def make_frame(color=(255, 255, 255), size=(100, 50), phys=(200, 100)):
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return ScreenFrame(jpeg=buf.getvalue(), width=size[0], height=size[1],
                       phys_width=phys[0], phys_height=phys[1], ts=0.0)


class FrameSource:
    def __init__(self, frames):
        self.frames = list(frames)
        self.calls = 0

    def __call__(self):
        frame = self.frames[min(self.calls, len(self.frames) - 1)]
        self.calls += 1
        return frame


def make_clock(start=1000.0):
    state = {"now": start}

    def clock():
        return state["now"]

    def sleep(seconds):
        state["now"] += float(seconds)

    return clock, sleep, state


def test_ring_fps_clamped_to_5_15():
    ring = ObservationRing(capture=FrameSource([make_frame()]), clock=make_clock()[0])
    ring.start(1)
    assert ring.fps == 5
    ring.stop()
    ring.start(99)
    assert ring.fps == 15
    ring.stop()
    assert not ring.running


def test_wait_for_change_detects_diff():
    clock, sleep, _ = make_clock()
    source = FrameSource([make_frame(), make_frame(), make_frame((0, 0, 0))])
    ring = ObservationRing(capture=source, clock=clock, sleep=sleep,
                           provider=FakeProvider())
    baseline = ring.observe()
    assert baseline.token.startswith("obs1.")
    result = ring.wait_for_change(timeout_s=2.0, threshold=0.01,
                                  baseline_token=baseline.token)
    assert result["changed"] is True
    assert result["diff"] >= 0.01
    assert result["observation"].token.startswith("obs1.")


def test_observe_crops_region_and_records_token_region():
    clock, _, _ = make_clock()
    ring = ObservationRing(capture=FrameSource([make_frame()]), clock=clock,
                           provider=FakeProvider())
    obs = ring.observe(region={"x": 10, "y": 5, "width": 20, "height": 10})
    assert obs.frame.width == 20 and obs.frame.height == 10
    assert obs.region["width"] == 20 and obs.region["height"] == 10
    assert obs.token.startswith("obs1.")


def test_pointer_postcondition_verified_or_unknown():
    ring = ObservationRing(provider=FakeProvider())
    before = make_frame((255, 255, 255))
    after = make_frame((0, 0, 0))
    verified = ring.evaluate_postcondition("click", {"x": 20, "y": 20},
                                           {"frame": before}, {"frame": after})
    assert verified["status"] == "VERIFIED"
    assert verified["evidence"]["target_visual_diff"] >= ring.pointer_threshold
    # A screenshot alone never proves success.
    unchanged = ring.evaluate_postcondition("click", {"x": 20, "y": 20},
                                            {"frame": before}, {"frame": before})
    assert unchanged["status"] == "UNKNOWN"


def test_keyboard_postcondition_needs_visual_change_and_identity():
    provider = FakeProvider()
    ring = ObservationRing(provider=provider)
    win = {"hwnd": 42, "pid": 7, "title": "Editor", "focus_hwnd": 99}
    before = {"frame": make_frame(), "window": win}
    after_same = {"frame": make_frame((10, 20, 30)), "window": win}
    after_other = {"frame": make_frame((10, 20, 30)),
                   "window": {"hwnd": 77, "pid": 7, "title": "Editor"}}
    assert ring.evaluate_postcondition("type", {"text": "hi"}, before,
                                       after_same)["status"] == "VERIFIED"
    assert ring.evaluate_postcondition("type", {"text": "hi"}, before,
                                       after_other)["status"] == "UNKNOWN"
    assert ring.evaluate_postcondition("type", {"text": "hi"}, before,
                                       before)["status"] == "UNKNOWN"


def test_expectation_text_present_and_inconclusive():
    ring = ObservationRing(provider=FakeProvider())
    before = {"frame": make_frame(), "text": ""}
    after = {"frame": make_frame(), "text": "Hello Rivulet", "ui_elements": []}
    assert ring.evaluate_postcondition("key", {"keys": "enter"}, before, after,
                                       {"text_present": "Rivulet"})["status"] == "VERIFIED"
    assert ring.evaluate_postcondition("key", {"keys": "enter"}, before, after,
                                       {"text_present": "Missing"})["status"] == "FAILED"
    blind = {"frame": make_frame(), "ui_elements": [], "window": {}}
    assert ring.evaluate_postcondition("key", {"keys": "enter"}, before, blind,
                                       {"text_present": "Rivulet"})["status"] == "UNKNOWN"


def test_expectation_file_exists(tmp_path):
    ring = ObservationRing(provider=FakeProvider())
    target = tmp_path / "done.txt"
    before = {"frame": make_frame()}
    after = {"frame": make_frame()}
    assert ring.evaluate_postcondition("key", {"keys": "enter"}, before, after,
                                       {"file_exists": str(target)})["status"] == "FAILED"
    target.write_text("ok", encoding="utf-8")
    assert ring.evaluate_postcondition("key", {"keys": "enter"}, before, after,
                                       {"file_exists": str(target)})["status"] == "VERIFIED"


def test_expectation_window_title_contains():
    ring = ObservationRing(provider=FakeProvider())
    before = {"frame": make_frame(), "window": {"title": "Old"}}
    after = {"frame": make_frame(), "window": {"title": "Report - Notepad"}}
    assert ring.evaluate_postcondition("key", {"keys": "enter"}, before, after,
                                       {"window_title_contains": "Notepad"})["status"] == "VERIFIED"
    assert ring.evaluate_postcondition("key", {"keys": "enter"}, before, after,
                                       {"window_title_contains": "Calculator"})["status"] == "FAILED"
    assert ring.evaluate_postcondition("key", {"keys": "enter"}, before,
                                       {"frame": make_frame(), "window": {}},
                                       {"window_title_contains": "Notepad"})["status"] == "UNKNOWN"
