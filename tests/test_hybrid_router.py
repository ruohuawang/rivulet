"""Headless tests for the Round 01 local-rule hybrid router and DOM adapter."""
import pytest

from experiments.hybrid_cua.dom_adapter import (
    DomAdapterError, FakeDomAdapter,
)
from experiments.hybrid_cua.router import (
    HybridRouter, RouteDecision, UnsupportedRoute,
)

ORIGIN = "http://127.0.0.1:8765"
URL = ORIGIN + "/fixture"


class FakeAuthorization:
    def __init__(self, *, authorized=True, origin=ORIGIN, url=URL,
                 task_id="task-1", grant_id="grant-1", cross_app_granted=True,
                 bind=True):
        self.authorized = authorized
        self.origin = origin
        self.url = url
        self.task_id = task_id
        self.grant_id = grant_id
        self.cross_app_granted = cross_app_granted
        self.bind = bind
        self.calls = []
        self.window = {"hwnd": 11, "pid": 22, "exe": "chrome.exe", "title": "Fixture"}
        self.allowed_origins = (origin,)

    def is_authorized(self, window):
        self.calls.append(("is_authorized", tuple(sorted(window or {}))))
        return self.authorized

    def bind_page(self, origin, url):
        self.calls.append(("bind_page", origin, url))
        if not self.bind or origin != self.origin or url != self.url:
            return False
        return {"origin": origin, "url": url,
                "task_id": self.task_id, "grant_id": self.grant_id}

    def require_cross_app(self):
        self.calls.append(("require_cross_app",))
        return self.cross_app_granted


def dom_cand(cid="d1", selector="#go", name="Go", bounds=None, sensitive=False, **extra):
    return {
        "id": cid, "selector": selector, "role": "button", "name": name,
        "value": "", "bounds": bounds or {"left": 10, "top": 20, "width": 80, "height": 30},
        "enabled": True, "visible": True, "sensitive": sensitive, **extra,
    }


def uia_cand(cid="u1", name="Go", patterns=("InvokePattern", "ValuePattern"),
             bounds=None, **extra):
    return {
        "id": cid, "name": name, "role": "Button", "automation_id": "go",
        "bounds": bounds or {"left": 10, "top": 20, "width": 80, "height": 30},
        "patterns": list(patterns), "enabled": True, "sensitive": False,
        "restricted": False, "is_password": False, **extra,
    }


def observation(*, revision=1, dom_candidates=(), uia_candidates=(),
                origin=ORIGIN, url=URL, uia_available=True, uia_complete=True,
                ambiguous=False, visual_available=True, token="obs1.tok", **extra):
    return {
        "run_id": "run-1", "session_id": "sess-1",
        "window": {"hwnd": 11, "pid": 22, "process_started": 1, "exe": "chrome.exe",
                   "title": "Fixture", "dpi": 96, "bounds": {"left": 0, "top": 0,
                   "right": 800, "bottom": 600}},
        "revision": revision, "timestamp_ns": 1000, "monotonic_ns": 1000,
        "mode": "semantic", "dom_candidates": list(dom_candidates),
        "uia_candidates": list(uia_candidates),
        "image": None, "image_width": 0, "image_height": 0,
        "phys_width": 800, "phys_height": 600, "crop": None,
        "uia_available": uia_available, "uia_complete": uia_complete,
        "ambiguous": ambiguous, "token": token,
        "timings_ns": {}, "origin": origin, "url": url,
        "visual_available": visual_available, **extra,
    }


def test_priority_order_v_s_h_a():
    auth = FakeAuthorization()
    router = HybridRouter(authorization=auth)
    obs = observation(dom_candidates=[dom_cand()], uia_candidates=[uia_cand()],
                      visual_available=True)

    v = router.decide(obs, strategy="V")
    assert v.route == "full" and v.include_image and not v.structured_candidates
    assert v.details["candidates_sent"] == 0

    assert router.decide(obs, strategy="S").route == "dom"
    assert router.decide(obs, strategy="H").route == "dom"
    assert router.decide(obs, strategy="A").route == "dom"
    assert ("bind_page", ORIGIN, URL) in auth.calls

    # Unbound browser: S/H/A fall to uniquely locatable UIA, V remains visual.
    auth.bind = False
    obs_unbound = observation(dom_candidates=[dom_cand()], uia_candidates=[uia_cand()])
    assert router.decide(obs_unbound, strategy="S").route == "uia"
    assert router.decide(obs_unbound, strategy="H").route == "uia"
    assert router.decide(obs_unbound, strategy="A").route == "uia"
    assert router.decide(obs_unbound, strategy="V").route == "full"

    # No DOM and no UIA: H/A use full visual, S refuses (structured only).
    obs_visual = observation(uia_available=False)
    assert router.decide(obs_visual, strategy="H").route == "full"
    assert router.decide(obs_visual, strategy="A").route == "full"
    s = router.decide(obs_visual, strategy="S")
    assert s.route == "unsupported" and not s.dispatch_allowed


def test_h_uia_requires_pattern_support():
    auth = FakeAuthorization(bind=False)
    router = HybridRouter(authorization=auth)
    obs = observation(uia_candidates=[uia_cand(patterns=["LegacyIAccessiblePattern"])])
    action = {"action": "set_value"}
    h = router.decide(obs, strategy="H", action=action)
    assert h.route == "full" and h.uncertain
    a = router.decide(obs, strategy="A", action=action)
    assert a.route == "region" and a.roi["width"] == 80
    obs_ok = observation(uia_candidates=[uia_cand(patterns=["ValuePattern"])])
    assert router.decide(obs_ok, strategy="H", action=action).route == "uia"


def test_ambiguous_candidates_prefer_region_then_full():
    auth = FakeAuthorization(bind=False)
    router = HybridRouter(authorization=auth)
    obs = observation(ambiguous=True, dom_candidates=[dom_cand()],
                      uia_candidates=[uia_cand()])

    h = router.decide(obs, strategy="H")
    assert h.route == "full" and h.uncertain

    a = router.decide(obs, strategy="A")
    assert a.route == "region" and a.uncertain and a.roi["left"] == 10

    explicit = {"left": 5, "top": 6, "width": 30, "height": 40}
    a_exp = router.decide(obs, strategy="A", roi=explicit)
    assert a_exp.route == "region" and a_exp.roi == explicit

    # Distinct candidate bounds and no explicit ROI -> no reliable ROI -> full.
    obs_multi = observation(
        ambiguous=True,
        dom_candidates=[dom_cand("d1", bounds={"left": 1, "top": 2, "width": 10, "height": 10}),
                        dom_cand("d2", bounds={"left": 90, "top": 2, "width": 10, "height": 10})],
    )
    assert router.decide(obs_multi, strategy="A").route == "full"


def test_incomplete_uia_is_uncertainty_not_absence():
    auth = FakeAuthorization(bind=False)
    router = HybridRouter(authorization=auth)
    obs = observation(uia_available=True, uia_complete=False, uia_candidates=[])

    s = router.decide(obs, strategy="S")
    assert s.route == "uia" and s.uncertain and s.error_code == "UIA_INCOMPLETE"
    assert "unknown, not absent" in s.reason

    h = router.decide(obs, strategy="H")
    assert h.route == "full" and h.uncertain and h.error_code == "UIA_INCOMPLETE"

    a = router.decide(obs, strategy="A", roi={"left": 1, "top": 2, "width": 30, "height": 40})
    assert a.route == "region" and a.uncertain and a.error_code == "UIA_INCOMPLETE"
    assert all("not absent" in d.reason or "unknown" in d.reason for d in (s, h, a))


def test_unsupported_is_explicit_and_never_silently_falls_back():
    auth = FakeAuthorization(authorized=False)
    router = HybridRouter(authorization=auth)
    obs = observation(dom_candidates=[dom_cand()], uia_candidates=[uia_cand()])
    for strat in ("V", "S", "H", "A"):
        d = router.decide(obs, strategy=strat)
        assert d.route == "unsupported" and not d.dispatch_allowed
        assert d.request_foreground_authorization
        assert d.error_code == "FOREGROUND_AUTHORIZATION_REQUIRED"
        with pytest.raises(UnsupportedRoute) as exc:
            router.decide(obs, strategy=strat, raise_on_unsupported=True)
        assert exc.value.code == d.error_code

    auth.authorized = True
    d = router.decide(obs, strategy="H", target={"requires_foreground": True})
    assert d.route == "unsupported" and d.request_foreground_authorization
    assert not d.dispatch_allowed

    router2 = HybridRouter(authorization=FakeAuthorization())
    with pytest.raises(UnsupportedRoute):
        router2.decide(observation(visual_available=False), strategy="H",
                       raise_on_unsupported=True)


def test_cross_app_transition_requires_reauth_and_fresh_observation():
    auth = FakeAuthorization()
    router = HybridRouter(authorization=auth)

    dom_obs = observation(revision=1, dom_candidates=[dom_cand()],
                          uia_candidates=[uia_cand()])
    first = router.decide(dom_obs, strategy="H")
    assert first.route == "dom" and first.dispatch_allowed and not first.requires_reauth

    # browser/dom -> desktop/uia: must refuse dispatch until reauth + fresh observation.
    uia_obs = observation(revision=2, dom_candidates=[], uia_candidates=[uia_cand()])
    blocked = router.decide(uia_obs, strategy="H")
    assert blocked.route == "uia" and blocked.requires_reauth
    assert not blocked.dispatch_allowed and blocked.request_foreground_authorization
    assert blocked.error_code == "CROSS_APP_REAUTH_REQUIRED"
    assert ("require_cross_app",) in auth.calls

    # Same observation revision is still stale.
    still = router.decide(uia_obs, strategy="H")
    assert still.requires_reauth and not still.dispatch_allowed

    allowed = router.decide(observation(revision=3, uia_candidates=[uia_cand()]), strategy="H")
    assert allowed.route == "uia" and allowed.dispatch_allowed and not allowed.requires_reauth

    # desktop/uia -> browser/dom needs reauth again; hook denial keeps it blocked.
    auth.cross_app_granted = False
    back = router.decide(observation(revision=4, dom_candidates=[dom_cand()]), strategy="H")
    assert back.route == "dom" and back.requires_reauth and not back.dispatch_allowed
    assert router.decide(observation(revision=5, dom_candidates=[dom_cand()]),
                         strategy="H").requires_reauth
    auth.cross_app_granted = True
    ok = router.decide(observation(revision=6, dom_candidates=[dom_cand()]), strategy="H")
    assert ok.route == "dom" and ok.dispatch_allowed and not ok.requires_reauth


def test_dom_origin_binding_rejection():
    # External / localhost / https origins are rejected by the explicit allowlist.
    for bad_origin in ("http://example.com:8765", "http://localhost:8765",
                       "https://127.0.0.1:8765", "http://127.0.0.1.evil.com:8765"):
        adapter = FakeDomAdapter(url=bad_origin + "/fixture")
        with pytest.raises(DomAdapterError) as exc:
            adapter.connect()
        assert exc.value.code == "ORIGIN_NOT_ALLOWED"

    # task_id / grant_id binding is enforced.
    auth = FakeAuthorization(task_id="task-other")
    adapter = FakeDomAdapter(authorization=auth)
    with pytest.raises(DomAdapterError) as exc:
        adapter.connect()
    assert exc.value.code == "GRANT_BINDING_MISMATCH"

    # Router refuses DOM when bind_page rejects the page.
    router = HybridRouter(authorization=FakeAuthorization(bind=False))
    obs = observation(dom_candidates=[dom_cand()], uia_candidates=[uia_cand()])
    assert router.decide(obs, strategy="S").route == "uia"
    assert router.decide(obs, strategy="H").route == "uia"
    assert router.decide(obs, strategy="A").route == "uia"


def test_navigation_and_disconnect_never_claim_success():
    auth = FakeAuthorization()
    adapter = FakeDomAdapter(authorization=auth, candidates=[dom_cand(sensitive=True, value="secret")])
    adapter.connect()
    cands = adapter.query_candidates()
    assert len(cands) == 1
    assert cands[0]["sensitive"] and cands[0]["value"] == ""
    assert set(cands[0]) == {"id", "selector", "role", "name", "value", "bounds",
                             "enabled", "visible", "sensitive", "data_id"}

    adapter.navigate("http://example.org/other")
    assert adapter.query_candidates() == []
    assert adapter.last_status == "STALE_OBSERVATION"
    assert adapter.execute("click", {"selector": "#go"}, {})["error_code"] == "NAVIGATION_CHANGED"
    assert adapter.verify({"text_contains": "done"})["error_code"] == "NAVIGATION_CHANGED"

    adapter.navigate(URL)
    assert adapter.query_candidates()
    adapter.disconnect = True
    assert adapter.query_candidates() == [] and adapter.last_status == "UNKNOWN"
    assert adapter.execute("click", {"selector": "#go"}, {})["error_code"] == "CDP_DISCONNECTED"
    assert adapter.verify({"text_contains": "done"})["error_code"] == "CDP_DISCONNECTED"


def test_fake_dom_adapter_execute_verify_and_timings():
    auth = FakeAuthorization()
    adapter = FakeDomAdapter(
        authorization=auth,
        candidates=[dom_cand()],
        state={"url": URL, "title": "Fixture", "text": "Ready",
               "elements": {"#field": {"value": "", "visible": True,
                                       "enabled": True, "checked": False, "count": 1}}},
    )
    adapter.connect()
    assert adapter.query_candidates()[0]["selector"] == "#go"

    dispatched = adapter.execute("fill", {"selector": "#field"}, {"value": "hello"})
    assert dispatched["dispatched"] and dispatched["unknown"] and dispatched["status"] == "UNKNOWN"
    assert adapter.verify({"url": URL, "selector": "#field", "value": "hello"})["status"] == "VERIFIED"
    assert adapter.verify({"selector": "#field", "value": "wrong"})["status"] == "FAILED"
    assert adapter.execute("click", {"id": "d1"}, {})["selector"] == "#go"
    assert adapter.execute("scroll", {}, {"dy": 100})["dispatched"]
    assert all(k in adapter.timings_ns for k in ("dom_query", "dispatch", "verify"))


def test_no_use_of_model_confidence():
    auth = FakeAuthorization()
    router = HybridRouter(authorization=auth)
    base = observation(dom_candidates=[dom_cand(), dom_cand("d2", selector="#two")],
                       uia_candidates=[uia_cand()])
    scored = dict(base, model_confidence=0.999, confidence=0.999,
                  dom_candidates=[{**c, "confidence": 0.999, "score": 0.999}
                                  for c in base["dom_candidates"]])
    low_scored = dict(base, model_confidence=0.001, confidence=0.001,
                      dom_candidates=[{**c, "confidence": 0.001, "score": 0.001}
                                      for c in base["dom_candidates"]])
    for strategy in ("V", "S", "H", "A"):
        clean = router.decide(base, strategy=strategy)
        high = router.decide(scored, strategy=strategy)
        low = router.decide(low_scored, strategy=strategy)
        assert (clean.route, clean.requires_reauth, clean.uncertain) == (
            high.route, high.requires_reauth, high.uncertain)
        assert (clean.route, clean.requires_reauth, clean.uncertain) == (
            low.route, low.requires_reauth, low.uncertain)
        assert "confidence" not in clean.to_dict()
        assert "confidence" not in str(clean.to_dict())

    assert isinstance(router.decide(base, strategy="H"), RouteDecision)
