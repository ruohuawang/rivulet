"""Headless audit invariants for the Rivulet CUA v1.1.1 DSH bridge.

All tests are deterministic and use only public APIs plus existing test fakes;
they never touch a real desktop, network, or private/unshipped modules.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from rivulet import vision
from rivulet.cua_preferences import read_cua_preferences, save_cua_preferences
from rivulet.effects.desktop_authority import VisualDesktopAuthority
from rivulet.integrations import cua_schema, dsh_tool
from rivulet.stream.actions import ActionCommand, CoordMapper
from rivulet.stream.executor import ActionExecutor, DryRunExecutor
from rivulet.vision import key_policy
from tests.fakes.desktop_session import _Env

FRAME = {"width": 100, "height": 50, "phys_width": 200, "phys_height": 100}
WIN = {"hwnd": 1001, "pid": 4242, "created": 1_700_000_000.0, "exe": "notepad.exe"}
DISP = {"phys_width": 1920, "phys_height": 1080, "monitors": 1, "left": 0, "top": 0}
REGION = {"width": 100, "height": 50, "phys_width": 200, "phys_height": 100}


def _ctx(**overrides):
    ctx = {"win": dict(WIN), "disp": dict(DISP), "region": dict(REGION)}
    ctx.update(overrides)
    return ctx


# ── 1. cua_schema.validate_action_params ────────────────────────────────

@pytest.mark.parametrize("value", [
    float("nan"), float("inf"), float("-inf"), -1, 100, True, "10", None,
])
def test_validate_action_params_rejects_invalid_x(value):
    with pytest.raises(cua_schema.CuaError) as exc:
        cua_schema.validate_action_params("click", {"x": value, "y": 0}, FRAME)
    assert exc.value.code == "INVALID_PARAMETERS"


@pytest.mark.parametrize("action,params", [
    ("click", {"x": 0, "y": 50}),
    ("click", {"x": 0, "y": -1}),
    ("move", {"x": 100, "y": 49}),
    ("drag", {"x1": 0, "y1": 0, "x2": 200, "y2": 0}),
    ("drag", {"x1": 0, "y1": 0, "x2": 0, "y2": float("nan")}),
])
def test_validate_action_params_rejects_out_of_bounds_coordinates(action, params):
    with pytest.raises(cua_schema.CuaError) as exc:
        cua_schema.validate_action_params(action, params, FRAME)
    assert exc.value.code == "INVALID_PARAMETERS"


def test_validate_action_params_requires_valid_frame():
    for frame in (None, {}, {"width": 0, "height": 50, "phys_width": 200, "phys_height": 100}):
        with pytest.raises(cua_schema.CuaError) as exc:
            cua_schema.validate_action_params("click", {"x": 1, "y": 1}, frame)
        assert exc.value.code == "INVALID_PARAMETERS"


@pytest.mark.parametrize("clicks", [0, 21, -21, 1.5, True, "3", None])
def test_validate_action_params_rejects_invalid_scroll(clicks):
    with pytest.raises(cua_schema.CuaError) as exc:
        cua_schema.validate_action_params("scroll", {"x": 1, "y": 1, "clicks": clicks}, FRAME)
    assert exc.value.code == "INVALID_PARAMETERS"


@pytest.mark.parametrize("clicks", [-20, -1, 1, 20])
def test_validate_action_params_accepts_boundary_scroll(clicks):
    out = cua_schema.validate_action_params("scroll", {"x": 1, "y": 1, "clicks": clicks}, FRAME)
    assert out == {"action": "scroll", "args": {"x": 1, "y": 1, "clicks": clicks}}


@pytest.mark.parametrize("action,field", [("type", "text"), ("key", "keys")])
@pytest.mark.parametrize("value", ["", "x" * (cua_schema.MAX_TEXT_LENGTH + 1), None, 42])
def test_validate_action_params_rejects_empty_or_overlong_text(action, field, value):
    with pytest.raises(cua_schema.CuaError) as exc:
        cua_schema.validate_action_params(action, {field: value}, FRAME)
    assert exc.value.code == "INVALID_PARAMETERS"


def test_validate_action_params_rejects_control_chars_in_type():
    for bad in ("\x00", "line\nbreak", "\x1f"):
        with pytest.raises(cua_schema.CuaError) as exc:
            cua_schema.validate_action_params("type", {"text": bad}, FRAME)
        assert exc.value.code == "INVALID_PARAMETERS"
    assert cua_schema.validate_action_params("type", {"text": "a\tb"}, FRAME)["args"]["text"] == "a\tb"


@pytest.mark.parametrize("chord", [
    "win+l", "L+Windows", "ctrl+alt+del", "win+u", "U+Meta",
    key_policy.EMERGENCY_COMBO, "f12+shift+alt+ctrl",
])
def test_validate_action_params_blocks_policy_and_emergency_chords(chord):
    with pytest.raises(cua_schema.CuaError) as exc:
        cua_schema.validate_action_params("key", {"keys": chord}, FRAME)
    assert exc.value.code == "BLOCKED_POLICY"
    assert exc.value.status == "NOT_EXECUTED"


def test_validate_action_params_honors_custom_blocked_list():
    with pytest.raises(cua_schema.CuaError) as exc:
        cua_schema.validate_action_params("key", {"keys": "ctrl+l"}, FRAME,
                                          blocked_combos=["ctrl+l"])
    assert exc.value.code == "BLOCKED_POLICY"
    assert cua_schema.validate_action_params("key", {"keys": "win+l"}, FRAME,
                                             blocked_combos=[])["args"]["keys"] == "win+l"


@pytest.mark.parametrize("action,button,clicks", [
    ("right_click", "right", 1),
    ("double_click", "left", 2),
])
def test_validate_action_params_normalizes_click_aliases(action, button, clicks):
    out = cua_schema.validate_action_params(action, {"x": 12, "y": 34}, FRAME)
    assert out == {"action": "click", "args": {"x": 12, "y": 34,
                                               "button": button, "clicks": clicks}}


def test_validate_action_params_rejects_unsupported_action():
    with pytest.raises(cua_schema.CuaError) as exc:
        cua_schema.validate_action_params("shell", {"cmd": "whoami"}, FRAME)
    assert exc.value.code == "UNSUPPORTED_ACTION"


# ── 2. Observation tokens ───────────────────────────────────────────────

def test_observation_token_round_trip_and_current_context():
    token = cua_schema.make_observation_token(window=WIN, display=DISP,
                                              region=REGION, seq=3, ts=1000.0)
    assert token.startswith(cua_schema.TOKEN_PREFIX)
    decoded = cua_schema.decode_observation_token(token)
    assert decoded["win"] == WIN
    assert decoded["disp"] == DISP
    assert decoded["region"] == REGION
    assert decoded["seq"] == 3
    assert cua_schema.verify_observation_token(token, _ctx(), now=1002.0) == (True, "OK")


@pytest.mark.parametrize("token", [
    None, 123, "", "obs1.", "obs1.@@@", "obs1.e30", "obs2.e30",
    "obs1." + cua_schema._b64url_encode(json.dumps({"v": 99, "ts": 1, "id": "x"}).encode()),
    "obs1." + cua_schema._b64url_encode(json.dumps({"v": 1, "id": "x"}).encode()),
    "obs1." + cua_schema._b64url_encode(json.dumps({"v": 1, "ts": 1}).encode()),
])
def test_observation_token_rejects_malformed(token):
    assert cua_schema.decode_observation_token(token) is None
    assert cua_schema.verify_observation_token(token, _ctx(), now=1.0) == (
        False, "INVALID_OBSERVATION_TOKEN")


def test_observation_token_rejects_expired_and_future():
    token = cua_schema.make_observation_token(window=WIN, display=DISP,
                                              region=REGION, ts=1000.0)
    assert cua_schema.verify_observation_token(
        token, _ctx(), now=1000.0 + cua_schema.OBSERVATION_TTL_S + 0.1)[0] is False
    assert cua_schema.verify_observation_token(
        token, _ctx(), now=1000.0 + cua_schema.OBSERVATION_TTL_S + 0.1)[1] == "STALE_OBSERVATION"
    assert cua_schema.verify_observation_token(token, _ctx(), now=1000.0 - 2.0) == (
        False, "STALE_OBSERVATION")


@pytest.mark.parametrize("field,key,value,reason", [
    ("win", "hwnd", 9999, "WINDOW_CHANGED"),
    ("win", "pid", 7, "WINDOW_CHANGED"),
    ("win", "created", 1_700_000_001.0, "WINDOW_CHANGED"),
    ("win", "exe", "calc.exe", "WINDOW_CHANGED"),
    ("disp", "phys_width", 1280, "DISPLAY_CHANGED"),
    ("disp", "phys_height", 720, "DISPLAY_CHANGED"),
    ("disp", "monitors", 2, "DISPLAY_CHANGED"),
    ("disp", "left", -1, "DISPLAY_CHANGED"),
    ("region", "width", 200, "TARGET_REGION_CHANGED"),
    ("region", "height", 60, "TARGET_REGION_CHANGED"),
    ("region", "phys_width", 400, "TARGET_REGION_CHANGED"),
])
def test_observation_token_rejects_changed_grounding_context(field, key, value, reason):
    token = cua_schema.make_observation_token(window=WIN, display=DISP,
                                              region=REGION, ts=1000.0)
    current = _ctx(**{field: {**_ctx()[field], key: value}})
    assert cua_schema.verify_observation_token(token, current, now=1001.0) == (False, reason)


# ── 3. Key policy and skill validation ──────────────────────────────────

@pytest.mark.parametrize("chord", list(key_policy.DEFAULT_BLOCKED_COMBOS)
                         + [key_policy.EMERGENCY_COMBO, "L+Windows", "U+Meta"])
def test_check_combo_blocks_default_and_reserved_chords(chord):
    canonical, reason = key_policy.check_combo(chord)
    assert reason
    assert canonical is not None


@pytest.mark.parametrize("raw,expected", [
    ("R + Windows", "win+r"),
    ("Control+Return", "ctrl+enter"),
    ("Meta+U", "win+u"),
    ("ctrl++", "ctrl+plus"),
    ("Escape+Shift", "shift+esc"),
    ("f12+shift+alt+ctrl", "ctrl+alt+shift+f12"),
])
def test_normalize_combo_canonicalizes_aliases(raw, expected):
    assert key_policy.normalize_combo(raw) == expected


@pytest.mark.parametrize("raw", ["", "   ", "ctrl+ctrl+a", "madeupkey", "ctrl++a", None])
def test_normalize_combo_rejects_malformed(raw):
    with pytest.raises(ValueError):
        key_policy.normalize_combo(raw)


def _valid_skill():
    return {
        "id": "skill-1", "version": 1, "parameters": {}, "preconditions": [],
        "postconditions": [], "recovery": {}, "evidence": [], "status": "draft",
        "steps": [{"action": "click", "target": {"role": "button", "name": "OK"},
                   "confidence": 0.9, "evidence": []}],
    }


@pytest.mark.parametrize("mutate", [
    lambda s: s.update(id=""),
    lambda s: s.update(version=0),
    lambda s: s.update(status="unknown"),
    lambda s: s.pop("steps"),
    lambda s: s.update(steps=[]),
    lambda s: s.update(steps=[{"action": "shell", "target": {}, "confidence": 1,
                               "evidence": []}]),
    lambda s: s.update(steps=[{"action": "click", "target": "button",
                               "confidence": 0.5, "evidence": []}]),
    lambda s: s.update(steps=[{"action": "click", "target": {},
                               "confidence": 1.5, "evidence": []}]),
    lambda s: s.update(steps=[{"action": "click", "target": {},
                               "confidence": 0.5, "evidence": "none"}]),
    lambda s: s.update(parameters="bad"),
])
def test_validate_skill_rejects_malformed(mutate):
    skill = _valid_skill()
    mutate(skill)
    assert cua_schema.validate_skill(skill)


def test_validate_skill_accepts_valid_and_rejects_non_object():
    assert cua_schema.validate_skill(_valid_skill()) == []
    assert cua_schema.validate_skill("not a dict")


# ── 4. Permission audit ─────────────────────────────────────────────────

def test_visual_desktop_authority_denies_sensitive_text_and_blocked_combos():
    authority = VisualDesktopAuthority()
    authority.key_preferences = lambda: {"blocked_combos": ["win+r"]}
    mapper = CoordMapper(100, 50, 200, 100)

    sensitive = ActionCommand("type", {"text": "enter my password"}, 'type "enter my password"')
    diagnostics = []
    assert authority.inspect_session(sensitive, mapper, "t", "r", diagnostics=diagnostics) is None
    assert "敏感" in diagnostics[0]

    for chord in ("win+r", key_policy.EMERGENCY_COMBO):
        cmd = ActionCommand("key", {"keys": chord}, "key " + chord)
        diagnostics = []
        assert authority.inspect_session(cmd, mapper, "t", "r", diagnostics=diagnostics) is None
        assert diagnostics[0]

    assert authority.inspect_session(
        ActionCommand("key", {"keys": "ctrl+l"}, "key ctrl+l"),
        mapper, "t", "r") is not None


def test_guarded_dispatch_never_sends_denied_sensitive_text_or_blocked_keys(tmp_path):
    env = _Env(tmp_path, approval_cb=lambda req: "allow_task")
    env.executor.cua_preferences = lambda: {"blocked_combos": ["win+r"]}
    try:
        sensitive = ActionCommand("type", {"text": "submit payment"},
                                  'type "submit payment"')
        denied = env.run(sensitive, step=1)
        assert denied["denied"] and not denied["ok"]
        assert not env.inner.records

        for chord in ("win+r", key_policy.EMERGENCY_COMBO):
            cmd = ActionCommand("key", {"keys": chord}, "key " + chord)
            result = env.run(cmd, step=2)
            assert not result["ok"] and result.get("dispatched") is False
            assert not env.inner.records

        assert env.run(ActionCommand("key", {"keys": "enter"}, "key enter"),
                       step=3)["ok"]
        assert len(env.inner.records) == 1
    finally:
        env.close()


def test_cua_preferences_key_policy_is_opt_in_and_revocable(tmp_path):
    prefs = read_cua_preferences(tmp_path)
    assert prefs["auto_approve"] is False
    assert prefs["blocked_combos"] == list(key_policy.DEFAULT_BLOCKED_COMBOS)

    save_cua_preferences(tmp_path, auto_approve=True, max_steps=5,
                         blocked_combos=["Windows+R", "win+r"])
    prefs = read_cua_preferences(tmp_path)
    assert prefs["auto_approve"] is True
    assert prefs["blocked_combos"] == ["win+r"]
    assert key_policy.check_combo("win+r", prefs["blocked_combos"])[1]

    save_cua_preferences(tmp_path, auto_approve=False, max_steps=5)
    prefs = read_cua_preferences(tmp_path)
    assert prefs["auto_approve"] is False
    assert prefs["blocked_combos"] == ["win+r"]


def test_revoking_auto_approve_revokes_existing_desktop_grant(tmp_path):
    env = _Env(tmp_path)
    env.executor.cua_preferences = lambda: read_cua_preferences(env.ws)
    click = ActionCommand("click", {"x": 10, "y": 10}, "click 10 10")
    try:
        save_cua_preferences(env.ws, auto_approve=True, max_steps=10)
        assert env.run(click, step=1)["ok"]
        assert env.prompts == 0
        assert len(env.inner.records) == 1

        save_cua_preferences(env.ws, auto_approve=False, max_steps=10)
        denied = env.run(click, step=2)
        assert denied["denied"] and not denied["ok"]
        assert "自动授权已关闭" in denied["detail"]
        assert len(env.inner.records) == 1
    finally:
        env.close()


# ── 5. Executor audit ───────────────────────────────────────────────────

class _ForbiddenVision:
    """Any attribute access means a real vision/synthetic-input call was attempted."""

    def __getattr__(self, name):
        raise AssertionError(f"vision.{name} must not be called")


def test_dry_run_executor_records_without_touching_desktop(monkeypatch):
    monkeypatch.setattr(vision, "act", _ForbiddenVision())
    monkeypatch.setattr("rivulet.vision.overlay.show_ring", lambda *a, **k: pytest.fail("ring"))
    monkeypatch.setattr("rivulet.vision.overlay.show_cursor_ring",
                        lambda *a, **k: pytest.fail("cursor ring"))
    monkeypatch.setattr("rivulet.vision.overlay.agent_cursor",
                        lambda *a, **k: pytest.fail("agent cursor"))
    monkeypatch.setattr("rivulet.stream.screen.capture_frame",
                        lambda *a, **k: pytest.fail("capture"))
    monkeypatch.setattr("rivulet.stream.screen.screen_size",
                        lambda *a, **k: pytest.fail("screen size"))

    mapper = CoordMapper(100, 50, 200, 100)
    runner = DryRunExecutor()
    cmds = [
        ActionCommand("click", {"x": 10, "y": 20, "button": "right"}, "click 10 20"),
        ActionCommand("drag", {"x1": 0, "y1": 0, "x2": 99, "y2": 49}, "drag 0 0 99 49"),
        ActionCommand("scroll", {"x": 50, "y": 25, "clicks": -3}, "scroll -3"),
        ActionCommand("type", {"text": "hello"}, 'type "hello"'),
        ActionCommand("key", {"keys": "enter"}, "key enter"),
    ]
    for cmd in cmds:
        result = runner.execute(cmd, mapper)
        assert result["ok"] is True and result["dry_run"] is True

    assert len(runner.records) == 5
    assert runner.records[0]["phys"] == [20, 40]
    assert runner.records[1]["phys"] == [0, 0, 198, 98]
    assert runner.records[2]["phys"] == [100, 50]
    assert runner.records[3]["phys"] is None
    assert runner.records[4]["args"] == {"keys": "enter"}


def test_action_executor_unsupported_action_fails_without_calling_vision(monkeypatch):
    monkeypatch.setattr(vision, "act", _ForbiddenVision())
    class _NoopCursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr("rivulet.vision.overlay.agent_cursor",
                        lambda *a, **k: _NoopCursor())
    result = ActionExecutor(overlay_ring=False).execute(
        ActionCommand("shell", {"cmd": "whoami"}, "shell whoami"),
        CoordMapper(100, 50, 200, 100))
    assert result["ok"] is False
    assert result["name"] == "shell"
    assert result["gui"] is False
    assert "未支持的动作" in result["detail"]


def test_windows_entry_dsh_tool_routes_to_direct_local_bridge(monkeypatch):
    entry_path = Path(__file__).resolve().parents[1] / "scripts" / "windows_entry.py"
    spec = importlib.util.spec_from_file_location("_rivulet_windows_entry_audit", entry_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    called = []
    monkeypatch.setattr(sys, "argv", ["Rivulet.exe", "--dsh-tool"])
    monkeypatch.setattr(dsh_tool, "main", lambda: called.append("tool") or 7)
    assert module.main() == 7
    assert called == ["tool"]
