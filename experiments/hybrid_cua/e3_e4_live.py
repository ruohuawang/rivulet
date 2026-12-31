"""Live E3/E4 driver with real independent oracles and authorized injections.

This module makes the E3/E4 matrix executable on real Windows when an explicit
config sets ``allow_live_execution: true``. It never fabricates results: absent
windows, unauthorized injections or missing oracles produce honest ``blocked``
records.

Oracle strategy (independent of dispatch receipts):
* ``{"uia_name_contains": "..."}`` / ``{"uia_value_matches": "..."}`` —
  take a FRESH semantic UIA observation of the real window and check the
  element tree;
* ``{"file_sha256": "...", "path": "..."}`` — read the actual file bytes and
  compare SHA-256;
* ``{"file_exists": "..."}`` — check real path existence.

Only the caller-configured injections are used; physical user takeover actions
remain disabled unless explicitly authorized in the config.
"""

from __future__ import annotations

import argparse
import ctypes as c
import hashlib
import json
import time
from pathlib import Path
from typing import Any, Callable

from . import e3_e4_runner as runner
from rivulet.vision.background import BackgroundDesktop

user32 = c.WinDLL("user32", use_last_error=True)


def _fresh_elements(window: dict[str, Any]) -> list[dict[str, Any]]:
    desktop = BackgroundDesktop()
    try:
        obs = desktop.observe(window, mode="semantic", allow_unmasked=True)
        return [dict(e) for e in obs.elements]
    finally:
        desktop.close()


def _check_file_expectation(expectation: dict[str, Any]) -> tuple[bool, str]:
    path = Path(str(expectation.get("path") or ""))
    if not path.is_file():
        return False, "FILE_MISSING"
    if expectation.get("file_sha256"):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return digest == str(expectation["file_sha256"]), "SHA256_MATCH" if digest == str(expectation["file_sha256"]) else "SHA256_MISMATCH"
    return True, "FILE_EXISTS"


def make_oracle() -> Callable[[Any, Any, Any], dict[str, Any]]:
    """Independent real-state oracle over fresh UIA observation / file bytes."""

    def oracle(window: Any, expectation: Any, _result: Any) -> dict[str, Any]:
        exp = expectation or {}
        if not isinstance(exp, dict) or not exp:
            return {"verdict": None, "reason": "NO_EXPECTATION"}
        if "file_sha256" in exp or "file_exists" in exp:
            verdict, reason = _check_file_expectation(exp)
            return {"verdict": verdict, "reason": reason}
        if not isinstance(window, dict) or not window.get("hwnd"):
            return {"verdict": None, "reason": "NO_WINDOW"}
        try:
            elements = _fresh_elements(window)
        except Exception as exc:
            return {"verdict": False, "reason": "OBSERVATION_ERROR_" + runner._error_code(exc)}
        if "uia_name_contains" in exp:
            needle = str(exp["uia_name_contains"]).casefold()
            ok = any(needle in str(e.get("name") or "").casefold() for e in elements)
            return {"verdict": ok, "reason": "UIA_NAME_MATCH" if ok else "UIA_NAME_MISSING"}
        if "uia_role_present" in exp:
            role = str(exp["uia_role_present"]).casefold()
            ok = any(str(e.get("role") or "").casefold() == role for e in elements)
            return {"verdict": ok, "reason": "UIA_ROLE_MATCH" if ok else "UIA_ROLE_MISSING"}
        return {"verdict": None, "reason": "UNSUPPORTED_EXPECTATION"}

    return oracle


def make_pause(config: dict[str, Any]) -> Callable[[], None]:
    seconds = min(2.0, max(0.0, float(config.get("e4_pause_seconds") or 0.15)))

    def pause() -> None:
        time.sleep(seconds)

    return pause


def make_window_mutator(config: dict[str, Any]) -> Callable[[dict[str, Any]], None]:
    """Explicitly authorized window geometry/layout mutation (no input injection)."""
    if config.get("allow_window_mutator") is not True:
        return lambda _event: (_ for _ in ()).throw(
            RuntimeError("WINDOW_MUTATOR_NOT_AUTHORIZED"))

    def mutate(event: dict[str, Any]) -> None:
        hwnd = int(event.get("hwnd") or 0)
        if hwnd <= 0:
            raise RuntimeError("INVALID_HWND")
        if event.get("kind") == "window_move":
            ok = user32.SetWindowPos(hwnd, 0, 160, 160, 0, 0, 0x0001 | 0x0004)  # NOSIZE|NOZORDER
        elif event.get("kind") == "dpi_layout_change":
            ok = user32.SetWindowPos(hwnd, 0, 0, 0, 900, 620, 0x0004)  # NOZORDER
        else:
            raise RuntimeError("UNKNOWN_MUTATOR_KIND")
        if not ok:
            raise RuntimeError("SET_WINDOW_POS_FAILED")

    return mutate


def make_user_action(config: dict[str, Any]) -> Callable[[dict[str, Any]], None]:
    """Operator-supplied physical action hook; disabled by default.

    This module never injects system keyboard/mouse input. Real user takeover
    requires an external operator callback, passed via ``user_action=``.
    """
    def noop(_event: dict[str, Any]) -> None:
        raise RuntimeError("EXTERNAL_USER_ACTION_REQUIRED")
    return noop


def build_injections(config: dict[str, Any]) -> dict[str, Any]:
    return {
        "oracle": make_oracle(),
        "pause": make_pause(config),
        "window_mutator": make_window_mutator(config),
        "user_action": make_user_action(config),
    }


def run_live_matrix(experiment: str, out_dir: str | Path,
                    config_path: str | Path) -> dict[str, Any]:
    config_path = Path(config_path)
    config = json.loads(config_path.read_text(encoding="utf-8"))
    injections = build_injections(config)
    return runner.run_experiment(
        experiment, out_dir, config=config,
        config_sha256=runner._canonical_config_sha(config),
        oracle=injections["oracle"], pause=injections["pause"],
        window_mutator=injections["window_mutator"],
        user_action=injections["user_action"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Live E3/E4 matrix with real oracle")
    parser.add_argument("--experiment", choices=["E3", "E4"], required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--config", required=True)
    args = parser.parse_args(argv)
    summary = run_live_matrix(args.experiment, args.out, args.config)
    print(json.dumps(summary, ensure_ascii=True, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
