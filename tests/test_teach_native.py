"""Regression coverage for scoped demonstration evidence and skill lifecycle."""
import io
from types import SimpleNamespace

from PIL import Image
import pytest

from rivulet.integrations import dsh_teach as teach
from rivulet.integrations.teach_native import (
    NativeRecorder, classify_key, focused_target, masked_evidence, target_at,
)
from rivulet.vision.background import WindowObservation
from rivulet.stream.screen import ScreenFrame


def observation(elements, *, available=True, complete=True):
    output = io.BytesIO()
    Image.new("RGB", (100, 80), (255, 255, 255)).save(output, "JPEG")
    frame = ScreenFrame(jpeg=output.getvalue(), width=100, height=80,
                        phys_width=100, phys_height=80)
    return WindowObservation(frame, {"hwnd": 10, "pid": 20, "bounds": {
        "left": 10, "top": 20, "right": 110, "bottom": 100,
    }}, elements, uia_available=available, uia_complete=complete)


def control(**changes):
    return dict({"id": "1", "automation_id": "entry", "name": "Entry", "role": "Edit",
                 "bounds": {"left": 10, "top": 10, "right": 80, "bottom": 40},
                 "is_password": False, "sensitive": False, "focused": True}, **changes)


def test_evidence_masks_edit_fields_and_rejects_missing_uia():
    obs = observation([control()])
    data = masked_evidence(obs)
    image = Image.open(io.BytesIO(data))
    assert max(image.getpixel((40, 25))) < 60
    assert min(image.getpixel((95, 65))) > 200
    assert masked_evidence(observation([control()], available=False)) is None
    assert masked_evidence(observation([control()], complete=False)) is None
    assert focused_target(observation([control()], complete=False)) == {}
    assert target_at(observation([control()], complete=False), 20, 20) == {}
    assert focused_target(observation([control(is_password=True)]))["is_password"]
    assert focused_target(observation([control(), control(id="2")])) == {}
    assert target_at(observation([control()], available=False), 20, 20) == {}


def test_native_keyboard_requires_stable_non_sensitive_focus(monkeypatch):
    monkeypatch.setattr("rivulet.integrations.teach_native.time.sleep", lambda _: None)
    events = []
    current = observation([control(is_password=True)])
    desktop = SimpleNamespace(observe=lambda *_args, **_kwargs: current)
    recorder = NativeRecorder(desktop, {"hwnd": 10, "pid": 20},
                              lambda *args, **kwargs: events.append((args, kwargs)))
    recorder._last_observation = current
    recorder._process(("key", "text", None, 10.0, 20.0))
    assert not events
    current = observation([control()])
    recorder._process(("key", "text", None, 11.0, 21.0))
    assert not events
    recorder._process(("key", "text", None, 12.0, 22.0))
    assert events[0][0] == ("type", {"text": "{input_value}"})
    assert events[0][1]["uia"]["automation_id"] == "entry"
    assert "A" not in str(events[0][0])


def test_hook_classification_never_returns_printable_codes():
    assert classify_key(ord("A"), ()) == ("text", None)
    assert classify_key(ord("B"), ("shift",)) == ("text", None)
    assert classify_key(ord("A"), ("ctrl",)) == ("key", "ctrl+a")
    assert classify_key(ord("B"), ("ctrl",)) is None
    assert classify_key(0x10, ()) is None


def test_sensitive_container_blocks_child_target_and_focus():
    container = control(id="parent", name="", automation_id="", sensitive=True, focused=False)
    child = control(id="child", bounds={"left": 20, "top": 15, "right": 50, "bottom": 35})
    obs = observation([container, child])
    assert target_at(obs, 30, 20)["sensitive"] is True
    assert focused_target(obs) == {}
    assert target_at(observation([child]), 30, 20)["automation_id"] == "entry"


def test_native_text_becomes_required_skill_parameter():
    trajectory = {
        "source": "native",
        "observed_events": [{
            "action": "type", "ts": 1, "params": {"text": "{input_value}"},
            "uia": {"automation_id": "entry", "control_type": "Edit", "name": "Name"},
            "window": {"window_title": "Example"}, "observed": True,
        }],
    }
    skill = teach.extract_skill(trajectory, skill_id="Demo", goal="Enter a name")
    assert skill["parameters"]["input_1"]["required"]
    assert "default" not in skill["parameters"]["input_1"]
    assert skill["steps"][0]["parameters"]["text"] == "{{input_1}}"
    assert skill["steps"][0]["expectation"] == {"value_matches": "{{input_1}}"}


def test_disabled_skill_cannot_run_or_be_forged(tmp_path):
    skill = {
        "id": "Demo", "version": 1, "status": "draft", "parameters": {},
        "preconditions": [], "postconditions": [], "recovery": [], "evidence": [],
        "steps": [{"action": "click", "target": {"name": "Save"}, "confidence": 1,
                   "evidence": [], "expectation": {"window_title": "Saved"}}],
    }
    with pytest.raises(teach.CuaError):
        teach.save_skill(dict(skill, status="validated"), base_dir=tmp_path)
    teach.save_skill(skill, base_dir=tmp_path)
    teach.set_status("Demo", 1, "disabled", base_dir=tmp_path)
    with pytest.raises(teach.CuaError):
        teach.set_status("Demo", 1, "validated", base_dir=tmp_path)
    with pytest.raises(teach.CuaError):
        teach.trial_run("Demo", 1, executor=lambda *_a, **_k: pytest.fail("dispatched"),
                        resolver=lambda *_a, **_k: pytest.fail("resolved"), base_dir=tmp_path)


def test_strict_trial_preflights_all_steps(tmp_path):
    skill = {
        "id": "Demo", "version": 1, "status": "draft", "parameters": {},
        "preconditions": [], "postconditions": [], "recovery": [], "evidence": [],
        "steps": [{"action": "click", "target": {"name": "Next"}, "confidence": 1,
                   "evidence": [], "expectation": {"window_title": "Next"}},
                  {"action": "click", "target": {"name": "Save"}, "confidence": 1,
                   "evidence": [], "expectation": None}],
    }
    teach.save_skill(skill, base_dir=tmp_path)
    with pytest.raises(teach.CuaError, match="postcondition"):
        teach.trial_run("Demo", 1, executor=lambda *_a, **_k: pytest.fail("dispatched"),
                        resolver=lambda *_a, **_k: pytest.fail("resolved"),
                        base_dir=tmp_path, strict=True)


def test_disabling_registered_version_removes_host_entry(tmp_path):
    skill = {
        "id": "Demo", "version": 1, "status": "draft", "parameters": {},
        "preconditions": [], "postconditions": [], "recovery": [], "evidence": [],
        "steps": [{"action": "click", "target": {"name": "Save"}, "confidence": 1,
                   "evidence": [], "expectation": {"window_title": "Saved"}}],
    }
    teach.save_skill(skill, base_dir=tmp_path)
    teach.trial_run("Demo", 1, resolver=lambda *_a, **_k: {"resolved": True},
                    executor=lambda *_a, **_k: {"ok": True}, base_dir=tmp_path, strict=True)
    root = tmp_path / "host"
    teach.register_validated_skill("Demo", 1, base_dir=tmp_path, skills_root=root)
    assert (root / "Demo" / "SKILL.md").is_file()
    teach.set_status("Demo", 1, "disabled", base_dir=tmp_path)
    assert not (root / "Demo" / "SKILL.md").exists()
    assert (root / "Demo" / "SKILL.disabled-v1.md").is_file()
