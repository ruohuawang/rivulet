from types import SimpleNamespace

import pytest

from rivulet.vision.hybrid_visual import (
    DomChangeSignal, PollingAccessibilityEvents, VisualScheduler, VisualTiming,
    accessibility_events, platform_accessibility_probe, structure_digest,
)


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


def test_settle_uses_pixel_and_structure_hints_and_returns_latest():
    clock = Clock()
    scheduler = VisualScheduler(VisualTiming(poll_s=.1, quiet_s=.19, timeout_s=1),
                                clock=clock.now, sleep=clock.sleep)
    def capture():
        stage = int(clock.t >= .1)
        return SimpleNamespace(elements=[{"id": str(stage)}], pixels=stage)
    last, info = scheduler.settle(capture, lambda a, b: abs(a.pixels - b.pixels))
    assert last.pixels == 1 and info["stable"]
    assert {"structure_diff", "pixel_diff"} <= set(info["hints"])


def test_continuous_changes_timeout_without_claiming_stability():
    clock = Clock()
    scheduler = VisualScheduler(VisualTiming(poll_s=.1, quiet_s=.2, timeout_s=.4),
                                clock=clock.now, sleep=clock.sleep)
    capture = lambda: SimpleNamespace(elements=[], pixels=clock.now())
    _, info = scheduler.settle(capture, lambda a, b: abs(a.pixels - b.pixels))
    assert not info["stable"]


def test_event_wakes_wait_and_pixel_fallback_works_without_events():
    for enabled in (False, True):
        clock = Clock()
        class Events:
            @property
            def sequence(self):
                return int(clock.now() >= .15)
        scheduler = VisualScheduler(VisualTiming(poll_s=.5), clock=clock.now, sleep=clock.sleep)
        capture = lambda: SimpleNamespace(pixels=int(clock.now() >= .15))
        observed, diff = scheduler.wait_for_change(capture, lambda a, b: abs(a.pixels - b.pixels),
            SimpleNamespace(pixels=0), events=Events() if enabled else None, timeout_s=1)
        assert observed.pixels == 1 and diff == 1
        assert clock.now() < .3 if enabled else clock.now() >= .5


def test_scoped_polling_and_missing_platform_fallback():
    clock = Clock()
    events = PollingAccessibilityEvents(lambda: [{"id": str(int(clock.t > .2))}],
                                        interval=.1, clock=clock.now)
    assert events.sequence == 0
    clock.sleep(.3)
    assert events.sequence == 1
    assert platform_accessibility_probe({"pid": 1}, "darwin") is None
    assert accessibility_events({"pid": 1}, "unknown") is None
    assert structure_digest([{"id": "a"}]) != structure_digest([{"id": "b"}])


def test_dom_hint_tracks_document_and_mutations_without_dispatch():
    class Page:
        state = {"documentId": "a", "count": 0}
        def evaluate(self, script, origin):
            assert origin == "https://example.com"
            return self.state
    page = Page()
    signal = DomChangeSignal(page, "https://example.com")
    assert signal.poll() == 0 and not signal.changed
    page.state = {"documentId": "a", "count": 2}
    assert signal.poll() == 1 and signal.changed
    page.state = {"documentId": "b", "count": 0}
    assert signal.poll() == 2 and signal.changed
