from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from rivulet.vision.key_policy import DEFAULT_BLOCKED_COMBOS, normalize_blocked_combos

DEFAULT_MAX_STEPS = 9999


def is_cua_preapproved(purpose: str, workspace: Path | None = None) -> bool:
    """Apply the live CUA setting to window control and task screenshots only."""
    if purpose not in {"control", "visual_capture"}:
        return False
    if workspace is None:
        from rivulet.paths import resolve_workspace_dir
        workspace = resolve_workspace_dir()
    return read_cua_preferences(workspace).get("auto_approve") is True


def read_cua_preferences(workspace: Path) -> dict:
    try:
        data = json.loads((Path(workspace) / "desktop" / "cua_preferences.json").read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("invalid preferences")
    except (OSError, ValueError):
        data = {}
    steps = data.get("max_steps", DEFAULT_MAX_STEPS)
    if type(steps) is not int or steps < 1:
        steps = DEFAULT_MAX_STEPS
    try:
        blocked = normalize_blocked_combos(data.get("blocked_combos", DEFAULT_BLOCKED_COMBOS))
    except ValueError:
        blocked = list(DEFAULT_BLOCKED_COMBOS)
    return {"auto_approve": data.get("auto_approve") is True, "max_steps": steps,
            "blocked_combos": blocked}


def save_cua_preferences(workspace: Path, *, auto_approve: bool, max_steps: int,
                         blocked_combos=None) -> None:
    if type(max_steps) is not int or max_steps < 1:
        raise ValueError("最大操作步骤必须为正整数")
    if blocked_combos is None:
        blocked_combos = read_cua_preferences(workspace)["blocked_combos"]
    blocked_combos = normalize_blocked_combos(blocked_combos)
    path = Path(workspace) / "desktop" / "cua_preferences.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="cua-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"auto_approve": bool(auto_approve), "max_steps": max_steps,
                       "blocked_combos": blocked_combos}, f)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
