"""Headless deterministic tests for the persistent DSH JSONL worker."""
import io
import json
import threading
from unittest.mock import patch

from PIL import Image

from rivulet.integrations.dsh_lease import DesktopLease
from rivulet.integrations.dsh_perception import Observation, ObservationRing
from rivulet.integrations.dsh_state import TaskStateStore
from rivulet.integrations.dsh_worker import DshWorker, WorkerContext
from rivulet.stream.screen import ScreenFrame
from rivulet.vision.uia_context import DesktopTrustedContext


class FakeProvider:
    def __init__(self, hwnd=0):
        self.hwnd = hwnd

    def foreground_context(self):
        return DesktopTrustedContext(verified=False, reason="CONTEXT_UNKNOWN",
                                     hwnd=self.hwnd)

    def context_at(self, px, py):
        return self.foreground_context()


def make_frame(color=(255, 255, 255), size=(100, 50), phys=(200, 100)):
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return ScreenFrame(jpeg=buf.getvalue(), width=size[0], height=size[1],
                       phys_width=phys[0], phys_height=phys[1], ts=0.0)


WHITE, BLACK = make_frame(), make_frame((0, 0, 0))


class FrameSource:
    def __init__(self, frames=None):
        self.frames = list(frames or [WHITE, BLACK])
        self.calls = 0

    def __call__(self):
        frame = self.frames[min(self.calls, len(self.frames) - 1)]
        self.calls += 1
        return frame

    def reset(self, frames):
        self.frames = list(frames)
        self.calls = 0


class FakeExecutor:
    def __init__(self, *, ok=True, error=None):
        self.calls = []
        self.ok = ok
        self.error = error

    def execute(self, cmd, mapper):
        self.calls.append((cmd.name, dict(cmd.args), mapper))
        if self.error:
            raise RuntimeError(self.error)
        return {"ok": self.ok, "action": cmd.name,
                "detail": "ok" if self.ok else "dispatch failed"}


class Sink:
    def __init__(self):
        self.lines = []
        self.lock = threading.Lock()

    def write(self, text):
        with self.lock:
            self.lines.append(text)
        return len(text)

    def flush(self):
        pass

    def messages(self):
        with self.lock:
            return [json.loads(line) for line in self.lines if line.strip()]


def build(tmp_path, monkeypatch, *, heartbeat_s=0.02, executor=None):
    monkeypatch.setattr("rivulet.stream.screen.screen_size", lambda: (200, 100))
    state = {"now": 1000.0, "input": 1000.0, "emergency": False}
    released = []
    frames = FrameSource()
    executor = executor or FakeExecutor()
    lease = DesktopLease(
        tmp_path / "dsh_lease.json", clock=lambda: state["now"],
        sleep=lambda s: state.__setitem__("now", state["now"] + s),
        physical_input_probe=lambda: state["input"],
        emergency_paused=lambda: state["emergency"],
        act_release=lambda: released.append("keys"),
        mouse_cleanup=lambda button: released.append(f"mouse:{button}"),
    )
    store = TaskStateStore(tmp_path / "dsh_runs", clock=lambda: state["now"])
    perception = ObservationRing(
        capture=frames, clock=lambda: state["now"],
        sleep=lambda s: state.__setitem__("now", state["now"] + s),
        provider=FakeProvider(),
    )
    context = WorkerContext(
        capture=frames, executor=executor, lease=lease, state=store,
        perception=perception, clock=lambda: state["now"],
        sleep=lambda s: state.__setitem__("now", state["now"] + s),
        owner="owner-a", session_id="sess-a", run_id="run-1",
        heartbeat_s=heartbeat_s,
    )
    sink = Sink()
    worker = DshWorker(context, output_stream=sink)
    return dict(worker=worker, context=context, frames=frames,
                executor=executor, lease=lease, store=store,
                perception=perception, state=state, released=released, sink=sink)


def request(method, params=None, rid="req-1"):
    return {"type": "request", "request_id": rid, "method": method,
            "params": params or {}}


def fresh_token(env):
    return env["perception"].observe().token


def test_hello_and_protocol_negotiation(tmp_path, monkeypatch):
    env = build(tmp_path, monkeypatch)
    worker = env["worker"]
    stream = io.StringIO("\n".join([
        json.dumps({"type": "hello", "protocol": 1}),
        json.dumps({"type": "hello", "protocol": 2}),
        json.dumps(request("ping", rid="p-1")),
        json.dumps(request("shutdown", rid="bye-1")),
    ]))
    worker.input_stream = stream
    assert worker.run() == 0
    messages = env["sink"].messages()
    hello = messages[0]
    assert set(hello) == {"type", "protocol", "version", "capabilities"}
    assert hello["type"] == "hello" and hello["protocol"] == 1 and hello["version"] == "1.5.1"
    assert messages[1]["code"] == "OK" and messages[1]["version"] == "1.5.1"
    assert messages[2]["code"] == "WORKER_ERROR"
    assert messages[3]["request_id"] == "p-1" and messages[3]["pong"] is True
    assert messages[4]["request_id"] == "bye-1"
    assert messages[4]["type"] == "response" and messages[4]["status"] == "NOT_EXECUTED"
    assert env["released"] == ["keys"]
    assert env["lease"].status()["held"] is False


def test_heartbeat_while_alive(tmp_path, monkeypatch):
    env = build(tmp_path, monkeypatch, heartbeat_s=0.01)
    env["context"].start_heartbeat()
    import time
    time.sleep(0.05)
    env["context"].stop_heartbeat()
    beats = [m for m in env["sink"].messages() if m["type"] == "heartbeat"]
    assert len(beats) >= 2
    assert all("ts" in b for b in beats)


def test_stale_observation_returns_fresh_screenshot_without_dispatch(tmp_path, monkeypatch):
    env = build(tmp_path, monkeypatch)
    worker = env["worker"]
    token = fresh_token(env)
    env["state"]["now"] += 20.0  # token expired
    resp = worker.handle_request(request("action", {
        "action": "click", "x": 10, "y": 10, "observation_token": token,
    }, rid="stale-1"))
    assert resp["request_id"] == "stale-1"
    assert resp["code"] == "STALE_OBSERVATION"
    assert resp["status"] == "NOT_EXECUTED"
    assert resp["details"]["token_reason"] == "STALE_OBSERVATION"
    assert resp["observation"]["image"]
    assert resp["observation"]["token"].startswith("obs1.")
    assert env["executor"].calls == []


def test_invalid_params_never_dispatch(tmp_path, monkeypatch):
    env = build(tmp_path, monkeypatch)
    cases = [
        ({"action": "click", "x": float("nan"), "y": 10}, "INVALID_PARAMETERS"),
        ({"action": "click", "x": 999, "y": 10}, "INVALID_PARAMETERS"),
        ({"action": "scroll", "x": 10, "y": 10, "clicks": 0}, "INVALID_PARAMETERS"),
        ({"action": "scroll", "x": 10, "y": 10, "clicks": 99}, "INVALID_PARAMETERS"),
        ({"action": "type", "text": ""}, "INVALID_PARAMETERS"),
        ({"action": "type", "text": "a\x00b"}, "INVALID_PARAMETERS"),
        ({"action": "key", "keys": "win+l"}, "BLOCKED_POLICY"),
        ({"action": "key", "keys": "ctrl+alt+shift+f12"}, "BLOCKED_POLICY"),
        ({"action": "shell"}, "UNSUPPORTED_ACTION"),
    ]
    for idx, (params, expected) in enumerate(cases):
        token = fresh_token(env)
        params["observation_token"] = token
        resp = env["worker"].handle_request(
            request("action", params, rid=f"bad-{idx}"))
        assert resp["code"] == expected, (params, resp)
        assert resp["status"] == "NOT_EXECUTED"
        assert resp["request_id"] == f"bad-{idx}"
    assert env["executor"].calls == []


def test_verified_action_records_state_and_fresh_observation(tmp_path, monkeypatch):
    env = build(tmp_path, monkeypatch)
    env["lease"].acquire("owner-a", "sess-a", "run-1")
    token = fresh_token(env)
    env["frames"].reset([BLACK])
    resp = env["worker"].handle_request(request("action", {
        "action": "click", "x": 15, "y": 15, "observation_token": token,
    }))
    assert resp["status"] == "VERIFIED"
    assert resp["code"] == "OK"
    assert resp["observation"]["token"].startswith("obs1.")
    assert resp["observation_token"] != token
    assert len(env["executor"].calls) == 1
    run = env["store"].load("run-1")
    assert len(run["verified_steps"]) == 1
    assert run["verified_steps"][0]["status"] == "VERIFIED"


def test_unknown_postcondition_does_not_claim_success(tmp_path, monkeypatch):
    env = build(tmp_path, monkeypatch)
    env["lease"].acquire("owner-a", "sess-a", "run-1")
    token = fresh_token(env)
    env["frames"].reset([WHITE])  # no visual change
    resp = env["worker"].handle_request(request("action", {
        "action": "click", "x": 15, "y": 15, "observation_token": token,
    }))
    assert resp["status"] == "UNKNOWN"
    assert resp["details"]["verification"]["status"] == "UNKNOWN"
    assert resp["observation"]["image"]
    assert len(env["executor"].calls) == 1
    run = env["store"].load("run-1")
    assert run["verified_steps"] == []
    assert run["pending_actions"][-1]["status"] == "UNKNOWN"


def test_dispatch_exception_is_unknown_and_never_replayed(tmp_path, monkeypatch):
    executor = FakeExecutor(error="pyautogui boom")
    env = build(tmp_path, monkeypatch, executor=executor)
    env["lease"].acquire("owner-a", "sess-a", "run-1")
    token = fresh_token(env)
    resp = env["worker"].handle_request(request("action", {
        "action": "click", "x": 15, "y": 15, "observation_token": token,
    }))
    assert resp["status"] == "UNKNOWN"
    assert resp["code"] == "DISPATCH_FAILED"
    assert resp["observation"]["image"]
    assert len(executor.calls) == 1


def test_attachment_failure_does_not_change_action_status(tmp_path, monkeypatch):
    env = build(tmp_path, monkeypatch)
    env["lease"].acquire("owner-a", "sess-a", "run-1")
    token = fresh_token(env)
    env["frames"].reset([BLACK])
    with patch.object(Observation, "as_dict", side_effect=RuntimeError("bad jpeg")):
        resp = env["worker"].handle_request(request("action", {
            "action": "click", "x": 15, "y": 15, "observation_token": token,
        }))
    assert resp["status"] == "VERIFIED"
    assert resp["details"]["attachment_error"] == "bad jpeg"


def test_lease_methods_gate_input_actions(tmp_path, monkeypatch):
    env = build(tmp_path, monkeypatch)
    worker, lease = env["worker"], env["lease"]
    token = fresh_token(env)
    blocked = worker.handle_request(request("action", {
        "action": "click", "x": 10, "y": 10, "observation_token": token,
    }))
    assert blocked["code"] == "LEASE_HELD" and blocked["status"] == "NOT_EXECUTED"
    assert env["executor"].calls == []

    acquired = worker.handle_request(request("lease", {"op": "acquire"}, rid="l-1"))
    assert acquired["code"] == "OK" and acquired["lease"]["owner"] == "owner-a"
    assert worker.handle_request(request("lease", {"op": "pause", "reason": "USER"}))["code"] == "OK"
    paused = worker.handle_request(request("action", {
        "action": "click", "x": 10, "y": 10, "observation_token": token,
    }))
    assert paused["code"] == "LEASE_PAUSED" and paused["status"] == "NOT_EXECUTED"
    assert worker.handle_request(request("lease", {"op": "resume"}))["code"] == "OK"
    assert lease.status()["paused"] is False
    assert worker.handle_request(request("lease", {"op": "release"}))["code"] == "OK"


def test_state_ring_and_wait_for_change_methods(tmp_path, monkeypatch):
    env = build(tmp_path, monkeypatch)
    worker = env["worker"]
    assert worker.handle_request(request("state", {"op": "update", "goal": "Open file"},
                                         rid="s-1"))["state"]["goal"] == "Open file"
    assert worker.handle_request(request("state", {"op": "resume"}))["state"]["status"] == "running"
    assert len(worker.handle_request(request("state", {"op": "list"}))["state"]) == 1
    ring = worker.handle_request(request("ring", {"op": "start", "fps": 99}))
    assert ring["ring"]["fps"] == 15
    assert worker.handle_request(request("ring", {"op": "stop"}))["ring"]["running"] is False
    baseline = fresh_token(env)
    env["frames"].reset([WHITE, BLACK])
    changed = worker.handle_request(request("wait_for_change", {
        "timeout_s": 1.0, "threshold": 0.01, "baseline_token": baseline,
    }, rid="w-1"))
    assert changed["details"]["changed"] is True
    assert changed["request_id"] == "w-1"


def test_worker_blocks_sensitive_text_before_dispatch(tmp_path, monkeypatch):
    env = build(tmp_path, monkeypatch)
    worker, token = env["worker"], fresh_token(env)
    assert worker.handle_request(request("lease", {"op": "acquire"}))["code"] == "OK"
    blocked = worker.handle_request(request("action", {
        "action": "type", "text": "password=1234", "observation_token": token,
    }))
    assert blocked["code"] == "BLOCKED_POLICY" and blocked["status"] == "NOT_EXECUTED"
    assert env["executor"].calls == []


def test_worker_teach_and_skill_methods(tmp_path, monkeypatch):
    env = build(tmp_path, monkeypatch)
    worker = env["worker"]
    prompt = worker.handle_request(request("teach", {"op": "prompt"}))
    assert prompt["code"] == "OK" and "Never invent missing operations" in prompt["prompt"]
    started = worker.handle_request(request("teach", {
        "op": "start", "session_id": "sess-a", "goal": "Open Notepad",
        "base_dir": str(tmp_path / "teach"),
    }))
    assert started["code"] == "OK"
    assert worker.handle_request(request("teach", {"op": "status"}))["active"] is True
    worker.handle_request(request("teach", {"op": "record_input", "action": "click",
                                            "params": {"x": 10, "y": 10}}))
    stopped = worker.handle_request(request("teach", {"op": "stop"}))
    assert stopped["code"] == "OK" and stopped["recording"]["events"]

    from rivulet.integrations.dsh_teach import build_trajectory, extract_skill
    trajectory = build_trajectory(stopped["recording"])
    skill = extract_skill(trajectory, skill_id="open_notepad", goal="Open Notepad")
    assert skill["status"] == "draft"
    saved = worker.handle_request(request("skill", {
        "op": "save", "skill": skill, "base_dir": str(tmp_path / "teach"),
    }))
    assert saved["code"] == "OK"
    listed = worker.handle_request(request("skill", {
        "op": "list", "base_dir": str(tmp_path / "teach"),
    }))
    assert len(listed["skills"]) == 1
    promoted = worker.handle_request(request("skill", {
        "op": "set_status", "skill_id": "open_notepad", "version": 1,
        "status": "validated", "base_dir": str(tmp_path / "teach"),
    }))
    assert promoted["code"] in ("SKILL_INVALID", "BLOCKED_POLICY")
    registered = worker.handle_request(request("skill", {
        "op": "register", "skill_id": "open_notepad", "version": 1,
        "base_dir": str(tmp_path / "teach"),
        "skills_root": str(tmp_path / "host_skills"),
    }))
    assert registered["code"] == "SKILL_INVALID"
    assert not (tmp_path / "host_skills" / "open_notepad" / "SKILL.md").exists()


def test_worker_blocks_sensitive_text_before_dispatch(tmp_path, monkeypatch):
    env = build(tmp_path, monkeypatch)
    worker, token = env["worker"], fresh_token(env)
    assert worker.handle_request(request("lease", {"op": "acquire"}))["code"] == "OK"
    blocked = worker.handle_request(request("action", {
        "action": "type", "text": "password=1234", "observation_token": token,
    }))
    assert blocked["code"] == "BLOCKED_POLICY" and blocked["status"] == "NOT_EXECUTED"
    assert env["executor"].calls == []


def test_worker_teach_and_skill_methods(tmp_path, monkeypatch):
    env = build(tmp_path, monkeypatch)
    worker = env["worker"]
    prompt = worker.handle_request(request("teach", {"op": "prompt"}))
    assert prompt["code"] == "OK" and "Never invent missing operations" in prompt["prompt"]
    started = worker.handle_request(request("teach", {
        "op": "start", "session_id": "sess-a", "goal": "Open Notepad",
        "base_dir": str(tmp_path / "teach"),
    }))
    assert started["code"] == "OK"
    assert worker.handle_request(request("teach", {"op": "status"}))["active"] is True
    worker.handle_request(request("teach", {"op": "record_input", "action": "click",
                                            "params": {"x": 10, "y": 10}}))
    stopped = worker.handle_request(request("teach", {"op": "stop"}))
    assert stopped["code"] == "OK" and stopped["recording"]["events"]

    from rivulet.integrations.dsh_teach import build_trajectory, extract_skill
    trajectory = build_trajectory(stopped["recording"])
    skill = extract_skill(trajectory, skill_id="open_notepad", goal="Open Notepad")
    assert skill["status"] == "draft"
    saved = worker.handle_request(request("skill", {
        "op": "save", "skill": skill, "base_dir": str(tmp_path / "teach"),
    }))
    assert saved["code"] == "OK"
    listed = worker.handle_request(request("skill", {
        "op": "list", "base_dir": str(tmp_path / "teach"),
    }))
    assert len(listed["skills"]) == 1
    promoted = worker.handle_request(request("skill", {
        "op": "set_status", "skill_id": "open_notepad", "version": 1,
        "status": "validated", "base_dir": str(tmp_path / "teach"),
    }))
    assert promoted["code"] in ("SKILL_INVALID", "BLOCKED_POLICY")
    registered = worker.handle_request(request("skill", {
        "op": "register", "skill_id": "open_notepad", "version": 1,
        "base_dir": str(tmp_path / "teach"),
        "skills_root": str(tmp_path / "host_skills"),
    }))
    assert registered["code"] == "SKILL_INVALID"
    assert not (tmp_path / "host_skills" / "open_notepad" / "SKILL.md").exists()
