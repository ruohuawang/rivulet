"""Shared CUA keyboard policy. Check complete chords before dispatch."""
from __future__ import annotations

import re
import string

DEFAULT_BLOCKED_COMBOS = ("win+l", "ctrl+alt+del", "win+u")
EMERGENCY_COMBO = "ctrl+alt+shift+f12"
_MODIFIERS = ("ctrl", "alt", "shift", "win")
# Common US keyboard shifted characters. Match both spellings when checking
# policy, while keeping the original spelling for the input backend.
_SHIFTED_BASE = dict(zip('!@#$%^&*()_+{}|:"<>?~', '1234567890-=[]\\;\',./`'))
_ALIASES = {
    "control": "ctrl", "ctrlleft": "ctrl", "ctrlright": "ctrl",
    "altleft": "alt", "altright": "alt", "shiftleft": "shift", "shiftright": "shift",
    "windows": "win", "window": "win", "meta": "win", "super": "win",
    "winleft": "win", "winright": "win", "cmd": "win", "command": "win",
    "delete": "del", "return": "enter", "escape": "esc", "pgup": "pageup",
    "pgdn": "pagedown", "spacebar": "space", "menu": "apps",
    "minus": "-", "equals": "=", "+": "plus",
}
_NAMED_KEYS = frozenset((
    "enter", "esc", "tab", "space", "backspace", "del", "insert", "home", "end",
    "pageup", "pagedown", "up", "down", "left", "right", "capslock", "numlock",
    "scrolllock", "printscreen", "pause", "apps", "menu", "volumemute", "volumeup",
    "volumedown", "win", "ctrl", "alt", "shift", "plus", "add", "subtract",
    "multiply", "divide", "decimal", "separator", "clear", "select", "execute", "help",
    "print", "sleep", "stop", "playpause", "prevtrack", "nexttrack", "browserback",
    "browserforward", "browserrefresh", "browserhome", "browsersearch", "browserstop",
    "browserfavorites", "launchapp1", "launchapp2", "launchmail", "launchmediaselect",
    *(f"num{i}" for i in range(10)),
))


def normalize_combo(value: str) -> str:
    """Return a canonical, dispatchable chord or raise for invalid input."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("按键组合不能为空")
    value = value.strip().lower()
    if value == "+":
        value = "plus"
    elif value.endswith("++"):
        value = value[:-1] + "plus"
    parts = [p.strip().lower() for p in value.split("+")]
    if any(not p for p in parts):
        raise ValueError("按键组合格式无效")
    parts = [_ALIASES.get(p, p) for p in parts]
    if len(set(parts)) != len(parts):
        raise ValueError("按键组合包含重复按键")
    modifiers = [p for p in _MODIFIERS if p in parts]
    keys = [p for p in parts if p not in _MODIFIERS]
    if len(keys) > 1 or (not keys and len(modifiers) != 1):
        raise ValueError("按键组合需要一个主键")
    if keys:
        key = keys[0]
        if not (key in _NAMED_KEYS or (len(key) == 1 and key in string.ascii_lowercase + string.digits + "-=[]\\;',./`!@#$%^&*()_{}|:<>?\"~")
                or re.fullmatch(r"f(?:[1-9]|1[0-9]|2[0-4])", key)):
            raise ValueError(f"不支持的按键：{key}")
    return "+".join(modifiers + keys)


def normalize_blocked_combos(values) -> list[str]:
    if not isinstance(values, (list, tuple)):
        raise ValueError("禁止列表必须是按键组合列表")
    result = []
    for value in values:
        chord = normalize_combo(value)
        if chord not in result:
            result.append(chord)
    return result


def _signature(value: str) -> tuple[str, ...]:
    parts = normalize_combo(value).split("+")
    key = parts[-1]
    if key == "plus" or key in _SHIFTED_BASE:
        parts = parts[:-1]
        if "shift" not in parts:
            parts.append("shift")
        key = "=" if key == "plus" else _SHIFTED_BASE[key]
        parts = [m for m in _MODIFIERS if m in parts] + [key]
    return tuple(parts)


def check_combo(value: str, blocked=None) -> tuple[str | None, str | None]:
    """Return (canonical chord, rejection reason). Emergency stop is reserved."""
    try:
        chord = normalize_combo(value)
    except ValueError as exc:
        return None, str(exc)
    if _signature(chord) == _signature(EMERGENCY_COMBO):
        return chord, "紧急停止组合键保留给用户"
    blocked = DEFAULT_BLOCKED_COMBOS if blocked is None else blocked
    if any(_signature(chord) == _signature(item) for item in blocked):
        return chord, f"{chord} 位于 CUA 禁止列表，本次按键尚未发送"
    return chord, None


def policy_description(blocked=None) -> str:
    blocked = DEFAULT_BLOCKED_COMBOS if blocked is None else blocked
    return ("当前按键规则：普通 Windows 按键和组合键可用，禁止列表为 "
            + (", ".join(blocked) or "（空）")
            + f"。{EMERGENCY_COMBO} 是用户紧急停止键，代理不可发送。"
            "使用 ctrl、alt、shift、win 修饰键和一个主键，使用 + 连接。"
            "敏感操作和用户撤销授权仍会停止任务。")
