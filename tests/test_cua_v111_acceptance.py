"""End-to-end acceptance coverage for CUA v1.1.1 using deterministic fakes.

These tests exercise the same short flow as the Windows manual acceptance
(Notepad -> type -> save -> verify, plus pause/resume and cancellation) without
taking over the developer's interactive desktop. They also record process /
executor reuse counts for the persistent worker vs spawn-per-action paths.
"""
from __future__ import annotations

import io
import json
import time
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from rivulet.integrations.dsh_lease import DesktopLease
from rivulet.integrations.dsh_perception import ObservationRing
from rivulet.integrations.dsh_state import TaskStateStore
from rivulet.integrations.dsh_worker import DshWorker, WorkerContext
from rivulet.stream.screen import ScreenFrame
from rivulet.vision.uia_context import DesktopTrustedContext


def _frame(color=(255, 255, 255)):
    img = Image.new("RGB", (100, 50), color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return ScreenFrame(jpeg=buf.getvalue(), width=100, height=50,
                       phys_width=200, phys_height=100, ts=0.0)


class ScriptedSource:
    def __init__(self, frames=None):
        self.frames = list(frames or [_frame(), _frame((0, 0, 0)), _frame((40, 40, 40))])
        self.index = 0
        self.calls = 0

    def __call__(self):
        frame = self.frames[self.index % len(self.frames)]
        self.index += 1
        self.calls += 1
        return frame


class RecordingExecutor:
    def __init__(self):
        self.calls = []

    def execute(self, cmd, mapper):
        self.calls.append((cmd.name, dict(cmd.args)))
        return {"ok": True, "action": cmd.name, "detail": "accepted"}


class ScriptedProvider:
    def __init__(self, hwnd=101, title="Untitled - Notepad"):
        self.hwnd = hwnd
        self.title = title

    def foreground_context(self):
        return DesktopTrustedContext(
            hwnd=self.hwnd, pid=4242, process_created_at=1.0,
            exe_path="C:/Windows/System32/notepad.exe",
            app_identity="notepad.exe", window_title=self.title,
            rect=(0, 0, 800, 600), dpi=96, control_type="Edit",
            automation_id="NotepadEdit", control_name="Text Editor",
            verified=True, reason="",
        )

    def context_at(self, px, py):
        return self.foreground_context()


def _worker(tmp_path, monkeypatch, *, frames=None, provider=None):
    monkeypatch.setattr("rivulet.stream.screen.screen_size", lambda: (200, 100))
    now = {"t": 1000.0, "input": 1000.0}
    released = []
    source = ScriptedSource(frames)
    executor = RecordingExecutor()
    factory_calls = []

    def factory():
        factory_calls.append(1)
        return executor

    lease = DesktopLease(
        tmp_path / "lease.json", clock=lambda: now["t"],
        sleep=lambda s: now.__setitem__("t", now["t"] + s),
        physical_input_probe=lambda: now["input"],
        emergency_paused=lambda: False,
        act_release=lambda: released.append("keys"),
        mouse_cleanup=lambda button: released.append(f"mouse:{button}"),
    )
    perception = ObservationRing(
        capture=source, clock=lambda: now["t"],
        sleep=lambda s: now.__setitem__("t", now["t"] + s),
        provider=provider or ScriptedProvider(),
    )
    context = WorkerContext(
        capture=source, executor_factory=factory, lease=lease,
        state=TaskStateStore(tmp_path / "runs", clock=lambda: now["t"]),
        perception=perception, clock=lambda: now["t"],
        sleep=lambda s: now.__setitem__("t", now["t"] + s),
        owner="dsh-acceptance", session_id="sess-1", run_id="run-notepad",
        heartbeat_s=0.01,
    )
    worker = DshWorker(context, output_stream=io.StringIO())
    return {"worker": worker, "context": context, "lease": lease,
            "perception": perception, "source": source, "executor": executor,
            "factory_calls": factory_calls, "now": now, "released": released}


def _req(method, params=None, rid="r"):
    return {"type": "request", "request_id": rid, "method": method,
            "params": params or {}}


def test_notepad_flow_pause_stale_and_cancel_cleanup(tmp_path, monkeypatch):
    env = _worker(tmp_path, monkeypatch)
    worker = env["worker"]
    saved = tmp_path / "note.txt"
    saved.write_text("hello", encoding="utf-8")

    assert worker.handle_request(_req("lease", {"op": "acquire"}))["code"] == "OK"
    obs = worker.handle_request(_req("observe", rid="o1"))
    token = obs["observation"]["token"]
    assert token.startswith("obs1.")

    # Click -> type -> save -> verify expectation (file exists).
    click = worker.handle_request(_req("action", {
        "action": "click", "x": 20, "y": 20, "observation_token": token,
    }, rid="a1"))
    assert click["status"] in {"VERIFIED", "UNKNOWN"}
    token = click["observation"]["token"]
    typed = worker.handle_request(_req("action", {
        "action": "type", "text": "hello", "observation_token": token,
    }, rid="a2"))
    assert typed["status"] in {"VERIFIED", "UNKNOWN"}
    token = typed["observation"]["token"]
    saved_action = worker.handle_request(_req("action", {
        "action": "key", "keys": "ctrl+s", "observation_token": token,
    }, rid="a3"))
    assert saved_action["status"] in {"VERIFIED", "UNKNOWN"}
    verified = worker.handle_request(_req("verify", {
        "expectation": {"file_exists": str(saved)},
    }, rid="v1"))
    assert verified["status"] == "VERIFIED"
    assert [call[0] for call in env["executor"].calls] == ["click", "type", "key"]
    assert len(env["factory_calls"]) == 1

    # A window switch invalidates grounding: fresh observation, no dispatch.
    env["perception"].provider.hwnd = 999
    stale = worker.handle_request(_req("action", {
        "action": "click", "x": 20, "y": 20, "observation_token": token,
    }, rid="a4"))
    assert stale["code"] == "STALE_OBSERVATION"
    assert stale["status"] == "NOT_EXECUTED"
    assert stale["observation"]["token"].startswith("obs1.")
    assert len(env["executor"].calls) == 3

    # Physical input pauses the lease before the next dispatch.
    env["now"]["input"] = env["now"]["t"] + 1.0
    assert worker.handle_request(_req("lease", {"op": "status"}))["lease"]["paused"] is True
    paused = worker.handle_request(_req("action", {
        "action": "click", "x": 20, "y": 20,
        "observation_token": stale["observation"]["token"],
    }, rid="a5"))
    assert paused["code"] == "LEASE_PAUSED" and paused["status"] == "NOT_EXECUTED"
    assert len(env["executor"].calls) == 3

    # Cancellation / shutdown releases input state and the lease.
    env["context"].shutdown()
    assert "keys" in env["released"]
    assert env["lease"].status()["owner"] in ("", None)


def test_skill_trial_regrounds_at_different_window_positions(tmp_path, monkeypatch):
    from rivulet.integrations.dsh_teach import (
        extract_skill, list_skills, save_skill, trial_run,
    )

    env = _worker(tmp_path, monkeypatch)
    worker = env["worker"]
    frames = [_frame(), _frame((0, 0, 0)), _frame((10, 10, 10)), _frame((30, 30, 30))]
    env["source"].frames = frames
    env["source"].index = 0
    recording = worker.handle_request(_req("teach", {
        "op": "start", "session_id": "sess-1", "goal": "Open editor",
        "base_dir": str(tmp_path / "teach"),
    }))["recording"]
    worker.handle_request(_req("teach", {"op": "record_input", "action": "click",
                                         "params": {"x": 20, "y": 20}}))
    stopped = worker.handle_request(_req("teach", {"op": "stop"}))["recording"]
    from rivulet.integrations.dsh_teach import build_trajectory
    skill = extract_skill(build_trajectory(stopped), skill_id="editor_click",
                          goal="Open editor")
    skill["steps"][0]["postconditions"] = []
    save_skill(skill, base_dir=tmp_path / "teach")

    results = []
    for index, (left, top, x, y) in enumerate(((0, 0, 20, 20), (340, 180, 40, 35))):
        def resolver(target, coordinate_hint=None, _left=left, _top=top,
                     _x=x, _y=y, **_kwargs):
            return {"resolved": True, "x": _x, "y": _y,
                    "live_window": [_left, _top, _left + 800, _top + 600]}

        outcome = trial_run(
            "editor_click", 1, executor=env["worker"]._live_skill_executor(),
            resolver=resolver, base_dir=tmp_path / "teach",
            parameters={"note": f"trial-{index}"},
        )
        results.append(outcome)
    assert all(r["ok"] for r in results), [r["failure"] for r in results]
    assert len(list_skills(base_dir=tmp_path / "teach")) == 1
