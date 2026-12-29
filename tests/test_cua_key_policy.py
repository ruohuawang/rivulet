from unittest.mock import Mock

import pytest

from rivulet.cua_preferences import read_cua_preferences, save_cua_preferences
from rivulet.effects.desktop_authority import DesktopAuthority, VisualDesktopAuthority
from rivulet.stream.actions import ActionCommand
from rivulet.stream.prompts import build_fast_system
from rivulet.vision.key_policy import (
    DEFAULT_BLOCKED_COMBOS, EMERGENCY_COMBO, check_combo, normalize_combo,
)
from tests.fakes.desktop_session import _Env


def key(value):
    return ActionCommand("key", {"keys": value}, f"key {value}")


def test_aliases_order_and_defaults():
    assert normalize_combo("R + Windows") == "win+r"
    assert check_combo("Win+R") == ("win+r", None)
    assert check_combo("L + Win")[1]
    assert check_combo("Delete+Alt+Control")[1]
    assert check_combo("U+Meta")[1]
    assert check_combo("f12+shift+alt+ctrl", [])[1]
    assert check_combo("win+r", ["win+r"])[1]
    assert check_combo("win+l", [])[1] is None
    assert normalize_combo("ctrl++") == "ctrl+plus"
    assert check_combo("ctrl++a")[1]
    assert check_combo("madeupkey")[1]
    assert check_combo("ctrl+ctrl+a")[1]
    assert check_combo("ctrl+plus", ["ctrl+shift+="])[1]
    assert check_combo("ctrl+!", ["ctrl+shift+1"])[1]
    assert check_combo("ctrl+shift+=", ["ctrl+plus"])[1]
    assert check_combo("ctrl+=", ["ctrl+plus"])[1] is None


def test_preferences_persist_and_reject_invalid(tmp_path):
    assert read_cua_preferences(tmp_path)["blocked_combos"] == list(DEFAULT_BLOCKED_COMBOS)
    save_cua_preferences(tmp_path, auto_approve=True, max_steps=10,
                         blocked_combos=["Windows+R", "win+r"])
    assert read_cua_preferences(tmp_path)["blocked_combos"] == ["win+r"]
    save_cua_preferences(tmp_path, auto_approve=False, max_steps=12)
    assert read_cua_preferences(tmp_path)["blocked_combos"] == ["win+r"]
    with pytest.raises(ValueError):
        save_cua_preferences(tmp_path, auto_approve=False, max_steps=12, blocked_combos=["badkey"])
    assert read_cua_preferences(tmp_path)["blocked_combos"] == ["win+r"]


def test_planner_and_both_authorities_share_rules():
    blocked = ["win+r"]
    assert "win+r" in build_fast_system(blocked_combos=blocked)
    for authority in (DesktopAuthority(), VisualDesktopAuthority()):
        authority.key_preferences = lambda: {"blocked_combos": blocked}
        assert authority.check_key(key("R+Super"))[1]
        diagnostics = []
        assert authority.inspect_session(key("R+Super"), None, "t", "r", diagnostics=diagnostics) is None
        assert "禁止列表" in diagnostics[0]


def test_guard_rejects_before_dispatch_and_allows_ordinary_shortcuts(tmp_path):
    env = _Env(tmp_path, approval_cb=lambda req: "allow_task")
    env.executor.cua_preferences = lambda: {"blocked_combos": ["win+l", "ctrl+l"]}
    try:
        result = env.run(key("L+Windows"), step=1)
        assert result["recoverable"] and result["dispatched"] is False
        assert result["denied"] is False
        assert not env.inner.records
        assert env.run(key("win+r"), step=2)["ok"]
        assert len(env.inner.records) == 1
        result = env.run(key(EMERGENCY_COMBO), step=3)
        assert not result["ok"] and not result["dispatched"]
        assert len(env.inner.records) == 1
    finally:
        env.close()


def test_latched_emergency_stop_prevents_dispatch(tmp_path, monkeypatch):
    monkeypatch.setattr("rivulet.vision.emergency_hotkey.is_paused", lambda: True)
    env = _Env(tmp_path, approval_cb=lambda req: "allow_task")
    try:
        result = env.run(key("ctrl+l"), step=1)
        assert result["denied"] and not result["ok"]
        assert not env.inner.records
    finally:
        env.close()


def test_chord_releases_keys_on_failure(monkeypatch):
    from rivulet.vision import act
    fake = Mock()
    fake.platformModule._keyUp = Mock()
    def down(k, **kwargs):
        if k == "r":
            raise RuntimeError("injection failed")
    fake.keyDown.side_effect = down
    monkeypatch.setattr(act, "_import_pyautogui", lambda: fake)
    assert 'error' in act.press_key("win+r")
    fake.platformModule._keyUp.assert_called_once_with("win")
    assert not act._held_keys
