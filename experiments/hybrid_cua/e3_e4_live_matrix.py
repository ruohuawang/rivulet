"""Scoped real Windows E3/E4 live matrix driver (Rivulet 1.5.2).

Launches isolated synthetic fixture windows, builds an explicit live config
(with real hwnd matchers and independent oracles), and runs the E3/E4 runner
with authorized injections. Coverage and blocked conditions are reported
honestly; no compatibility or takeover number is fabricated.

Usage::

    PYTHONPATH=. C:/Python313/python.exe -m experiments.hybrid_cua.e3_e4_live_matrix
"""

from __future__ import annotations

import argparse
import ctypes as c
import json
import subprocess
import time
from pathlib import Path
from typing import Any

from . import e3_e4_live, e3_e4_runner as runner, live_runner, metrics
from .fixtures import setup

user32 = c.WinDLL("user32", use_last_error=True)
SW_MINIMIZE = 6
SW_RESTORE = 9
SW_SHOW = 5


def _wait_notepad(api, timeout_s: float = 15.0) -> dict[str, Any] | None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        wins = [w for w in api.list_windows()
                if "notepad.exe" in w["exe"].lower() and "无标题" in w["title"]
                or ("notepad.exe" in w["exe"].lower() and "Untitled" in w["title"])]
        if wins:
            return wins[-1]
        time.sleep(0.2)
    return None


def _set_state(hwnd: int, state: str, neutral_hwnd: int) -> None:
    if state == "minimized":
        user32.ShowWindow(hwnd, SW_MINIMIZE)
    else:
        user32.ShowWindow(hwnd, SW_RESTORE)
        user32.ShowWindow(hwnd, SW_SHOW)
        if state == "foreground":
            fg_tid = user32.GetWindowThreadProcessId(
                user32.GetForegroundWindow(), None)
            cur_tid = c.WinDLL("kernel32").GetCurrentThreadId()
            attached = bool(fg_tid and fg_tid != cur_tid
                            and user32.AttachThreadInput(cur_tid, fg_tid, True))
            try:
                user32.keybd_event(0x12, 0, 0, 0)
                user32.keybd_event(0x12, 0, 0x0002, 0)
                user32.SetForegroundWindow(hwnd)
            finally:
                if attached:
                    user32.AttachThreadInput(cur_tid, fg_tid, False)
        elif state == "occluded" and neutral_hwnd:
            user32.SetWindowPos(neutral_hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002)  # HWND_TOPMOST|NOSIZE
            user32.SetForegroundWindow(neutral_hwnd)


def _build_config(notepad_window: dict[str, Any], repeats: int) -> dict[str, Any]:
    hwnd = int(notepad_window["hwnd"])
    expected_text = setup.NOTE_TEXT.strip()
    scenarios = []
    for state in ("foreground", "occluded", "minimized"):
        for action in ("set_value", "invoke"):
            scenarios.append({
                "scenario_id": f"e3:notepad:{state}:{action}",
                "app": "notepad", "state": state, "action": action,
                "window_match": {"hwnd": hwnd},
                "action_params": ({"element_id": "edit_target", "value": expected_text}
                                  if action == "set_value" else
                                  {"element_id": "menu_target"}),
                "expectation": ({"uia_role_present": "Edit"}
                                if action == "set_value" else
                                {"uia_name_contains": "另存为"}),
            })
    return {
        "allow_live_execution": True,
        "allow_interactive_consent": False,
        "allow_user_action_on_target": False,
        "allow_non_target_user_action": False,
        "allow_window_mutator": False,
        "repeats": repeats,
        "e4_pause_seconds": 0.15,
        "distinguishable_user_action_marker": "RIVULET_SYNTHETIC_E4_TAKEOVER",
        "e3": {"scenarios": scenarios},
        "e4": {
            "injections": ["pause", "cancel"],
            "task_classes": {
                "notepad_text_edit": {
                    "window_match": {"hwnd": hwnd},
                    "steps": [
                        {"action": "set_value", "element_id": "edit_target",
                         "value": expected_text},
                    ],
                    "recovery_step": {"action": "set_value", "element_id": "edit_target",
                                      "value": expected_text},
                },
            },
        },
    }


def _build_task_driver(config: dict[str, Any]):
    """Resolve semantic element IDs from a fresh UIA observation before executing."""
    original = runner._e4_driver

    def driver(row: dict[str, Any], runtime: dict[str, Any]):
        sessions = runtime.get("sessions")
        spec = (config.get("e4") or {}).get("task_classes", {}).get(row["task_class"], {})
        if sessions is not None and spec:
            try:
                obs = sessions.observe(f"probe:{row['scenario_id']}")
                elements = obs.get("ui_elements") or []
                edit = next((e for e in elements if e.get("role") == "Edit"), None)
                if edit:
                    spec = dict(spec)
                    spec["steps"] = [{**s, "element_id": edit.get("id")}
                                     for s in spec.get("steps") or []]
                    spec["recovery_step"] = {**(spec.get("recovery_step") or {}),
                                             "element_id": edit.get("id")}
                    config.setdefault("e4", {}).setdefault("task_classes", {})[row["task_class"]] = spec
            except Exception:
                pass
        runtime["config"] = config
        return original(row, runtime)

    return driver


def _patch_e3_element_ids(config: dict[str, Any], api) -> None:
    """Resolve UIA Edit/menu element IDs once from the real Notepad window."""
    from rivulet.vision.background import BackgroundDesktop
    desktop = BackgroundDesktop()
    try:
        win = api.require(api.identity(config["e3"]["scenarios"][0]["window_match"]["hwnd"]))
        obs = desktop.observe(win, mode="semantic", allow_unmasked=True)
        edit = next((e for e in obs.elements if e.get("role") == "Edit"), None)
        menu = next((e for e in obs.elements if "文件" in str(e.get("name") or "")
                     or "File" in str(e.get("name") or "")), None)
    finally:
        desktop.close()
    edit_id = (edit or {}).get("id")
    menu_id = (menu or {}).get("id")
    for row in config["e3"]["scenarios"]:
        if row["action"] == "set_value" and edit_id:
            row["action_params"]["element_id"] = edit_id
        elif row["action"] == "invoke" and menu_id:
            row["action_params"]["element_id"] = menu_id


def run_matrix(*, repeats: int = 3, out: str = "results/e3_e4_live_152") -> dict[str, Any]:
    out_dir = Path(out)
    out_dir.mkdir(parents=True, exist_ok=True)
    base = out_dir / "base"
    base.mkdir(parents=True, exist_ok=True)
    api = live_runner.WindowApi()
    neutral_hwnd = int(user32.GetForegroundWindow() or 0)
    notepad_proc = subprocess.Popen([live_runner.NOTEPAD_EXE])
    try:
        notepad = _wait_notepad(api)
        if not notepad:
            raise RuntimeError("Notepad fixture window not found")
        approved_pids = {int(api.base.window_pid(notepad["hwnd"])[1])}
        config = _build_config(notepad, repeats)
        _patch_e3_element_ids(config, api)
        config_path = out_dir / "config.json"
        config_path.write_text(json.dumps(config, ensure_ascii=True, indent=2) + "\n",
                               encoding="utf-8")
        injections = e3_e4_live.build_injections(config)
        consent = lambda window, purpose: int(window.get("pid") or 0) in approved_pids
        original_check_state = runner._check_declared_state

        def _stateful_check(hwnd: int, declared: str, probe: Any):
            if declared in ("foreground", "occluded", "minimized"):
                _set_state(int(hwnd), declared, neutral_hwnd)
                time.sleep(0.25)
            return original_check_state(hwnd, declared, probe)

        runner._check_declared_state = _stateful_check  # type: ignore[assignment]
        summary: dict[str, Any] = {}
        try:
            for exp in ("E3", "E4"):
                _set_state(int(notepad["hwnd"]), "occluded", neutral_hwnd)
                summary[exp] = runner.run_experiment(
                    exp, out_dir / exp.lower(),
                    config=config, config_sha256=runner._canonical_config_sha(config),
                    consent=consent, oracle=injections["oracle"],
                    pause=injections["pause"], window_mutator=injections["window_mutator"],
                    user_action=injections["user_action"],
                    task_driver=_build_task_driver(config) if exp == "E4" else None)
        finally:
            runner._check_declared_state = original_check_state  # type: ignore[assignment]
        report = {
            "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "scope": "scoped real Windows subset: Notepad foreground/occluded/minimized "
                     "(E3 set_value/invoke) and notepad_text_edit pause/cancel (E4); "
                     "full 48/54 matrix with user takeover, DPI change, Explorer/Chrome/"
                     "non-standard apps requires additional operator-authorized fixtures",
            "config_sha256": runner._canonical_config_sha(config),
            "summary": summary,
        }
        metrics.write_manifest(out_dir / "matrix_summary.json", report)
        print(json.dumps(report, ensure_ascii=True, sort_keys=True))
        return report
    finally:
        try:
            subprocess.run(["taskkill", "/F", "/PID", str(notepad_proc.pid)],
                           capture_output=True, timeout=5)
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scoped live E3/E4 matrix")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--out", default="results/e3_e4_live_152")
    args = parser.parse_args(argv)
    run_matrix(repeats=args.repeats, out=args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
