"""Headless, deterministic tests for Rivulet Teach (Phase 3)."""
from __future__ import annotations

import base64
import io
import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from rivulet.integrations import cua_schema, dsh_teach as teach
from rivulet.skill_loader import discover_skills, load_skill as load_host_skill


def jpeg(color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 24), color).save(buf, format="JPEG")
    return buf.getvalue()


class FakeClock:
    def __init__(self, wall: float = 1000.0, mono: float = 10.0, step: float = 0.25):
        self.wall, self.mono, self.step = wall, mono, step

    def __call__(self) -> tuple[float, float]:
        self.wall += self.step
        self.mono += self.step
        return self.wall, self.mono


def ctx(**kwargs):
    defaults = dict(
        hwnd=42, pid=7, exe_path="C:/Apps/Demo.exe", app_identity="Demo.exe",
        window_title="Demo - Login", rect=(10, 20, 810, 620), dpi=96,
        verified=True, control_type="Edit", automation_id="UserName",
        name="User name", is_password=False, sensitive=False,
        patterns=("ValuePattern",),
    )
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


class FakeProvider:
    def __init__(self, foreground=None, by_point=None):
        self.foreground = foreground or ctx()
        self.by_point = by_point or {}

    def foreground_context(self):
        return self.foreground

    def context_at(self, x, y):
        return self.by_point.get((x, y), self.foreground)


class FakeCapture:
    def __init__(self):
        self.calls = 0

    def __call__(self, *, seq=0, label=""):
        self.calls += 1
        return jpeg((40 + (seq % 3) * 60, 80, 120))


class FakeFfmpegRunner:
    def __init__(self, scene_frames: int = 3, fps_frames: int = 2,
                 scene_times=(0.0, 0.8, 2.4), fps_times=(0.0, 1.0)):
        self.scene_frames = scene_frames
        self.fps_frames = fps_frames
        self.scene_times = scene_times
        self.fps_times = fps_times
        self.calls: list[list[str]] = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(list(cmd))
        pattern = next(arg for arg in cmd if "%" in arg)
        out_dir = Path(pattern).parent
        is_scene = "gt(scene" in " ".join(cmd)
        count = self.scene_frames if is_scene else self.fps_frames
        times = self.scene_times if is_scene else self.fps_times
        prefix = "scene" if is_scene else "fps"
        lines = []
        for i in range(count):
            name = f"{prefix}_{i + 1}.jpg" if is_scene else f"{prefix}_{i + 1:06d}.jpg"
            (out_dir / name).write_bytes(jpeg((i * 45 % 255, 30, 90)))
            lines.append(f"[Parsed_showinfo_0 @ 0x1] n: {i:3d} pts_time:{times[i]:.6f} pos: 1024")
        return SimpleNamespace(returncode=0, stdout="", stderr="\n".join(lines))


def make_native_recording(tmp_path: Path):
    password_ctx = ctx(control_type="Password", automation_id="PasswordBox",
                       name="Password", is_password=True, sensitive=True)
    provider = FakeProvider(
        foreground=ctx(),
        by_point={(300, 200): password_ctx},
    )
    capture = FakeCapture()
    clock = FakeClock()
    rec = teach.start_recording(
        "demo-session", "Log in with password=hunter2",
        provider=provider, capture=capture, base_dir=tmp_path, clock=clock,
    )
    teach.record_input("click", {"x": 120, "y": 60},
                       before_frame=jpeg((10, 10, 10)), after_frame=jpeg((20, 20, 20)))
    teach.record_input("type", {"text": "alice"},
                       before_frame=jpeg((20, 20, 20)), after_frame=jpeg((30, 30, 30)))
    teach.record_input("type", {"text": "S3cr3tP@ss!"},
                       uia=password_ctx, sensitive=True)
    teach.record_input("type", {"text": "card 4111 1111 1111 1111"},
                       before_frame=jpeg((30, 30, 30)), after_frame=jpeg((40, 40, 40)))
    return teach.stop_recording()


# ── Native recording ──────────────────────────────────────────────────
def test_native_recording_timestamps_uia_keyframes_and_redaction(tmp_path):
    rec = make_native_recording(tmp_path)
    assert rec["schema_version"] == cua_schema.SCHEMA_VERSION
    assert rec["source"] == "native"
    assert Path(rec["path"]).is_file()
    assert Path(rec["path"]).parent == tmp_path / "recordings"
    assert json.loads(Path(rec["path"]).read_text(encoding="utf-8"))["session_id"] == "demo-session"

    events = rec["events"]
    assert len(events) == 4
    assert all(e["ts"] > 0 and isinstance(e["monotonic"], float) for e in events)
    assert [e["monotonic"] for e in events] == sorted(e["monotonic"] for e in events)
    assert events[0]["window"]["window_title"] == "Demo - Login"
    assert events[0]["uia"]["automation_id"] == "UserName"
    assert events[0]["uia"]["control_type"] == "Edit"
    assert events[0]["uia"]["name"] == "User name"
    assert events[0]["before_frame"] and events[0]["after_frame"]
    assert base64.b64decode(events[0]["after_frame"]).startswith(b"\xff\xd8")

    password_event = events[2]
    assert password_event["uia"]["is_password"] is True
    assert password_event["params"]["text"] == teach._REDACTED
    assert password_event["before_frame"] is None and password_event["after_frame"] is None
    assert events[3]["params"]["text"] == "card [REDACTED]"
    assert rec["redactions"]

    raw = Path(rec["path"]).read_text(encoding="utf-8")
    for secret in ("hunter2", "S3cr3tP@ss!", "4111 1111 1111 1111"):
        assert secret not in raw


def test_recording_active_guard(tmp_path):
    teach.start_recording("active", "goal", base_dir=tmp_path, clock=FakeClock())
    with pytest.raises(cua_schema.CuaError) as exc:
        teach.start_recording("second", "goal", base_dir=tmp_path, clock=FakeClock())
    assert exc.value.code == "RECORDING_ACTIVE"
    teach.stop_recording()
    with pytest.raises(cua_schema.CuaError):
        teach.stop_recording()


# ── Video import ──────────────────────────────────────────────────────
def test_video_import_adaptive_scene_sampling_and_timestamps(tmp_path, monkeypatch):
    monkeypatch.setenv("RIVULET_FFMPEG", "C:/fake/ffmpeg.exe")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    runner = FakeFfmpegRunner()
    result = teach.import_video(str(tmp_path / "demo.mp4"),
                                output_dir=tmp_path / "frames", runner=runner)
    assert result["source"] == "video"
    assert result["sampling"]["mode"] == "scene"
    cmd = runner.calls[0]
    assert "select='eq(n,0)+gt(scene,0.15)'" in " ".join(cmd)
    assert "-fps_mode" in cmd and "vfr" in cmd
    assert "-frame_pts" in cmd and "1" in cmd
    assert "showinfo" in " ".join(cmd)

    frames = result["frames"]
    assert [f["source_ts"] for f in frames] == [0.0, 0.8, 2.4]
    assert [f["ts"] for f in frames] == [0.0, 0.8, 2.4]
    assert all(f["image"] for f in frames)
    assert frames[1]["before_frame"] == frames[0]["image"]
    assert frames[1]["after_frame"] == frames[1]["image"]
    assert len(result["state_transitions"]) == 3
    assert result["state_transitions"][2]["before_ts"] == 0.8
    assert result["mouse_trajectory"]["inferred"] is True
    assert result["mouse_trajectory"]["observed"] is False
    assert result["mouse_trajectory"]["points"] == []
    assert result["inferred_events"] == []
    assert not any(e.get("action") in {"type", "key", "click", "move"}
                   for e in result["observed_events"])
    assert all("x" not in e and "y" not in e for e in result["observed_events"])
    assert len(result["ambiguous_steps"]) == 3


def test_video_import_fps_fallback_and_missing_ffmpeg(tmp_path, monkeypatch):
    monkeypatch.setenv("RIVULET_FFMPEG", "ffmpeg-fake")
    runner = FakeFfmpegRunner(scene_frames=0, fps_frames=2, fps_times=(0.0, 1.0))
    result = teach.import_video(str(tmp_path / "demo.mp4"),
                                output_dir=tmp_path / "frames", runner=runner,
                                fallback_fps=1.0)
    assert result["sampling"]["mode"] == "fps"
    assert len(result["frames"]) == 2
    fallback_cmd = runner.calls[-1]
    assert "fps=1.0" in " ".join(fallback_cmd)
    assert "-fps_mode" in fallback_cmd and "vfr" in fallback_cmd
    assert "showinfo" in " ".join(fallback_cmd)

    monkeypatch.delenv("RIVULET_FFMPEG", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(cua_schema.CuaError) as exc:
        teach.import_video(str(tmp_path / "demo.mp4"), output_dir=tmp_path / "frames")
    assert exc.value.code == "FFMPEG_UNAVAILABLE"


# ── Trajectories ──────────────────────────────────────────────────────
def test_native_trajectory_separation_and_image_batch(tmp_path):
    traj = teach.build_trajectory(make_native_recording(tmp_path))
    assert traj["schema_version"] == cua_schema.SCHEMA_VERSION
    assert traj["source"] == "native"
    assert len(traj["observed_events"]) == 4
    assert len(traj["inferred_events"]) == 4
    assert all(e["observed"] is True and e.get("evidence") for e in traj["observed_events"])
    assert all(0 <= e["confidence"] <= 1 and e.get("reason") and e.get("evidence")
               for e in traj["inferred_events"])
    assert len(traj["state_transitions"]) == 4
    assert isinstance(traj["redactions"], list)

    batch = teach.ordered_image_batch(traj)
    assert batch
    assert all(b["type"] == "image" and b["image_url"]["url"].startswith("data:image/jpeg;base64,")
               for b in batch)
    assert [b["source_ts"] for b in batch] == sorted(b["source_ts"] for b in batch)


def test_video_trajectory_keyboard_inferences_only_in_inferred_events(tmp_path):
    runner = FakeFfmpegRunner()
    imported = teach.import_video(
        str(tmp_path / "demo.mp4"), output_dir=tmp_path / "frames", runner=runner,
        inferred_events=[{
            "action": "key", "ts": 0.8, "confidence": 0.22,
            "reason": "text appears after frame change; keys not observable in plain video",
            "evidence": [{"kind": "frame_change", "ts": 0.8}],
        }],
    )
    traj = teach.build_video_trajectory(imported)
    assert traj["source"] == "video"
    assert all(e.get("type") == "frame" for e in traj["observed_events"])
    assert not any(e.get("action") in {"key", "type", "click"} for e in traj["observed_events"])
    keyboard = [e for e in traj["inferred_events"] if e["action"] == "key"]
    assert len(keyboard) == 1
    assert keyboard[0]["inferred"] is True and keyboard[0]["observed"] is False
    assert 0 < keyboard[0]["confidence"] < 1
    assert keyboard[0]["evidence"][0]["ts"] == 0.8
    assert keyboard[0].get("keys") is None and keyboard[0].get("text") is None
    assert all("x" not in e for e in traj["inferred_events"])
    assert traj["ambiguous_steps"]

    batch = teach.ordered_image_batch(traj)
    assert len(batch) == 3
    assert [b["source_ts"] for b in batch] == [0.0, 0.8, 2.4]


# ── Skill extraction ──────────────────────────────────────────────────
def test_extract_skill_semantic_targets_and_validation(tmp_path):
    traj = teach.build_trajectory(make_native_recording(tmp_path))
    skill = teach.extract_skill(
        traj, skill_id="DemoLogin", goal="Log in to Demo",
        parameters={"username": {"default": "alice"}},
    )
    assert cua_schema.validate_skill(skill) == []
    assert skill["status"] == "draft"
    assert skill["version"] == 1
    first = skill["steps"][0]
    assert first["target"]["automation_id"] == "UserName"
    assert first["target"]["control_type"] == "Edit"
    assert first["target"]["name"] == "User name"
    assert first["target"]["window_title"] == "Demo - Login"
    assert first["target"]["app"] == "Demo.exe"
    assert "x" not in first["target"] and "y" not in first["target"]
    assert first["coordinate_hint"] == {"x": 120, "y": 60, "reference_only": True}
    assert skill["steps"][1]["parameters"]["text"] == "{{username}}"
    assert skill["postconditions"] and skill["recovery"] and skill["evidence"]


def test_extract_skill_from_video_does_not_fabricate_input(tmp_path):
    imported = teach.import_video(
        str(tmp_path / "demo.mp4"), output_dir=tmp_path / "frames",
        runner=FakeFfmpegRunner(),
    )
    skill = teach.extract_skill(teach.build_video_trajectory(imported),
                                skill_id="VideoDemo", goal="Demonstrated flow")
    assert cua_schema.validate_skill(skill) == []
    assert all(step["action"] == "verify" for step in skill["steps"])
    assert not any(step["action"] in {"click", "type", "key"} for step in skill["steps"])
    assert all(step["coordinate_hint"] is None for step in skill["steps"])
    assert skill["ambiguous_steps"]


# ── Registry & statuses ───────────────────────────────────────────────
def test_registry_statuses_and_validated_version_immutability(tmp_path):
    skill = teach.extract_skill(
        teach.build_trajectory(make_native_recording(tmp_path / "rec")),
        skill_id="RegistryDemo", goal="Demo",
    )
    teach.save_skill(skill, base_dir=tmp_path)
    assert teach.load_skill("RegistryDemo", 1, base_dir=tmp_path)["status"] == "draft"
    with pytest.raises(cua_schema.CuaError):
        teach.set_status("RegistryDemo", 1, "validated", base_dir=tmp_path)
    assert teach._promote_validated("RegistryDemo", 1, tmp_path)["status"] == "validated"
    with pytest.raises(cua_schema.CuaError) as exc:
        teach.set_status("RegistryDemo", 1, "draft", base_dir=tmp_path)
    assert exc.value.code == "SKILL_INVALID"

    modified = dict(skill, status="validated", goal="tampered")
    with pytest.raises(cua_schema.CuaError):
        teach.save_skill(modified, base_dir=tmp_path)
    assert teach.load_skill("RegistryDemo", 1, base_dir=tmp_path)["goal"] == "Demo"

    assert teach.next_version("RegistryDemo", base_dir=tmp_path) == 2
    v2 = dict(skill, version=2, status="draft", goal="Demo v2")
    teach.save_skill(v2, base_dir=tmp_path)
    teach.set_status("RegistryDemo", 2, "disabled", base_dir=tmp_path)
    listed = teach.list_skills(base_dir=tmp_path)
    assert [(s["version"], s["status"]) for s in listed] == [(1, "validated"), (2, "disabled")]


# ── Trial run ─────────────────────────────────────────────────────────
def test_trial_run_semantic_regrounding_and_failure_creates_new_version(tmp_path):
    skill = teach.extract_skill(
        teach.build_trajectory(make_native_recording(tmp_path / "rec")),
        skill_id="TrialDemo", goal="Login",
    )
    teach.save_skill(skill, base_dir=tmp_path)
    executed = []

    def resolver(target, *, coordinate_hint=None, step=None, skill=None):
        assert target["automation_id"] in {"UserName", teach._REDACTED}
        if target["automation_id"] == "UserName":
            assert target["control_type"] == "Edit"
        if coordinate_hint is not None:
            assert coordinate_hint["reference_only"] is True
        return {"resolved": True, "x": 640, "y": 480, "method": "semantic"}

    def executor(action, params, *, step=None):
        executed.append((action, params["x"], params["y"]))
        return {"ok": True, "evidence": {"action": action}}

    ok_run = teach.trial_run("TrialDemo", 1, executor=executor,
                             resolver=resolver, base_dir=tmp_path)
    assert ok_run["ok"] is True and ok_run["status"] == "validated"
    assert executed == [
        ("click", 640, 480), ("type", 640, 480),
        ("type", 640, 480), ("type", 640, 480),
    ]
    assert teach.load_skill("TrialDemo", 1, base_dir=tmp_path)["status"] == "validated"

    def broken_resolver(target, **kwargs):
        return {"resolved": False, "reason": "target missing in live window"}

    fail_run = teach.trial_run("TrialDemo", 1, executor=executor,
                               resolver=broken_resolver, base_dir=tmp_path)
    assert fail_run["ok"] is False and fail_run["status"] == "draft"
    assert fail_run["failure"]["step_index"] == 0
    assert fail_run["suggested_version"] == 2
    assert teach.load_skill("TrialDemo", 1, base_dir=tmp_path)["status"] == "validated"
    new_draft = teach.load_skill("TrialDemo", 2, base_dir=tmp_path)
    assert new_draft["status"] == "draft" and new_draft["version"] == 2


# ── Host registration ─────────────────────────────────────────────────
def test_register_validated_skill_rejects_draft_accepts_validated(tmp_path):
    skill = teach.extract_skill(
        teach.build_trajectory(make_native_recording(tmp_path / "rec")),
        skill_id="HostDemo", goal="Demonstrate registration",
    )
    teach.save_skill(skill, base_dir=tmp_path)
    host_calls = []
    with pytest.raises(cua_schema.CuaError) as exc:
        teach.register_validated_skill("HostDemo", 1, base_dir=tmp_path,
                                       skills_root=tmp_path / "host_skills",
                                       host=host_calls.append)
    assert exc.value.code == "SKILL_INVALID"
    assert not host_calls

    teach._promote_validated("HostDemo", 1, tmp_path)
    registered = teach.register_validated_skill(
        "HostDemo", 1, base_dir=tmp_path,
        skills_root=tmp_path / "host_skills", host=host_calls.append,
    )
    assert registered["status"] == "validated"
    assert len(host_calls) == 1 and host_calls[0]["name"] == "HostDemo"
    root = tmp_path / "host_skills"
    assert (root / "HostDemo" / "SKILL.md").is_file()
    assert (root / "HostDemo" / "descriptor.json").is_file()
    assert "hostdemo" in discover_skills((root,))
    _, body = load_host_skill("HostDemo", (root,))
    assert "UserName" in body


# ── Prompt contract ───────────────────────────────────────────────────
def test_demo_understanding_prompt_exact():
    assert teach.DEMO_UNDERSTANDING_PROMPT == (
        "Infer the demonstrated goal from ordered frames and recorded events. "
        "Extract meaningful state transitions with action, semantic target, precondition, "
        "expected postcondition, evidence timestamps and confidence. "
        "Separate observed events from inferred events. Parameterize variable inputs. "
        "Mark ambiguous steps for validation. Produce a structured reusable skill, "
        "not a coordinate replay. Never invent missing operations."
    )
