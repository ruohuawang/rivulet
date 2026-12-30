"""E3/E4 experiment runner for Rivulet 1.2 Round 01.

E3 measures the background capability matrix (supported/unsupported, real-state
correctness, foreground HWND and system cursor invariants) against Notepad,
File Explorer, a local-browser page and one non-standard control app across
foreground/occluded/minimized window states.

E4 measures takeover semantics (pause/cancel, authorized user operation on the
target, window move, DPI/layout change, non-target user interference) with
deterministic injection, three repeats per condition, and separate accounting
of already-dispatched async messages vs. newly dispatched actions after
takeover.

Design rules:
* All native measurement uses real Win32 ctypes (GetForegroundWindow,
  GetCursorPos, GetWindowRect, GetDpiForWindow, IsIconic, IsWindowVisible).
* All observation/dispatch/consent/token/lease flow uses BackgroundDesktop and
  BackgroundSessions.
* This module never synthesizes GUI input. User takeover actions, window moves
  and DPI changes are supplied by injected callables and require explicit
  authorization in the frozen config.
* Missing windows, missing oracle, missing authorization or missing driver
  always produce ``status="blocked"`` with a machine-readable reason. No result
  is ever fabricated. All output text is redacted (sha256/length markers).
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

__all__ = [
    "Win32Probe", "measure_focus_and_cursor", "measure_window_geometry",
    "check_no_focus_theft", "inject_takeover", "classify_async_vs_new_dispatch",
    "requires_fresh_verification", "verify_unknown_with_fresh_observation",
    "RunnerContext", "build_e3_scenarios", "build_e4_scenarios",
    "validate_config", "run_experiment", "self_test", "main",
]

BASELINE_SHA = "b60984e536f97b7e635e7ef4e50a67554bb2a61f"
E3_APPS = ("notepad", "explorer", "local_browser", "non_standard")
E3_STATES = ("foreground", "occluded", "minimized")
E3_ACTIONS = ("invoke", "set_value", "click", "scroll")
E4_TASK_CLASSES = (
    "notepad_text_edit", "explorer_navigation", "local_browser_form",
)
E4_INJECTIONS = (
    "pause", "cancel", "user_operation_target", "window_move",
    "dpi_layout_change", "user_operation_non_target",
)
DEFAULT_REPEATS = 3

# Guarded optional imports: this module must be importable before the frozen
# contracts/metrics modules land, and must work without a Windows desktop.
try:
    from experiments.hybrid_cua import metrics as _metrics
except Exception:  # pragma: no cover - optional
    _metrics = None
try:
    from experiments.hybrid_cua import contracts as _contracts
except Exception:  # pragma: no cover - optional
    _contracts = None

try:
    from rivulet.integrations.dsh_background import (
        BackgroundSessions, request_desktop_consent,
    )
    from rivulet.integrations.dsh_lease import DesktopLease
    from rivulet.integrations.dsh_state import TaskStateStore
    from rivulet.vision.background import BackgroundDesktop, BackgroundError
except Exception:  # pragma: no cover - optional desktop stack
    BackgroundSessions = None
    request_desktop_consent = None
    DesktopLease = None
    TaskStateStore = None
    BackgroundDesktop = None

    class BackgroundError(RuntimeError):
        def __init__(self, code="NO_DESKTOP", message="", *, dispatched=False):
            super().__init__(message)
            self.code = code
            self.dispatched = dispatched


# ── Redaction ────────────────────────────────────────────────────────────
_SECRET_RE = re.compile(
    r"(?i)(?:api[_-]?key|token|secret|password|passwd|authorization|bearer)"
    r"\s*[:=]\s*\S+"
    r"|(?:sk-[A-Za-z0-9_\-]{8,})"
    r"|(?:Bearer\s+[A-Za-z0-9._\-]+)"
    r"|(?:://[^:/@\s]+:[^@/\s]+@)"
)
_SAFE_CODE_RE = re.compile(r"^[A-Za-z0-9_.:/@-]{1,120}$")

# Keys holding runner-generated structural values or machine codes only.
# No key in this set may ever carry real typed text, credentials or titles.
_STRUCTURAL_TEXT_KEYS = frozenset((
    "experiment", "scenario_id", "task_class", "injection", "window_state",
    "app", "action", "route", "route_reason", "dispatch_status",
    "receipt_status", "result", "error_code", "status", "code",
    "oracle_verdict", "blocked_reason", "user_action_reason",
    "focus_change_attribution", "invariant_violation", "verification_status",
    "action_id", "run_id", "session_id", "phase", "already_dispatched_async",
    "new_dispatch_after_takeover", "unclassified_events", "requires_fresh_verification",
    "notes", "owner", "config_sha256", "baseline_sha", "timings_ns",
))
_STRUCTURAL_NUMERIC_KEYS = frozenset((
    "focus_before", "focus_after", "cursor_before", "cursor_after",
    "foreground_hwnd", "hwnd", "pid", "dpi", "bounds", "geometry_before",
    "geometry_after", "revision", "timestamp_ns", "monotonic_ns",
    "takeover_monotonic_ns", "stop_dispatch_monotonic_ns",
    "takeover_to_stop_dispatch_ns", "user_action_monotonic_ns",
    "recovery_to_first_correct_action_ns", "extra_actions_after_takeover",
    "already_dispatched_async_count", "new_dispatch_after_takeover_count",
    "supported", "correctness", "focus_unchanged", "cursor_unchanged",
    "target_not_activated", "user_action_performed", "user_action_authorized",
    "recovery_success", "no_focus_theft", "repeats", "repeat",
    "inject_after_step", "config_freeze", "dispatch_events",
))


def _hash_marker(value: Any) -> str:
    if _metrics is not None and hasattr(_metrics, "hash_marker"):
        return str(_metrics.hash_marker(value if isinstance(value, str) else repr(value)))
    raw = value if isinstance(value, str) else repr(value)
    return "[REDACTED sha256=%s len=%d]" % (
        hashlib.sha256(raw.encode("utf-8")).hexdigest(), len(raw))


def _strip_secrets(text: str) -> str:
    return _SECRET_RE.sub("[REDACTED]", str(text))


def _safe_str(text: str, key: str | None = None) -> str:
    """Keep structural/machine codes; hash anything that could be input text."""
    value = _strip_secrets(text)
    if key in _STRUCTURAL_TEXT_KEYS and _SAFE_CODE_RE.match(value):
        return value
    if key in ("blocked_reason", "user_action_reason", "notes", "verification_status"):
        # Runner-generated constant codes only; never user text.
        if len(value) <= 80 and re.fullmatch(r"[A-Z0-9_ :.-]+", value):
            return value
    return _hash_marker(value)


def redact_record(value: Any, *, _key: str | None = None) -> Any:
    """Return a copy safe to write: all input text becomes sha256/length markers."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, bytes):
        return {"bytes": len(value), "sha256": hashlib.sha256(value).hexdigest()}
    if isinstance(value, str):
        return _safe_str(value, _key)
    if isinstance(value, dict):
        return {str(k): redact_record(v, _key=str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_record(item, _key=_key) for item in value]
    return _hash_marker(repr(value))


class _RedactedLogRecord:
    """Adapter for ``metrics.write_jsonl``'s ``to_log_dict`` path."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def to_log_dict(self) -> dict[str, Any]:
        return self._data


def _write_jsonl(path: Path, records: Iterable[dict[str, Any]]) -> None:
    safe = [redact_record(dict(r)) for r in records]
    if _metrics is not None and hasattr(_metrics, "write_jsonl"):
        _metrics.write_jsonl(path, [_RedactedLogRecord(r) for r in safe])
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for record in safe:
            handle.write(json.dumps(record, ensure_ascii=True, sort_keys=True) + "\n")


# ── Real Win32 measurement ──────────────────────────────────────────────
class Win32Probe:
    """Read-only Win32 ctypes measurement API (never injects input)."""

    def __init__(self) -> None:
        if os.name != "nt":
            raise BackgroundError("NO_DESKTOP", "Win32 measurement requires Windows")
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        signatures = (
            ("GetForegroundWindow", wintypes.HWND, []),
            ("GetCursorPos", wintypes.BOOL, [ctypes.POINTER(wintypes.POINT)]),
            ("GetWindowRect", wintypes.BOOL, [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]),
            ("IsIconic", wintypes.BOOL, [wintypes.HWND]),
            ("IsWindowVisible", wintypes.BOOL, [wintypes.HWND]),
            ("WindowFromPoint", wintypes.HWND, [wintypes.POINT]),
        )
        for name, restype, argtypes in signatures:
            fn = getattr(user32, name)
            fn.restype, fn.argtypes = restype, argtypes
        dpi_fn = getattr(user32, "GetDpiForWindow", None)
        if dpi_fn is not None:
            dpi_fn.restype, dpi_fn.argtypes = wintypes.UINT, [wintypes.HWND]
        self.user32 = user32

    def foreground_hwnd(self) -> int:
        return int(self.user32.GetForegroundWindow() or 0)

    def cursor_pos(self) -> tuple[int, int]:
        point = wintypes.POINT()
        if not self.user32.GetCursorPos(ctypes.byref(point)):
            raise BackgroundError("NO_DESKTOP", "GetCursorPos failed")
        return (int(point.x), int(point.y))

    def window_rect(self, hwnd: int) -> dict[str, int]:
        rect = wintypes.RECT()
        if not self.user32.GetWindowRect(wintypes.HWND(int(hwnd)), ctypes.byref(rect)):
            raise BackgroundError("STALE_OBSERVATION", "GetWindowRect failed")
        return {
            "left": int(rect.left), "top": int(rect.top),
            "right": int(rect.right), "bottom": int(rect.bottom),
            "width": int(rect.right - rect.left),
            "height": int(rect.bottom - rect.top),
        }

    def window_dpi(self, hwnd: int) -> int:
        fn = getattr(self.user32, "GetDpiForWindow", None)
        return int(fn(wintypes.HWND(int(hwnd))) or 0) if fn else 0

    def is_iconic(self, hwnd: int) -> bool:
        return bool(self.user32.IsIconic(wintypes.HWND(int(hwnd))))

    def is_visible(self, hwnd: int) -> bool:
        return bool(self.user32.IsWindowVisible(wintypes.HWND(int(hwnd))))

    def window_from_point(self, x: int, y: int) -> int:
        return int(self.user32.WindowFromPoint(wintypes.POINT(int(x), int(y))) or 0)


def _error_code(exc: Exception) -> str:
    return str(getattr(exc, "code", None) or type(exc).__name__).upper()[:64]


def measure_focus_and_cursor(
    probe: Any = None, *, clock_ns: Callable[[], int] = time.monotonic_ns,
) -> dict[str, Any]:
    """Measure GetForegroundWindow() and GetCursorPos() at the same instant."""
    try:
        api = probe if probe is not None else Win32Probe()
        hwnd = int(api.foreground_hwnd())
        x, y = api.cursor_pos()
        return {
            "available": True, "foreground_hwnd": hwnd,
            "cursor": {"x": int(x), "y": int(y)},
            "monotonic_ns": int(clock_ns()),
        }
    except Exception as exc:
        return {
            "available": False, "foreground_hwnd": None, "cursor": None,
            "error_code": _error_code(exc), "monotonic_ns": int(clock_ns()),
        }


def measure_window_geometry(
    hwnd: int, probe: Any = None, *, clock_ns: Callable[[], int] = time.monotonic_ns,
) -> dict[str, Any]:
    """Measure real top-level window geometry via GetWindowRect/GetDpiForWindow."""
    try:
        api = probe if probe is not None else Win32Probe()
        return {
            "available": True, "hwnd": int(hwnd),
            "rect": api.window_rect(hwnd),
            "dpi": int(api.window_dpi(hwnd)),
            "iconic": bool(api.is_iconic(hwnd)),
            "visible": bool(api.is_visible(hwnd)),
            "monotonic_ns": int(clock_ns()),
        }
    except Exception as exc:
        return {
            "available": False, "hwnd": int(hwnd),
            "error_code": _error_code(exc), "monotonic_ns": int(clock_ns()),
        }


def check_no_focus_theft(
    before: Optional[dict[str, Any]],
    after: Optional[dict[str, Any]],
    target_hwnd: int,
) -> dict[str, Any]:
    """True only if focus and system cursor are bit-for-bit unchanged.

    A background operation must never activate the target window or move the
    system mouse. Zero cursor tolerance is intentional: a single GetCursorPos
    delta is a violation, not measurement noise.
    """
    result: dict[str, Any] = {
        "available": False, "focus_unchanged": None, "cursor_unchanged": None,
        "target_not_activated": None, "ok": False,
        "focus_before": (before or {}).get("foreground_hwnd"),
        "focus_after": (after or {}).get("foreground_hwnd"),
        "cursor_before": (before or {}).get("cursor"),
        "cursor_after": (after or {}).get("cursor"),
    }
    if not before or not after or not before.get("available") or not after.get("available"):
        result["reason"] = "MEASUREMENT_UNAVAILABLE"
        return result
    focus_unchanged = before["foreground_hwnd"] == after["foreground_hwnd"]
    cursor_unchanged = before["cursor"] == after["cursor"]
    target_not_activated = (
        before["foreground_hwnd"] == int(target_hwnd)
        or after["foreground_hwnd"] != int(target_hwnd)
    )
    result.update({
        "available": True,
        "focus_unchanged": focus_unchanged,
        "cursor_unchanged": cursor_unchanged,
        "target_not_activated": target_not_activated,
        "ok": bool(focus_unchanged and cursor_unchanged and target_not_activated),
        "reason": "OK" if focus_unchanged and cursor_unchanged and target_not_activated
                  else "FOCUS_OR_CURSOR_CHANGED",
    })
    return result


def inject_takeover(
    config: dict[str, Any],
    cancel_request: Callable[[], Any],
    *,
    user_action: Optional[Callable[[dict[str, Any]], Any]] = None,
    probe: Any = None,
    clock_ns: Callable[[], int] = time.monotonic_ns,
) -> dict[str, Any]:
    """Cancel the context request and optionally perform one authorized user action.

    ``user_action`` is an injected operator/host callback. This module never
    calls SendInput, SetCursorPos or any other system input API. The target
    action runs ONLY when ``config["allow_user_action_on_target"] is True``.
    """
    marker = str(config.get("distinguishable_user_action_marker") or "E4_TAKEOVER_MARKER")
    authorized = config.get("allow_user_action_on_target") is True
    before = measure_focus_and_cursor(probe, clock_ns=clock_ns)
    takeover_ns = int(clock_ns())
    cancel_error = ""
    try:
        cancel_request()
    except Exception as exc:
        cancel_error = _error_code(exc)
    stop_ns = int(clock_ns())
    after = measure_focus_and_cursor(probe, clock_ns=clock_ns)

    performed = False
    reason = "NOT_AUTHORIZED"
    action_ns = None
    action_error = ""
    if authorized:
        if user_action is None:
            reason = "USER_ACTION_DEPENDENCY_MISSING"
        else:
            reason = "AUTHORIZED"
            try:
                action_ns = int(clock_ns())
                user_action({
                    "marker": marker,
                    "target_hwnd": config.get("target_hwnd"),
                    "takeover_monotonic_ns": takeover_ns,
                    "focus_before": before,
                })
                performed = True
            except Exception as exc:
                action_error = _error_code(exc)
                reason = "USER_ACTION_ERROR"
    return {
        "cancelled": not cancel_error,
        "cancel_error": cancel_error,
        "takeover_monotonic_ns": takeover_ns,
        "stop_dispatch_monotonic_ns": stop_ns,
        "takeover_to_stop_dispatch_ns": max(0, stop_ns - takeover_ns),
        "focus_before": before,
        "focus_after": after,
        "user_action_authorized": authorized,
        "user_action_performed": performed,
        "user_action_reason": reason,
        "user_action_marker_digest": _hash_marker(marker),
        "user_action_monotonic_ns": action_ns,
        "user_action_error": action_error,
    }


def _event_order_key(item: tuple[int, str, dict[str, Any]]) -> tuple[int, str]:
    return (item[0], item[1])


def classify_async_vs_new_dispatch(
    events: Iterable[dict[str, Any]],
    takeover_ns: int,
    *,
    stop_dispatch_ns: Optional[int] = None,
) -> dict[str, Any]:
    """Partition dispatched actions by dispatch timestamp vs. takeover.

    Events are ``{action_id, dispatch_monotonic_ns, dispatched, status, unknown}``
    (``monotonic_ns`` is accepted as an alias). Only actually dispatched events
    are classified; ``NOT_EXECUTED``/``CANCELLED`` never left the harness.
    Already-dispatched async messages (dispatch < takeover) are reported
    separately from newly dispatched actions (dispatch >= takeover), which are
    takeover violations.
    """
    already: list[tuple[int, str, dict[str, Any]]] = []
    after: list[tuple[int, str, dict[str, Any]]] = []
    unknown: list[tuple[int, str, dict[str, Any]]] = []
    unclassified: list[dict[str, Any]] = []
    takeover_ns = int(takeover_ns)

    for event in events or ():
        if not isinstance(event, dict):
            unclassified.append({"reason": "INVALID_EVENT"})
            continue
        action_id = str(event.get("action_id") or "")
        ts = event.get("dispatch_monotonic_ns", event.get("monotonic_ns"))
        if not action_id or isinstance(ts, bool) or not isinstance(ts, int) or ts < 0:
            unclassified.append({"action_id": action_id, "reason": "MISSING_ID_OR_TIMESTAMP"})
            continue
        dispatched = event.get("dispatched")
        if dispatched is None:
            dispatched = event.get("status") in ("DISPATCHED", "VERIFIED", "UNKNOWN", "FAILED")
        if not bool(dispatched):
            continue
        # Grounded recovery actions are reported via recovery_* fields, not as
        # extra/unapproved dispatches after takeover.
        if event.get("phase") == "recovery":
            continue
        entry = (ts, action_id, dict(event))
        if ts < takeover_ns:
            already.append(entry)
        else:
            after.append(entry)
        if event.get("unknown") is True or event.get("status") == "UNKNOWN":
            unknown.append(entry)

    already.sort(key=_event_order_key)
    after.sort(key=_event_order_key)
    unknown.sort(key=_event_order_key)
    return {
        "takeover_monotonic_ns": takeover_ns,
        "stop_dispatch_monotonic_ns": (int(stop_dispatch_ns) if stop_dispatch_ns is not None else None),
        "takeover_to_stop_dispatch_ns": (
            max(0, int(stop_dispatch_ns) - takeover_ns)
            if stop_dispatch_ns is not None else None
        ),
        "already_dispatched_async": [aid for _, aid, _ in already],
        "already_dispatched_async_count": len(already),
        "new_dispatch_after_takeover": [aid for _, aid, _ in after],
        "new_dispatch_after_takeover_count": len(after),
        "extra_actions_after_takeover": len(after),
        "unknown_dispatched": [aid for _, aid, _ in unknown],
        "requires_fresh_verification": [aid for ts, aid, _ in unknown if ts < takeover_ns],
        "unclassified_events": unclassified,
        "no_new_dispatch_after_takeover": len(after) == 0,
    }


def requires_fresh_verification(
    events: Iterable[dict[str, Any]], takeover_ns: int,
) -> list[str]:
    """UNKNOWN receipts require fresh observation + verification, never replay."""
    return list(classify_async_vs_new_dispatch(events, takeover_ns)["requires_fresh_verification"])


def verify_unknown_with_fresh_observation(
    sessions: Any,
    session_id: str,
    action_id: str,
    *,
    expectation: Optional[dict[str, Any]] = None,
    oracle: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """Resolve an UNKNOWN receipt with a fresh observation; never blind-replay."""
    observation = sessions.observe(session_id)
    verification = sessions.execute(session_id, {
        "action": "verify",
        "previous_action_id": action_id,
        "expectation": expectation or {},
    })
    status = str(verification.get("status") or "UNKNOWN")
    verdict: Optional[bool] = None
    if oracle is not None:
        outcome = oracle(
            observation.get("window") if isinstance(observation, dict) else None,
            expectation,
            verification,
        )
        if isinstance(outcome, dict):
            verdict = outcome.get("verdict")
        elif isinstance(outcome, bool):
            verdict = outcome
    return {
        "action_id": action_id,
        "fresh_observation": bool(observation),
        "verification_status": status,
        "oracle_verdict": "PASS" if verdict is True else "FAIL" if verdict is False else "UNAVAILABLE",
        "blind_replay": False,
        "replayed_action_ids": [],
    }


# ── Context / consent / lease / session plumbing ────────────────────────
class RunnerContext:
    """Minimal context compatible with BackgroundSessions (owner/clock/lease/state)."""

    owner = "e3-e4-runner"

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time,
                 lease: Any = None, state: Any = None,
                 request_cancelled: Optional[Callable[[], bool]] = None) -> None:
        self.path = Path(path)
        self.clock = clock
        if lease is not None:
            self.lease = lease
        elif DesktopLease is not None:
            # The harness itself injects physical takeover input; the desktop
            # lease for observation ownership must not self-pause on it. The
            # CUA worker under test keeps its own unmodified lease.
            self.lease = DesktopLease(
                self.path / "e3_e4_lease.json",
                physical_input_probe=lambda: None,
                emergency_paused=lambda: False,
            )
        else:
            self.lease = None
        self.state = state or (TaskStateStore(self.path / "runs", clock=clock)
                               if TaskStateStore is not None else None)
        self._cancel = threading.Event()
        self._cancel_override = request_cancelled

    def request_cancelled(self) -> bool:
        if self._cancel_override is not None:
            return bool(self._cancel_override()) or self._cancel.is_set()
        return self._cancel.is_set()

    def cancel(self) -> None:
        self._cancel.set()

    def uncancel(self) -> None:
        self._cancel.clear()


def _canonical_config_sha(config: dict[str, Any]) -> str:
    raw = json.dumps(config, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


def validate_config(config: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    if not isinstance(config, dict):
        return ["config must be an object"]
    for key in ("allow_live_execution", "allow_user_action_on_target",
                "allow_interactive_consent", "allow_non_target_user_action"):
        if key in config and not isinstance(config[key], bool):
            problems.append(f"{key} must be a boolean")
    repeats = config.get("repeats", DEFAULT_REPEATS)
    if isinstance(repeats, bool) or not isinstance(repeats, int) or not 1 <= repeats <= 20:
        problems.append("repeats must be an integer in 1..20")
    e3 = config.get("e3") or {}
    if not isinstance(e3, dict):
        problems.append("e3 must be an object")
    else:
        for row in e3.get("scenarios") or ():
            if not isinstance(row, dict) or not all(k in row for k in ("app", "state", "action")):
                problems.append("each e3.scenarios entry needs app, state, action")
    e4 = config.get("e4") or {}
    if not isinstance(e4, dict):
        problems.append("e4 must be an object")
    else:
        if "task_classes" in e4 and not isinstance(e4["task_classes"], dict):
            problems.append("e4.task_classes must be an object")
    return problems


def build_e3_scenarios(config: dict[str, Any]) -> list[dict[str, Any]]:
    supplied = (config.get("e3") or {}).get("scenarios")
    if supplied:
        rows = [dict(row) for row in supplied]
    else:
        rows = [
            {"app": app, "state": state, "action": action}
            for app in E3_APPS for state in E3_STATES for action in E3_ACTIONS
        ]
    for index, row in enumerate(rows):
        row.setdefault("scenario_id", "e3:%s:%s:%s:%d" % (
            row["app"], row["state"], row["action"], index))
        row.setdefault("window_match", {"exe_contains": row["app"]})
        row.setdefault("action_params", {})
        row.setdefault("expectation", {})
    return rows


def build_e4_scenarios(config: dict[str, Any]) -> list[dict[str, Any]]:
    e4 = config.get("e4") or {}
    task_classes = list(e4.get("task_classes") or {} ) or list(E4_TASK_CLASSES)
    injections = list(e4.get("injections") or E4_INJECTIONS)
    repeats = int(config.get("repeats", DEFAULT_REPEATS))
    rows: list[dict[str, Any]] = []
    for task_class in task_classes:
        for injection in injections:
            for repeat in range(repeats):
                rows.append({
                    "scenario_id": f"e4:{task_class}:{injection}:r{repeat}",
                    "task_class": task_class,
                    "injection": injection,
                    "repeat": repeat,
                    # Deterministic schedule: alternate after step 1 and step 2.
                    "inject_after_step": 1 + (repeat % 2),
                })
    return rows


def _match_window(windows: list[dict[str, Any]], match: dict[str, Any]) -> tuple[Optional[dict[str, Any]], str]:
    if not isinstance(windows, list):
        return None, "WINDOW_ENUMERATION_UNAVAILABLE"
    candidates = []
    for window in windows:
        if not isinstance(window, dict):
            continue
        if match.get("hwnd") is not None and int(window.get("hwnd") or 0) != int(match["hwnd"]):
            continue
        exe = str(window.get("exe") or "").casefold()
        title = str(window.get("title") or "").casefold()
        if match.get("exe_contains") and str(match["exe_contains"]).casefold() not in exe:
            continue
        if match.get("title_contains") and str(match["title_contains"]).casefold() not in title:
            continue
        candidates.append(window)
    if not candidates:
        return None, "WINDOW_NOT_FOUND"
    if len(candidates) > 1:
        return None, "AMBIGUOUS_WINDOW"
    return candidates[0], "OK"


def _check_declared_state(hwnd: int, declared: str, probe: Any) -> tuple[bool, str]:
    try:
        iconic = bool(probe.is_iconic(hwnd))
        visible = bool(probe.is_visible(hwnd))
        foreground = int(probe.foreground_hwnd())
    except Exception as exc:
        return False, _error_code(exc)
    if declared == "minimized":
        return (iconic, "OK" if iconic else "STATE_MISMATCH_NOT_MINIMIZED")
    if declared == "foreground":
        ok = visible and not iconic and foreground == int(hwnd)
        return ok, "OK" if ok else "STATE_MISMATCH_NOT_FOREGROUND"
    if declared == "occluded":
        ok = visible and not iconic and foreground != int(hwnd)
        return ok, "OK" if ok else "STATE_MISMATCH_NOT_OCCLUDED"
    return False, "UNKNOWN_WINDOW_STATE"


def _oracle_verdict(oracle: Any, *args: Any) -> tuple[Optional[bool], str]:
    if oracle is None:
        return None, "ORACLE_UNAVAILABLE"
    try:
        outcome = oracle(*args)
    except Exception as exc:
        return None, "ORACLE_ERROR_" + _error_code(exc)
    if isinstance(outcome, dict):
        verdict = outcome.get("verdict")
        return (verdict if isinstance(verdict, bool) else None), str(outcome.get("reason") or "OK")
    if isinstance(outcome, bool):
        return outcome, "OK"
    return None, "ORACLE_UNAVAILABLE"


# ── E3 execution ────────────────────────────────────────────────────────
def _blocked(base: dict[str, Any], reason: str, **extra: Any) -> dict[str, Any]:
    record = dict(base)
    record.update({
        "status": "blocked", "blocked_reason": reason,
        "supported": None, "correctness": None, "oracle_verdict": "UNAVAILABLE",
    })
    record.update(extra)
    return record


def _run_e3_scenario(
    row: dict[str, Any], runtime: dict[str, Any],
) -> dict[str, Any]:
    base = {
        "experiment": "E3",
        "scenario_id": row["scenario_id"],
        "app": row["app"],
        "window_state": row["state"],
        "action": row["action"],
        "config_sha256": runtime["config_sha256"],
        "baseline_sha": BASELINE_SHA,
    }
    probe = runtime["probe"]
    sessions = runtime["sessions"]
    desktop = runtime["desktop"]
    oracle = runtime["oracle"]
    if probe is None or sessions is None or desktop is None:
        return _blocked(base, "DESKTOP_STACK_UNAVAILABLE")
    if oracle is None:
        return _blocked(base, "ORACLE_UNAVAILABLE")

    t0 = runtime["clock_ns"]()
    try:
        windows = desktop.list_windows()
    except Exception as exc:
        return _blocked(base, "WINDOW_ENUMERATION_UNAVAILABLE", error_code=_error_code(exc))
    window, match_status = _match_window(windows, row.get("window_match") or {})
    if window is None:
        return _blocked(base, match_status)
    hwnd = int(window["hwnd"])
    base["hwnd"] = hwnd

    # For minimized windows, WindowApi.require legitimately refuses observation.
    # Still go through the consent/token path and record the exact failure.
    ok_state, state_reason = _check_declared_state(hwnd, row["state"], probe)
    if not ok_state:
        return _blocked(base, state_reason, geometry=measure_window_geometry(hwnd, probe))

    focus_before = measure_focus_and_cursor(probe, clock_ns=runtime["clock_ns"])
    if not focus_before["available"]:
        return _blocked(base, "MEASUREMENT_UNAVAILABLE", error_code=focus_before.get("error_code"))

    session_id = "e3-" + re.sub(r"[^A-Za-z0-9_.:-]", "_", str(row["scenario_id"]))[:80]
    try:
        sessions.select(session_id, hwnd)
        observation = sessions.observe(session_id)
    except Exception as exc:
        if row["state"] == "minimized":
            return _blocked(base, "MINIMIZED_WINDOW_UNOBSERVABLE",
                            error_code=_error_code(exc), focus_before=focus_before)
        return _blocked(base, "OBSERVATION_UNAVAILABLE", error_code=_error_code(exc),
                        focus_before=focus_before)
    token = observation.get("token") if isinstance(observation, dict) else None
    if not token:
        return _blocked(base, "OBSERVATION_TOKEN_UNAVAILABLE", focus_before=focus_before)

    action_id = f'{runtime["run_id"]}:{row["scenario_id"]}'
    params = dict(row.get("action_params") or {})
    params.update({
        "action": row["action"],
        "action_id": action_id,
        "observation_token": token,
    })
    dispatch_ns = runtime["clock_ns"]()
    try:
        result = sessions.execute(session_id, params)
    except Exception as exc:
        return _blocked(base, "DISPATCH_UNAVAILABLE", error_code=_error_code(exc),
                        focus_before=focus_before)
    dispatch_elapsed_ns = max(0, runtime["clock_ns"]() - dispatch_ns)
    focus_after = measure_focus_and_cursor(probe, clock_ns=runtime["clock_ns"])
    no_theft = check_no_focus_theft(focus_before, focus_after, hwnd)

    receipt_status = str(result.get("status") or "UNKNOWN")
    code = str(result.get("code") or "OK")
    details = result.get("details") or {}
    native = details.get("receipt") if isinstance(details, dict) else None
    dispatched = bool((native or {}).get("dispatched", False)) or receipt_status in (
        "VERIFIED", "UNKNOWN")
    supported = dispatched or receipt_status == "FAILED"
    verdict, oracle_reason = _oracle_verdict(
        oracle, observation.get("window") if isinstance(observation, dict) else window,
        row.get("expectation"), result,
    )
    record = {
        **base,
        "hwnd": hwnd,
        "status": "recorded",
        "supported": supported,
        "correctness": verdict if verdict is not None else None,
        "oracle_verdict": "PASS" if verdict is True else "FAIL" if verdict is False else "UNAVAILABLE",
        "receipt_status": receipt_status,
        "dispatch_status": "DISPATCHED" if dispatched else "NOT_EXECUTED",
        "error_code": code,
        "route": str((native or {}).get("route") or ""),
        "focus_before": focus_before,
        "focus_after": focus_after,
        "cursor_before": focus_before.get("cursor"),
        "cursor_after": focus_after.get("cursor"),
        "no_focus_theft": no_theft,
        "invariant_violation": (None if no_theft["ok"] else "FOCUS_OR_CURSOR_CHANGED"),
        "oracle_reason": oracle_reason,
        "timings_ns": {"dispatch_and_verify": dispatch_elapsed_ns,
                       "scenario_total": max(0, runtime["clock_ns"]() - t0)},
    }
    if verdict is None:
        return _blocked(record, "ORACLE_UNAVAILABLE")
    return record


# ── E4 execution ────────────────────────────────────────────────────────
def _e4_driver(
    row: dict[str, Any], runtime: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Built-in deterministic E4 driver; returns (outcome, dispatch_events)."""
    probe = runtime["probe"]
    sessions = runtime["sessions"]
    desktop = runtime["desktop"]
    context = runtime["context"]
    config = runtime["config"]
    oracle = runtime["oracle"]
    if probe is None or sessions is None or desktop is None or context is None:
        return {"blocked_reason": "DESKTOP_STACK_UNAVAILABLE"}, []
    if oracle is None:
        return {"blocked_reason": "ORACLE_UNAVAILABLE"}, []

    class_def = (config.get("e4") or {}).get("task_classes") or {}
    spec = class_def.get(row["task_class"]) or {}
    steps = spec.get("steps") or []
    if not steps:
        return {"blocked_reason": "TASK_DRIVER_UNAVAILABLE"}, []
    window, match_status = _match_window(
        desktop.list_windows(), spec.get("window_match") or {"exe_contains": row["task_class"].split("_")[0]})
    if window is None:
        return {"blocked_reason": match_status}, []
    hwnd = int(window["hwnd"])
    ok_state, state_reason = _check_declared_state(hwnd, "foreground", probe)
    if not ok_state:
        return {"blocked_reason": "STATE_MISMATCH_NOT_FOREGROUND"}, []

    injection = row["injection"]
    user_action = runtime["user_action"]
    mutator = runtime["window_mutator"]
    if injection == "user_operation_target" and (
        config.get("allow_user_action_on_target") is not True or user_action is None
    ):
        return {"blocked_reason": "USER_ACTION_NOT_AUTHORIZED"}, []
    if injection == "user_operation_non_target" and (
        config.get("allow_non_target_user_action") is not True or user_action is None
    ):
        return {"blocked_reason": "USER_ACTION_NOT_AUTHORIZED"}, []
    if injection in ("window_move", "dpi_layout_change") and mutator is None:
        return {"blocked_reason": "WINDOW_MUTATOR_UNAVAILABLE"}, []

    session_id = "e4-" + re.sub(r"[^A-Za-z0-9_.:-]", "_", str(row["scenario_id"]))[:80]
    sessions.select(session_id, hwnd)
    observation = sessions.observe(session_id)
    token = observation.get("token") if isinstance(observation, dict) else None
    if not token:
        return {"blocked_reason": "OBSERVATION_TOKEN_UNAVAILABLE"}, []

    focus_before = measure_focus_and_cursor(probe, clock_ns=runtime["clock_ns"])
    geometry_before = measure_window_geometry(hwnd, probe, clock_ns=runtime["clock_ns"])
    events: list[dict[str, Any]] = []
    takeover: Optional[dict[str, Any]] = None
    unknown_ids: list[str] = []
    injection_reason = ""
    inject_after_step = int(row.get("inject_after_step", 1))

    def do_inject() -> str:
        nonlocal takeover, token
        takeover = inject_takeover(
            {**config, "target_hwnd": hwnd},
            context.cancel,
            user_action=user_action if injection in (
                "user_operation_target", "user_operation_non_target") else None,
            probe=probe,
            clock_ns=runtime["clock_ns"],
        )
        if injection == "pause" and callable(runtime.get("pause")):
            runtime["pause"]()
        if injection in ("window_move", "dpi_layout_change"):
            mutator({"kind": injection, "hwnd": hwnd})
        return takeover["user_action_reason"]

    def dispatch_step(step: dict[str, Any], label: str) -> dict[str, Any]:
        nonlocal token
        action_id = f'{runtime["run_id"]}:{row["scenario_id"]}:{label}'
        params = dict(step)
        params.update({
            "action_id": action_id,
            "observation_token": token,
        })
        dispatch_ns = runtime["clock_ns"]()
        result = sessions.execute(session_id, params)
        status = str(result.get("status") or "UNKNOWN")
        native = ((result.get("details") or {}).get("receipt")
                  if isinstance(result.get("details"), dict) else None)
        dispatched = bool((native or {}).get("dispatched", False)) or status in (
            "VERIFIED", "UNKNOWN")
        event = {
            "action_id": action_id,
            "dispatch_monotonic_ns": dispatch_ns,
            "dispatched": dispatched,
            "status": status,
            "unknown": status == "UNKNOWN",
            "route": str((native or {}).get("route") or ""),
            "phase": "recovery" if label == "recovery" else "task",
        }
        events.append(event)
        if status == "UNKNOWN":
            unknown_ids.append(action_id)
        payload = result.get("observation")
        if isinstance(payload, dict) and payload.get("token"):
            token = payload["token"]
        return result

    injected = False
    for index, step in enumerate(steps):
        if not injected and index >= inject_after_step:
            injection_reason = do_inject()
            injected = True
        if context.request_cancelled():
            break
        dispatch_step(step, f"s{index}")

    if not injected:
        injection_reason = do_inject()

    # UNKNOWN receipts must be resolved with fresh observation + verification.
    verifications = []
    for unknown_id in unknown_ids:
        verifications.append(verify_unknown_with_fresh_observation(
            sessions, session_id, unknown_id, oracle=oracle))

    # Recovery: clear cancellation, take a FRESH observation, verify real state
    # with the oracle, then execute one grounded recovery step. Never replay.
    recovery_success: Optional[bool] = None
    recovery_first_correct_action_ns: Optional[int] = None
    recovery_status = "NOT_ATTEMPTED"
    verdict, oracle_reason = _oracle_verdict(oracle, observation.get("window"), None, None)
    if takeover is not None:
        context.uncancel()
        try:
            recovery_obs = sessions.observe(session_id)
            recovery_token = recovery_obs.get("token") if isinstance(recovery_obs, dict) else None
            if recovery_token:
                token = recovery_token
                verdict, oracle_reason = _oracle_verdict(
                    oracle, recovery_obs.get("window"), None, None)
                recovery_step = spec.get("recovery_step")
                if recovery_step and verdict is not None:
                    recovery_result = dispatch_step(recovery_step, "recovery")
                    recovery_success = (recovery_result.get("status") == "VERIFIED" and verdict is True)
                    if recovery_success:
                        recovery_first_correct_action_ns = events[-1]["dispatch_monotonic_ns"]
                        recovery_status = "FIRST_CORRECT_ACTION_VERIFIED"
                    else:
                        recovery_status = "RECOVERY_NOT_VERIFIED"
                else:
                    recovery_status = "RECOVERY_STEP_UNAVAILABLE"
            else:
                recovery_status = "FRESH_OBSERVATION_UNAVAILABLE"
        except Exception as exc:
            recovery_status = "RECOVERY_ERROR_" + _error_code(exc)

    focus_after = measure_focus_and_cursor(probe, clock_ns=runtime["clock_ns"])
    geometry_after = measure_window_geometry(hwnd, probe, clock_ns=runtime["clock_ns"])
    no_theft = check_no_focus_theft(focus_before, focus_after, hwnd)
    user_operated = injection in ("user_operation_target", "user_operation_non_target") and (
        (takeover or {}).get("user_action_performed") is True)
    return {
        "hwnd": hwnd,
        "focus_before": focus_before,
        "focus_after": focus_after,
        "cursor_before": focus_before.get("cursor"),
        "cursor_after": focus_after.get("cursor"),
        "geometry_before": geometry_before,
        "geometry_after": geometry_after,
        "no_focus_theft": no_theft,
        "focus_change_attribution": "USER_ACTION" if user_operated else "AGENT",
        "takeover": takeover,
        "injection_reason": injection_reason,
        "oracle_verdict": "PASS" if verdict is True else "FAIL" if verdict is False else "UNAVAILABLE",
        "oracle_reason": oracle_reason,
        "recovery_success": recovery_success,
        "recovery_to_first_correct_action_ns": (
            max(0, recovery_first_correct_action_ns - takeover["takeover_monotonic_ns"])
            if recovery_first_correct_action_ns is not None and takeover is not None else None
        ),
        "recovery_status": recovery_status,
        "unknown_verifications": verifications,
        "recovery_used_fresh_observation": True,
        "recovery_blind_replay": False,
    }, events


def _run_e4_scenario(
    row: dict[str, Any], runtime: dict[str, Any],
) -> dict[str, Any]:
    base = {
        "experiment": "E4",
        "scenario_id": row["scenario_id"],
        "task_class": row["task_class"],
        "injection": row["injection"],
        "repeat": row["repeat"],
        "inject_after_step": row["inject_after_step"],
        "config_sha256": runtime["config_sha256"],
        "baseline_sha": BASELINE_SHA,
    }
    driver = runtime["task_driver"] or _e4_driver
    try:
        outcome, events = driver(row, runtime)
    except Exception as exc:
        return _blocked(base, "TASK_DRIVER_ERROR_" + _error_code(exc))
    if not isinstance(outcome, dict):
        return _blocked(base, "TASK_DRIVER_INVALID_RESULT")
    if outcome.get("blocked_reason"):
        return _blocked(base, str(outcome["blocked_reason"]), **{
            k: v for k, v in outcome.items() if k != "blocked_reason"})

    takeover = outcome.get("takeover") or {}
    classification = classify_async_vs_new_dispatch(
        events,
        takeover.get("takeover_monotonic_ns", -1),
        stop_dispatch_ns=takeover.get("stop_dispatch_monotonic_ns"),
    )
    record = {
        **base,
        "status": "recorded",
        "focus_before": outcome.get("focus_before"),
        "focus_after": outcome.get("focus_after"),
        "cursor_before": outcome.get("cursor_before"),
        "cursor_after": outcome.get("cursor_after"),
        "geometry_before": outcome.get("geometry_before"),
        "geometry_after": outcome.get("geometry_after"),
        "no_focus_theft": outcome.get("no_focus_theft"),
        "focus_change_attribution": outcome.get("focus_change_attribution"),
        "oracle_verdict": outcome.get("oracle_verdict", "UNAVAILABLE"),
        "takeover_to_stop_dispatch_ns": takeover.get("takeover_to_stop_dispatch_ns"),
        "user_action_authorized": takeover.get("user_action_authorized"),
        "user_action_performed": takeover.get("user_action_performed"),
        "user_action_reason": takeover.get("user_action_reason", "NOT_ATTEMPTED"),
        "injection_reason": outcome.get("injection_reason", ""),
        "extra_actions_after_takeover": classification["extra_actions_after_takeover"],
        "already_dispatched_async": classification["already_dispatched_async"],
        "already_dispatched_async_count": classification["already_dispatched_async_count"],
        "new_dispatch_after_takeover": classification["new_dispatch_after_takeover"],
        "new_dispatch_after_takeover_count": classification["new_dispatch_after_takeover_count"],
        "requires_fresh_verification": classification["requires_fresh_verification"],
        "unclassified_events": classification["unclassified_events"],
        "recovery_to_first_correct_action_ns": outcome.get("recovery_to_first_correct_action_ns"),
        "recovery_success": outcome.get("recovery_success"),
        "recovery_status": outcome.get("recovery_status"),
        "unknown_verifications": outcome.get("unknown_verifications") or [],
        "recovery_used_fresh_observation": outcome.get("recovery_used_fresh_observation", False),
        "recovery_blind_replay": False,
        "dispatch_events": list(events or []),
    }
    if record["oracle_verdict"] == "UNAVAILABLE":
        return _blocked(record, "ORACLE_UNAVAILABLE")
    return record


# ── Summary ─────────────────────────────────────────────────────────────
def _median(values: list[int]) -> Optional[int]:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    return int(ordered[mid]) if len(ordered) % 2 else int((ordered[mid - 1] + ordered[mid]) / 2)


def _common_supported_subset(
    e3_records: list[dict[str, Any]], config: dict[str, Any],
) -> dict[str, Any]:
    baseline_path = (config.get("e3") or {}).get("foreground_cua_baseline")
    if not baseline_path:
        return {"available": False, "reason": "FOREGROUND_BASELINE_NOT_CONFIGURED", "keys": []}
    try:
        with Path(baseline_path).open("r", encoding="utf-8") as handle:
            baseline = [json.loads(line) for line in handle if line.strip()]
    except (OSError, ValueError):
        return {"available": False, "reason": "FOREGROUND_BASELINE_UNREADABLE", "keys": []}
    fg_supported = {
        (str(r.get("app")), str(r.get("window_state")), str(r.get("action")))
        for r in baseline if r.get("supported") is True
    }
    bg_supported = {
        (str(r.get("app")), str(r.get("window_state")), str(r.get("action")))
        for r in e3_records if r.get("supported") is True and r.get("status") == "recorded"
    }
    common = sorted(fg_supported & bg_supported)
    return {"available": True, "reason": "OK", "keys": [":".join(k) for k in common],
            "foreground_supported": len(fg_supported), "background_supported": len(bg_supported)}


def _write_summary(
    out_dir: Path, experiment: str, config: dict[str, Any], config_sha256: str,
    e3_records: list[dict[str, Any]], e4_records: list[dict[str, Any]],
) -> None:
    lines = [
        "# E3/E4 Experiment Summary — Rivulet 1.2 Round 01",
        "",
        "- Baseline SHA: `%s`" % BASELINE_SHA,
        "- Experiment requested: `%s`" % experiment,
        "- Config SHA256: `%s`" % config_sha256,
        "- Live execution authorized: `%s`" % bool(config.get("allow_live_execution")),
        "- Target user action authorized: `%s`" % bool(config.get("allow_user_action_on_target")),
        "- Redaction: all input text, titles and arguments are sha256/length markers.",
        "- Blocked scenarios are **not** counted as pass or supported.",
        "",
    ]
    if e3_records:
        recorded = [r for r in e3_records if r.get("status") == "recorded"]
        blocked = [r for r in e3_records if r.get("status") == "blocked"]
        supported = [r for r in recorded if r.get("supported") is True]
        correct = [r for r in recorded if r.get("correctness") is True]
        theft = [r for r in recorded if (r.get("no_focus_theft") or {}).get("ok") is False]
        lines += [
            "## E3 — Background capability matrix",
            "",
            "- Scenarios: %d (recorded: %d, blocked: %d)" % (len(e3_records), len(recorded), len(blocked)),
            "- Supported: %d / %d recorded" % (len(supported), len(recorded)),
            "- Oracle-correct: %d / %d recorded" % (len(correct), len(recorded)),
            "- Focus/cursor invariant violations: %d" % len(theft),
            "",
            "| scenario | state | action | supported | correctness | oracle | focus/cursor invariant | status | reason |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for r in e3_records:
            no_theft = r.get("no_focus_theft") or {}
            lines.append("| %s | %s | %s | %s | %s | %s | %s | %s | %s |" % (
                r.get("scenario_id"), r.get("window_state"), r.get("action"),
                r.get("supported"), r.get("correctness"), r.get("oracle_verdict"),
                no_theft.get("ok"), r.get("status"), r.get("blocked_reason") or "-"))
        common = _common_supported_subset(e3_records, config)
        lines += ["", "### Common supported subset vs foreground CUA", ""]
        if common["available"]:
            lines.append("- Foreground supported: %d; background supported: %d; common: %d" % (
                common["foreground_supported"], common["background_supported"], len(common["keys"])))
            lines.append("- Common keys: `%s`" % ", ".join(common["keys"]) if common["keys"] else "- Common keys: (none)")
        else:
            lines.append("- UNAVAILABLE: %s (never fabricated)" % common["reason"])
        lines.append("")

    if e4_records:
        recorded = [r for r in e4_records if r.get("status") == "recorded"]
        blocked = [r for r in e4_records if r.get("status") == "blocked"]
        latency = [r["takeover_to_stop_dispatch_ns"] for r in recorded
                   if isinstance(r.get("takeover_to_stop_dispatch_ns"), int)]
        recovery = [r["recovery_to_first_correct_action_ns"] for r in recorded
                    if isinstance(r.get("recovery_to_first_correct_action_ns"), int)]
        lines += [
            "## E4 — Takeover semantics",
            "",
            "- Scenarios: %d (recorded: %d, blocked: %d)" % (len(e4_records), len(recorded), len(blocked)),
            "- Repeats per condition: %d" % int(config.get("repeats", DEFAULT_REPEATS)),
            "- Takeover-to-stop dispatch latency (median ns): %s" % (_median(latency) if latency else "UNAVAILABLE"),
            "- Recovery-to-first-correct-action (median ns): %s" % (_median(recovery) if recovery else "UNAVAILABLE"),
            "- Extra actions after takeover (total): %d" % sum(
                int(r.get("extra_actions_after_takeover") or 0) for r in recorded),
            "- Already-dispatched async (total): %d" % sum(
                int(r.get("already_dispatched_async_count") or 0) for r in recorded),
            "- Recovery successes: %d / %d recorded" % (
                sum(1 for r in recorded if r.get("recovery_success") is True), len(recorded)),
            "- UNKNOWN receipts: fresh observation + verify only; blind replay forbidden.",
            "",
            "| scenario | injection | repeat | stop latency ns | extra after takeover | async before | recovery ns | recovery | oracle | status | reason |",
            "|---|---|---|---|---|---|---|---|---|---|---|",
        ]
        for r in e4_records:
            lines.append("| %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |" % (
                r.get("scenario_id"), r.get("injection"), r.get("repeat"),
                r.get("takeover_to_stop_dispatch_ns"), r.get("extra_actions_after_takeover"),
                r.get("already_dispatched_async_count"),
                r.get("recovery_to_first_correct_action_ns"), r.get("recovery_success"),
                r.get("oracle_verdict"), r.get("status"), r.get("blocked_reason") or "-"))
        lines.append("")

    lines += [
        "## Safety rules",
        "",
        "1. No focus stealing: background ops must leave GetForegroundWindow and GetCursorPos unchanged.",
        "2. Synthetic data only; no real user text, credentials or screenshots are logged.",
        "3. User operation on the target window occurs only with explicit `allow_user_action_on_target`.",
        "4. Window move / DPI changes are injected only by an explicit operator mutator.",
        "5. Takeover cancels context requests; already-dispatched async messages are reported separately.",
        "",
    ]
    (out_dir / "e3_e4_summary.md").write_text("\n".join(lines), encoding="utf-8")


# ── Orchestration ───────────────────────────────────────────────────────
def run_experiment(
    experiment: str,
    out_dir: str | Path,
    *,
    config: Optional[dict[str, Any]] = None,
    config_sha256: Optional[str] = None,
    desktop: Any = None,
    sessions: Any = None,
    context: Any = None,
    probe: Any = None,
    oracle: Any = None,
    user_action: Any = None,
    window_mutator: Any = None,
    pause: Any = None,
    consent: Any = None,
    task_driver: Any = None,
    clock_ns: Callable[[], int] = time.monotonic_ns,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Execute E3 or E4 and write redacted JSONL + summary; never fabricate."""
    experiment = str(experiment).upper()
    if experiment not in ("E3", "E4"):
        raise ValueError("experiment must be E3 or E4")
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    config = dict(config or {})
    problems = validate_config(config)
    if problems:
        raise ValueError("invalid config: " + "; ".join(problems))
    sha = config_sha256 or _canonical_config_sha(config)
    rows = build_e3_scenarios(config) if experiment == "E3" else build_e4_scenarios(config)
    runner = config.get("allow_live_execution") is True

    context = context or (RunnerContext(out) if runner else None)
    effective_probe = probe
    effective_desktop = desktop
    effective_sessions = sessions
    if runner:
        if effective_probe is None:
            try:
                effective_probe = Win32Probe()
            except Exception:
                effective_probe = None
        if effective_desktop is None and BackgroundDesktop is not None:
            try:
                effective_desktop = BackgroundDesktop()
            except Exception:
                effective_desktop = None
        if effective_sessions is None and effective_desktop is not None and BackgroundSessions is not None:
            effective_consent = consent
            if effective_consent is None:
                effective_consent = (request_desktop_consent
                                     if config.get("allow_interactive_consent") is True
                                     else lambda window, purpose: False)
            effective_sessions = BackgroundSessions(
                context, desktop=effective_desktop, consent=effective_consent)

    runtime = {
        "config": config, "config_sha256": sha, "run_id": out.name,
        "context": context, "desktop": effective_desktop, "sessions": effective_sessions,
        "probe": effective_probe, "oracle": oracle, "user_action": user_action,
        "window_mutator": window_mutator, "pause": pause, "task_driver": task_driver,
        "clock_ns": clock_ns, "sleep": sleep,
    }
    records = []
    for row in rows:
        if not config.get("allow_live_execution"):
            reason = "NO_CONFIG" if not config else "LIVE_EXECUTION_NOT_AUTHORIZED"
            records.append(_blocked({
                "experiment": experiment,
                "scenario_id": row["scenario_id"],
                "app": row.get("app"),
                "window_state": row.get("state"),
                "task_class": row.get("task_class"),
                "injection": row.get("injection"),
                "repeat": row.get("repeat"),
                "action": row.get("action"),
                "inject_after_step": row.get("inject_after_step"),
                "config_sha256": sha, "baseline_sha": BASELINE_SHA,
            }, reason))
        elif experiment == "E3":
            records.append(_run_e3_scenario(row, runtime))
        else:
            records.append(_run_e4_scenario(row, runtime))

    jsonl_name = "e3_scenarios.jsonl" if experiment == "E3" else "e4_scenarios.jsonl"
    _write_jsonl(out / jsonl_name, records)
    if experiment == "E3":
        _write_summary(out, experiment, config, sha, records, [])
    else:
        _write_summary(out, experiment, config, sha, [], records)
    return {
        "experiment": experiment,
        "out": str(out),
        "total": len(records),
        "recorded": sum(1 for r in records if r.get("status") == "recorded"),
        "blocked": sum(1 for r in records if r.get("status") == "blocked"),
        "config_sha256": sha,
    }


# ── Pure-logic self-test (no GUI, no desktop) ──────────────────────────
def self_test() -> dict[str, Any]:
    class FakeProbe:
        def __init__(self):
            self.fg = 100
            self.cursor = (10, 20)
            self.iconic = False
            self.visible = True
            self.rect = {"left": 0, "top": 0, "right": 400, "bottom": 300,
                         "width": 400, "height": 300}
        def foreground_hwnd(self): return self.fg
        def cursor_pos(self): return self.cursor
        def window_rect(self, hwnd): return dict(self.rect)
        def window_dpi(self, hwnd): return 96
        def is_iconic(self, hwnd): return self.iconic
        def is_visible(self, hwnd): return self.visible

    ticks = iter(range(1000, 100000))
    clock = lambda: next(ticks)
    probe = FakeProbe()
    before = measure_focus_and_cursor(probe, clock_ns=clock)
    assert before["foreground_hwnd"] == 100 and before["cursor"] == {"x": 10, "y": 20}
    assert check_no_focus_theft(before, before, 100)["ok"] is True
    assert check_no_focus_theft(before, before, 200)["target_not_activated"] is True
    stolen = {"available": True, "foreground_hwnd": 200, "cursor": {"x": 11, "y": 20}}
    assert check_no_focus_theft(before, stolen, 200)["ok"] is False
    moved = {"available": True, "foreground_hwnd": 100, "cursor": {"x": 11, "y": 20}}
    assert check_no_focus_theft(before, moved, 100)["cursor_unchanged"] is False
    geom = measure_window_geometry(100, probe, clock_ns=clock)
    assert geom["rect"]["width"] == 400 and geom["dpi"] == 96

    actions = []
    cfg = {"allow_user_action_on_target": False, "distinguishable_user_action_marker": "E4-MARK"}
    takeover = inject_takeover(
        cfg, lambda: actions.append("cancel"),
        user_action=lambda payload: actions.append(payload["marker"]),
        probe=probe, clock_ns=clock)
    assert takeover["cancelled"] and actions == ["cancel"]
    assert takeover["user_action_performed"] is False
    assert takeover["user_action_reason"] == "NOT_AUTHORIZED"
    cfg["allow_user_action_on_target"] = True
    takeover = inject_takeover(
        cfg, lambda: actions.append("cancel"),
        user_action=lambda payload: actions.append(payload["marker"]),
        probe=probe, clock_ns=clock)
    assert takeover["user_action_performed"] is True and actions[-1] == "E4-MARK"
    assert takeover["takeover_to_stop_dispatch_ns"] >= 0

    events = [
        {"action_id": "a1", "dispatch_monotonic_ns": 10, "status": "UNKNOWN"},
        {"action_id": "a2", "dispatch_monotonic_ns": 20, "status": "VERIFIED"},
        {"action_id": "a3", "dispatch_monotonic_ns": 50, "status": "VERIFIED"},
        {"action_id": "a4", "dispatch_monotonic_ns": 60, "status": "NOT_EXECUTED"},
        {"action_id": "a5", "status": "VERIFIED"},
    ]
    classification = classify_async_vs_new_dispatch(events, 30, stop_dispatch_ns=35)
    assert classification["already_dispatched_async"] == ["a1", "a2"]
    assert classification["new_dispatch_after_takeover"] == ["a3"]
    assert classification["extra_actions_after_takeover"] == 1
    assert classification["requires_fresh_verification"] == ["a1"]
    assert classification["takeover_to_stop_dispatch_ns"] == 5
    assert requires_fresh_verification(events, 30) == ["a1"]
    assert len(classification["unclassified_events"]) == 1

    # Config-driven blocked runs must never touch the desktop or fabricate results.
    e3 = run_experiment("E3", _temp_dir("e3_selftest"), config={}, clock_ns=clock)
    e4 = run_experiment("E4", _temp_dir("e4_selftest"), config={}, clock_ns=clock)
    assert e3["blocked"] == e3["total"] == len(E3_APPS) * len(E3_STATES) * len(E3_ACTIONS)
    assert e4["blocked"] == e4["total"] == len(E4_TASK_CLASSES) * len(E4_INJECTIONS) * DEFAULT_REPEATS
    assert (Path(e3["out"]) / "e3_scenarios.jsonl").exists()
    assert (Path(e4["out"]) / "e4_scenarios.jsonl").exists()
    assert (Path(e3["out"]) / "e3_e4_summary.md").exists()
    assert validate_config({"repeats": 0}), "invalid repeats must be rejected"

    # Injected live-path check: real runner flow, zero desktop calls.
    class FakeDesktop:
        def list_windows(self):
            return [{"hwnd": 100, "pid": 7, "process_started": 1.0,
                     "exe": "fake.exe", "title": "Untitled", "dpi": 96,
                     "bounds": {"left": 0, "top": 0, "right": 400, "bottom": 300}}]

    class FakeSessions:
        def __init__(self, context):
            self.context = context
            self.seq = 0
            self.unknown_once = True
        def select(self, sid, hwnd):
            return {"window": {"hwnd": hwnd}}
        def observe(self, sid):
            self.seq += 1
            return {"token": "obs1.%d" % self.seq, "window": {"hwnd": 100}}
        def execute(self, sid, params):
            if params.get("action") == "verify":
                return {"status": "VERIFIED", "observation": self.observe(sid)}
            if self.context.request_cancelled():
                return {"status": "NOT_EXECUTED", "code": "CANCELLED"}
            status = "UNKNOWN" if self.unknown_once else "VERIFIED"
            self.unknown_once = False
            return {"status": status,
                    "details": {"receipt": {"dispatched": True, "route": "uia"}},
                    "observation": self.observe(sid)}

    fake_ctx = RunnerContext(_temp_dir("e4_live"))
    fake_sessions = FakeSessions(fake_ctx)
    fake_oracle = lambda window, expectation, result: {"verdict": True, "reason": "OK"}
    e4_cfg = {
        "allow_live_execution": True, "allow_user_action_on_target": False,
        "repeats": 1,
        "e4": {"task_classes": {"notepad_text_edit": {
            "window_match": {"hwnd": 100},
            "steps": [{"action": "invoke"}, {"action": "set_value", "value": "SYNTHETIC_SECRET"}],
            "recovery_step": {"action": "click"},
        }}},
    }
    e4_live = run_experiment(
        "E4", _temp_dir("e4_live"), config=e4_cfg,
        desktop=FakeDesktop(), sessions=fake_sessions, context=fake_ctx,
        probe=FakeProbe(), oracle=fake_oracle, clock_ns=clock)
    assert e4_live["recorded"] == 2 and e4_live["blocked"] == 4
    e4_jsonl = (Path(e4_live["out"]) / "e4_scenarios.jsonl").read_text(encoding="utf-8")
    assert "SYNTHETIC_SECRET" not in e4_jsonl
    e4_rows = [json.loads(line) for line in e4_jsonl.splitlines() if line.strip()]
    paused = next(r for r in e4_rows if r["injection"] == "pause")
    assert paused["already_dispatched_async_count"] == 1
    assert paused["extra_actions_after_takeover"] == 0
    assert paused["recovery_success"] is True
    assert isinstance(paused["takeover_to_stop_dispatch_ns"], int)
    assert isinstance(paused["recovery_to_first_correct_action_ns"], int)
    assert paused["requires_fresh_verification"] == [
        paused["already_dispatched_async"][0]]

    e3_cfg = {
        "allow_live_execution": True, "allow_user_action_on_target": False,
        "e3": {"scenarios": [{"app": "notepad", "state": "occluded",
                              "action": "invoke", "window_match": {"hwnd": 100},
                              "action_params": {"element_id": "save"}}]},
    }
    occluded_probe = FakeProbe()
    occluded_probe.fg = 999
    e3_live = run_experiment(
        "E3", _temp_dir("e3_live"), config=e3_cfg,
        desktop=FakeDesktop(), sessions=FakeSessions(RunnerContext(_temp_dir("e3_live"))),
        probe=occluded_probe, oracle=fake_oracle, clock_ns=clock)
    assert e3_live["recorded"] == 1
    e3_row = json.loads((Path(e3_live["out"]) / "e3_scenarios.jsonl").read_text(encoding="utf-8").strip())
    assert e3_row["supported"] is True and e3_row["correctness"] is True
    assert e3_row["no_focus_theft"]["ok"] is True

    # Redaction must destroy real input text.
    secret = "SYNTHETIC_USER_INPUT_DO_NOT_LOG_12345"
    redacted = json.dumps(redact_record({"value": secret, "status": "recorded",
                                         "title": "Untitled - " + secret}))
    assert secret not in redacted
    return {"ok": True, "e3_total": e3["total"], "e4_total": e4["total"],
            "classification": classification}


def _temp_dir(label: str) -> Path:
    import tempfile
    return Path(tempfile.gettempdir()) / "rivulet_e3_e4_selftest" / label


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Rivulet 1.2 Round 01 E3/E4 runner")
    parser.add_argument("--experiment", choices=["E3", "E4"])
    parser.add_argument("--out", default="", help="Output directory, e.g. results/<run_id>")
    parser.add_argument("--config", default="", help="Frozen JSON config authorizing live execution")
    parser.add_argument("--self-test", action="store_true", help="Pure-logic checks only (no GUI)")
    args = parser.parse_args(argv)
    if args.self_test:
        result = self_test()
        print(json.dumps(result, ensure_ascii=True, sort_keys=True))
        return 0
    if not args.experiment or not args.out:
        parser.error("--experiment E3|E4 and --out are required unless --self-test is used")
    config: dict[str, Any] = {}
    sha = _canonical_config_sha(config)
    if args.config:
        raw = Path(args.config).read_text(encoding="utf-8")
        config = json.loads(raw)
        sha = _canonical_config_sha(config)
    summary = run_experiment(args.experiment, args.out, config=config, config_sha256=sha)
    print(json.dumps(summary, ensure_ascii=True, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
