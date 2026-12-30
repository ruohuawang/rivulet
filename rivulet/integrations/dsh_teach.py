"""Rivulet Teach (Phase 3) — native recording, video import and reusable skills.

Design guarantees
-----------------
- Only observed facts enter ``observed_events``; everything inferred (semantic
  grounding, unknown input modality from plain video) carries ``confidence``,
  ``evidence`` and ``reason`` in ``inferred_events``.
- Plain video never yields fabricated key presses, typed values or coordinates.
- Skill steps target semantic UIA/window identity; recorded coordinates are
  demoted to ``coordinate_hint`` for re-location only.
- Sensitive text/UIA controls are redacted before anything is persisted.
- Validated skill versions are immutable; re-validation failures produce a new
  draft version instead of overwriting them.
"""
from __future__ import annotations

import base64
import datetime
import inspect
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

from rivulet.integrations.cua_schema import (
    ALL_ACTIONS,
    CuaError,
    SCHEMA_VERSION,
    validate_skill,
)

__all__ = [
    "DEMO_UNDERSTANDING_PROMPT",
    "TeachRecorder",
    "default_base_dir",
    "start_recording",
    "record_input",
    "record_event",
    "stop_recording",
    "import_video",
    "ordered_image_batch",
    "build_trajectory",
    "build_video_trajectory",
    "extract_skill",
    "save_skill",
    "load_skill",
    "list_skills",
    "set_status",
    "next_version",
    "trial_run",
    "register_validated_skill",
    "validate_skill",
]

DEMO_UNDERSTANDING_PROMPT = (
    "Infer the demonstrated goal from ordered frames and recorded events. "
    "Extract meaningful state transitions with action, semantic target, precondition, "
    "expected postcondition, evidence timestamps and confidence. "
    "Separate observed events from inferred events. Parameterize variable inputs. "
    "Mark ambiguous steps for validation. Produce a structured reusable skill, "
    "not a coordinate replay. Never invent missing operations."
)

_REDACTED = "[REDACTED]"
_SKILL_STATUSES = frozenset(("draft", "validated", "disabled"))
_SKILL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:pass(?:word|wd)?|pwd|secret|token|api[_-]?key|private[_-]?key|"
    r"credential|cvv|cvc|card(?:number|_?no)?|credit[_-]?card|ssn|otp|pin|"
    r"bank[_-]?account|auth(?:orization)?|session[_-]?key)"
)
_CREDENTIAL_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(?:password|passwd|pwd|secret|token|api[_-]?key|credential|otp|pin|"
    r"cvv|cvc|ssn|authorization)\b\s*[:=]\s*\S+"
)
_CARD_LIKE_RE = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{12,}")
_PEM_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
)
_PTS_TIME_RE = re.compile(r"pts_time:\s*(\d+(?:\.\d+)?)")

_SENSITIVE_VALUE_FIELDS = frozenset((
    "text", "keys", "value", "name", "control_name", "window_title",
    "automation_id", "title", "goal",
))


def default_base_dir() -> Path:
    """Default root for Teach recordings and versioned skills."""
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / "Rivulet" / "teach"
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg:
        return Path(xdg) / "rivulet" / "teach"
    return Path.home() / ".local" / "state" / "rivulet" / "teach"


def _safe_id(value: Any, kind: str = "id") -> str:
    text = _SAFE_ID_RE.sub("_", str(value or "")).strip("._")
    if not text:
        raise CuaError("INVALID_PARAMETERS", f"{kind} must not be empty")
    return text[:96]


def _attr(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _now_pair() -> tuple[float, float]:
    return time.time(), time.monotonic()


def _iso(wall: float) -> str:
    return datetime.datetime.fromtimestamp(wall).isoformat()


def _b64_of(value: Any) -> Optional[str]:
    """Normalize a frame (ScreenFrame/bytes/data URI/base64) to bare base64 JPEG."""
    if value is None:
        return None
    if isinstance(value, dict):
        for key in ("image", "jpeg", "data", "frame"):
            if key in value and value[key] is not None:
                return _b64_of(value[key])
        return None
    if isinstance(value, (bytes, bytearray)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if hasattr(value, "jpeg"):
        return _b64_of(value.jpeg)
    if isinstance(value, str):
        if value.startswith("data:image"):
            return value.split(",", 1)[-1]
        return value or None
    return None


def _capture(capture: Optional[Callable], *, seq: int = 0, label: str = "") -> Optional[str]:
    if capture is None:
        try:
            from rivulet.stream.screen import capture_frame
            return _b64_of(capture_frame(seq=seq, label=label))
        except Exception:
            return None
    return _b64_of(capture(seq=seq, label=label))


def _sensitive_control(uia: Optional[dict]) -> bool:
    if not uia:
        return False
    if uia.get("is_password") or uia.get("sensitive"):
        return True
    try:
        from rivulet.vision.uia_context import is_sensitive_control
        return bool(is_sensitive_control(
            str(uia.get("control_type") or ""), str(uia.get("automation_id") or "")))
    except Exception:
        return bool(_SENSITIVE_KEY_RE.search(
            " ".join(str(uia.get(k) or "") for k in ("control_type", "automation_id"))))


class _Redactor:
    """Scrub credential-like text everywhere before persistence."""

    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self.redactions: list[dict] = []

    def _log(self, field: str, reason: str, ts: Optional[float]) -> None:
        self.redactions.append({"field": field, "reason": reason, "ts": ts})

    def _scrub_string(self, text: str) -> tuple[str, list[str]]:
        reasons: list[str] = []
        out = text
        for pattern, reason in (
            (_PEM_RE, "private_key"),
            (_CREDENTIAL_ASSIGNMENT_RE, "credential_assignment"),
            (_BEARER_RE, "bearer_token"),
            (_CARD_LIKE_RE, "credit_card_like"),
        ):
            if pattern.search(out):
                out = pattern.sub(_REDACTED, out)
                reasons.append(reason)
        return out, reasons

    def scrub(self, value: Any, field: str = "", *, sensitive_control: bool = False,
              ts: Optional[float] = None, _depth: int = 0) -> Any:
        if not self.enabled or _depth > 12:
            return value
        leaf = field.rsplit(".", 1)[-1]
        if isinstance(value, dict):
            return {
                k: self.scrub(v, f"{field}.{k}" if field else str(k),
                              sensitive_control=sensitive_control, ts=ts, _depth=_depth + 1)
                for k, v in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [self.scrub(v, field, sensitive_control=sensitive_control,
                               ts=ts, _depth=_depth + 1) for v in value]
        if isinstance(value, str):
            mask_whole = bool(
                (sensitive_control and leaf in _SENSITIVE_VALUE_FIELDS and value)
                or (_SENSITIVE_KEY_RE.search(leaf) and value)
            )
            if mask_whole:
                self._log(field, "sensitive_field", ts)
                return _REDACTED
            cleaned, reasons = self._scrub_string(value)
            if reasons:
                self._log(field, ",".join(reasons), ts)
            return cleaned
        if isinstance(value, (int, float)) and not isinstance(value, bool) and _SENSITIVE_KEY_RE.search(leaf):
            self._log(field, "sensitive_field", ts)
            return _REDACTED
        return value


def _normalize_uia(obj: Any) -> dict:
    if obj is None:
        return {}
    if isinstance(obj, dict):
        data = dict(obj)
    else:
        data = {
            "control_type": _attr(obj, "control_type", ""),
            "automation_id": _attr(obj, "identity_id", None) or _attr(obj, "automation_id", ""),
            "name": _attr(obj, "name", ""),
            "is_password": _attr(obj, "is_password", False),
            "sensitive": _attr(obj, "sensitive", False),
            "patterns": list(_attr(obj, "patterns", ()) or ()),
            "verified": _attr(obj, "verified", False),
        }
    return {
        "automation_id": str(data.get("automation_id") or ""),
        "control_type": str(data.get("control_type") or ""),
        "name": str(data.get("name") or ""),
        "is_password": bool(data.get("is_password", False)),
        "sensitive": bool(data.get("sensitive", False)),
        "identity_id": str(data.get("identity_id") or data.get("automation_id") or ""),
    }


def _normalize_window(obj: Any) -> dict:
    if obj is None:
        return {}
    data = dict(obj) if isinstance(obj, dict) else {
        "hwnd": _attr(obj, "hwnd", 0),
        "pid": _attr(obj, "pid", 0),
        "exe": _attr(obj, "exe_path", "") or _attr(obj, "app_identity", ""),
        "app_identity": _attr(obj, "app_identity", ""),
        "window_title": _attr(obj, "window_title", ""),
        "rect": list(_attr(obj, "rect", ()) or ()),
        "dpi": _attr(obj, "dpi", 0),
        "verified": _attr(obj, "verified", False),
        "window_identity": _attr(obj, "window_identity", ""),
    }
    rect = data.get("rect") or data.get("bounds") or ()
    if isinstance(rect, dict):
        rect = [rect.get(key, 0) for key in ("left", "top", "right", "bottom")]
    return {
        "hwnd": int(data.get("hwnd") or 0),
        "pid": int(data.get("pid") or 0),
        "process_started": data.get("process_started"),
        "exe": str(data.get("exe") or data.get("exe_path") or data.get("app_identity") or ""),
        "app_identity": str(data.get("app_identity") or ""),
        "window_title": str(data.get("window_title") or data.get("title") or ""),
        "rect": [int(v) for v in rect] if rect else [],
        "dpi": int(data.get("dpi") or 0),
        "verified": bool(data.get("verified", False)),
    }


def _recording_path(session_id: str, base_dir: Path) -> Path:
    return Path(base_dir) / "recordings" / f"{session_id}.json"


def _skill_dir(skill_id: str, base_dir: Path) -> Path:
    return Path(base_dir) / "skills" / skill_id


def _skill_path(skill_id: str, version: int, base_dir: Path) -> Path:
    return _skill_dir(skill_id, base_dir) / f"v{int(version)}.json"


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                     suffix=".tmp", delete=False) as temporary:
        temporary.write(json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=False))
        temporary_path = Path(temporary.name)
    try:
        os.replace(temporary_path, path)
    finally:
        temporary_path.unlink(missing_ok=True)


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class TeachRecorder:
    """Native input/UIA/keyframe recorder with injectable platform providers."""

    def __init__(self, *, provider: Any = None, capture: Optional[Callable] = None,
                 base_dir: Optional[str | Path] = None,
                 clock: Optional[Callable[[], tuple[float, float]]] = None):
        self.provider = provider
        self.capture = capture
        self.base_dir = Path(base_dir) if base_dir is not None else default_base_dir()
        self.clock = clock or _now_pair
        self._active: Optional[dict] = None
        self._last_frame: Optional[str] = None
        self._seq = 0
        self._native = None

    def _provider(self, override: Any = None) -> Any:
        if override is not None:
            return override
        if self.provider is not None:
            return self.provider
        try:
            from rivulet.vision.uia_context import WindowsUIAProvider
            return WindowsUIAProvider()
        except Exception:
            return None

    def _context(self, action: str, params: dict, provider: Any) -> tuple[dict, dict]:
        if provider is None:
            return {}, {}
        point = None
        if action in {"click", "right_click", "double_click", "move", "scroll"}:
            if params.get("x") is not None and params.get("y") is not None:
                point = (int(params["x"]), int(params["y"]))
        ctx = None
        if point is not None and hasattr(provider, "context_at"):
            try:
                ctx = provider.context_at(*point)
            except Exception:
                ctx = None
        if ctx is None and hasattr(provider, "foreground_context"):
            try:
                ctx = provider.foreground_context()
            except Exception:
                ctx = None
        return _normalize_window(ctx), _normalize_uia(ctx)

    def start_recording(self, session_id: str, goal: str, *,
                        sensitive_redaction: bool = True,
                        native_window: Optional[int] = None,
                        provider: Any = None, capture: Optional[Callable] = None,
                        base_dir: Optional[str | Path] = None) -> dict:
        if self._active is not None:
            raise CuaError("RECORDING_ACTIVE", "A recording session is already active")
        sid = _safe_id(session_id, "session_id")
        wall, mono = self.clock()
        native = None
        window_ref = None
        if native_window is not None:
            if isinstance(native_window, bool) or not isinstance(native_window, int) or native_window <= 0:
                raise CuaError("INVALID_PARAMETERS", "Select a window before recording")
            from rivulet.vision.background import BackgroundDesktop
            from rivulet.integrations.teach_native import NativeRecorder, masked_evidence
            desktop = BackgroundDesktop()
            window_ref = desktop.select_window(native_window)
            # Never capture the full desktop during a scoped recording.
            def capture_window(**_kwargs):
                try:
                    return masked_evidence(desktop.observe(window_ref, include_uia=True))
                except Exception:
                    return None
            capture = capture_window
            provider = object()
            sensitive_redaction = True
            native = NativeRecorder(desktop, window_ref, self.record_input)
        redactor = _Redactor(sensitive_redaction)
        root = Path(base_dir) if base_dir is not None else self.base_dir
        active_provider = self._provider(provider)
        active_capture = capture if capture is not None else self.capture
        window, uia = self._context("observe", {}, active_provider)
        if window_ref is not None:
            window = _normalize_window(window_ref)
        before = _capture(active_capture, seq=0, label="start")
        self._last_frame = before
        recording: dict = {
            "schema_version": SCHEMA_VERSION,
            "source": "native",
            "session_id": sid,
            "goal": redactor.scrub(str(goal or ""), "goal", ts=wall),
            "sensitive_redaction": bool(sensitive_redaction),
            "started_at": wall,
            "started_ts_iso": _iso(wall),
            "started_monotonic": mono,
            "initial_window": redactor.scrub(window, "window", ts=wall),
            "initial_uia": redactor.scrub(uia, "uia", ts=wall),
            "initial_frame": before,
            "events": [],
            "redactions": list(redactor.redactions),
            "stopped_at": None,
            "stopped_monotonic": None,
            "duration_s": None,
            "path": None,
        }
        self._active = {
            "recording": recording,
            "provider": active_provider,
            "capture": active_capture,
            "base_dir": root,
            "redactor": redactor,
        }
        self._seq = 0
        if native is not None:
            try:
                native.start()
                self._native = native
                recording["native_hooks"] = True
            except Exception:
                self._active = None
                self._last_frame = None
                raise
        return recording

    def record_input(self, action: str, params: Optional[dict] = None, *,
                     uia: Optional[dict] = None, window: Optional[dict] = None,
                     before_frame: Any = None, after_frame: Any = None,
                     ts: Optional[float] = None, monotonic: Optional[float] = None,
                     sensitive: bool = False) -> dict:
        if self._active is None:
            raise CuaError("RECORDING_ACTIVE", "No active recording session")
        if action not in ALL_ACTIONS:
            raise CuaError("UNSUPPORTED_ACTION", f"Unsupported recorded action: {action}")
        state = self._active
        recording = state["recording"]
        redactor: _Redactor = state["redactor"]
        wall, mono = self.clock()
        wall = float(ts if ts is not None else wall)
        mono = float(monotonic if monotonic is not None else mono)
        input_params = dict(params or {})
        self._seq += 1
        seq = self._seq

        if window is not None:
            win = _normalize_window(window)
        elif uia is not None:
            win = dict(recording.get("initial_window") or {})
        else:
            win, auto_uia = self._context(action, input_params, state["provider"])
            if uia is None:
                uia = auto_uia
        uia_info = _normalize_uia(uia) if uia is not None else dict(recording.get("initial_uia") or {})
        is_sensitive = bool(sensitive or _sensitive_control(uia_info)
                            or _SENSITIVE_KEY_RE.search(" ".join(str(k) for k in input_params)))

        before = (_b64_of(before_frame) if before_frame is not None else self._last_frame)
        after = (_b64_of(after_frame) if after_frame is not None
                 else _capture(state["capture"], seq=seq, label=action))
        self._last_frame = after or before

        start_redactions = len(redactor.redactions)
        clean_params = redactor.scrub(input_params, "params", sensitive_control=is_sensitive, ts=wall)
        clean_uia = redactor.scrub(uia_info, "uia", sensitive_control=is_sensitive, ts=wall)
        clean_window = redactor.scrub(win, "window", sensitive_control=is_sensitive, ts=wall)
        if is_sensitive and redactor.enabled:
            if before or after:
                redactor._log("before_frame", "sensitive_control", wall)
                redactor._log("after_frame", "sensitive_control", wall)
            before, after = None, None

        event = {
            "seq": seq,
            "type": "input",
            "action": action,
            "ts": wall,
            "ts_iso": _iso(wall),
            "monotonic": mono,
            "params": clean_params,
            "window": clean_window,
            "uia": clean_uia,
            "before_frame": before,
            "after_frame": after,
            "sensitive": is_sensitive,
            "redactions": redactor.redactions[start_redactions:],
            "observed": True,
        }
        recording["events"].append(event)
        recording["redactions"].extend(event["redactions"])
        return event

    def record_event(self, event: dict) -> dict:
        """Record an externally observed event (window change, hook, observation)."""
        if self._active is None:
            raise CuaError("RECORDING_ACTIVE", "No active recording session")
        state = self._active
        redactor: _Redactor = state["redactor"]
        wall, mono = self.clock()
        data = dict(event or {})
        data.setdefault("ts", float(data.get("ts", wall)))
        data.setdefault("monotonic", float(data.get("monotonic", mono)))
        data.setdefault("ts_iso", _iso(float(data["ts"])))
        data.setdefault("seq", self._seq + 1)
        self._seq = int(data["seq"])
        sensitive = bool(data.get("sensitive") or _sensitive_control(data.get("uia")))
        start = len(redactor.redactions)
        clean = redactor.scrub(data, "", sensitive_control=sensitive, ts=data["ts"])
        clean["redactions"] = redactor.redactions[start:]
        self._active["recording"]["events"].append(clean)
        self._active["recording"]["redactions"].extend(clean["redactions"])
        return clean

    def stop_recording(self) -> dict:
        if self._active is None:
            raise CuaError("RECORDING_ACTIVE", "No active recording session")
        state = self._active
        if self._native is not None:
            self._native.stop()
            state["recording"]["native_error"] = self._native._error
            self._native = None
        recording = state["recording"]
        wall, mono = self.clock()
        final_frame = _capture(state["capture"], seq=self._seq + 1, label="stop")
        recording["final_frame"] = final_frame
        recording["stopped_at"] = wall
        recording["stopped_ts_iso"] = _iso(wall)
        recording["stopped_monotonic"] = mono
        recording["duration_s"] = max(0.0, mono - float(recording["started_monotonic"]))
        path = _recording_path(recording["session_id"], state["base_dir"])
        _write_json(path, recording)
        recording["path"] = str(path.resolve())
        self._active = None
        self._last_frame = None
        self._seq = 0
        return recording

    def cancel_recording(self) -> None:
        """Remove hooks and discard an unfinished recording."""
        if self._native is not None:
            self._native.stop()
            self._native = None
        self._active = None
        self._last_frame = None
        self._seq = 0

    def pause_recording(self, paused: bool) -> None:
        if self._native is None:
            raise CuaError("RECORDING_ACTIVE", "No native recording is active")
        self._native.pause(paused)


_default_recorder: Optional[TeachRecorder] = None


def _recorder() -> TeachRecorder:
    global _default_recorder
    if _default_recorder is None:
        _default_recorder = TeachRecorder()
    return _default_recorder


def start_recording(session_id: str, goal: str, *, sensitive_redaction: bool = True,
                    native_window: Optional[int] = None,
                    provider: Any = None, capture: Optional[Callable] = None,
                    base_dir: Optional[str | Path] = None,
                    clock: Optional[Callable[[], tuple[float, float]]] = None,
                    recorder: Optional[TeachRecorder] = None) -> dict:
    global _default_recorder
    if recorder is not None:
        target = recorder
        if provider is not None:
            target.provider = provider
        if capture is not None:
            target.capture = capture
        if base_dir is not None:
            target.base_dir = Path(base_dir)
        if clock is not None:
            target.clock = clock
    elif _default_recorder is not None and _default_recorder._active is not None:
        target = _default_recorder
    elif provider is not None or capture is not None or base_dir is not None or clock is not None:
        target = TeachRecorder(provider=provider, capture=capture,
                               base_dir=base_dir, clock=clock)
        _default_recorder = target
    else:
        target = _recorder()
    return target.start_recording(session_id, goal, sensitive_redaction=sensitive_redaction,
                                   native_window=native_window)


def record_input(action: str, params: Optional[dict] = None, **kwargs: Any) -> dict:
    return _recorder().record_input(action, params, **kwargs)


def record_event(event: dict) -> dict:
    return _recorder().record_event(event)


def stop_recording() -> dict:
    return _recorder().stop_recording()


def cancel_recording() -> None:
    _recorder().cancel_recording()


def pause_recording(paused: bool) -> None:
    _recorder().pause_recording(paused)


# ── Video import ──────────────────────────────────────────────────────
def _resolve_ffmpeg(ffmpeg: Optional[str]) -> str:
    candidate = ffmpeg or os.environ.get("RIVULET_FFMPEG") or shutil.which("ffmpeg")
    if not candidate:
        raise CuaError("FFMPEG_UNAVAILABLE",
                       "FFmpeg is required for video import; set RIVULET_FFMPEG or install ffmpeg")
    return str(candidate)


def _run_command(cmd: list[str], runner: Optional[Callable]) -> Any:
    if runner is not None:
        return runner(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", check=False)


def _output_dir_from_cmd(cmd: list[str], fallback: Path) -> Path:
    for arg in reversed(cmd):
        if "%" in arg and Path(arg).suffix.lower() in {".jpg", ".jpeg", ".png"}:
            return Path(arg).parent
    return fallback


def _file_sort_key(path: Path) -> tuple[int, Any]:
    stem = path.stem
    digits = stem.rsplit("_", 1)[-1]
    if digits.isdigit():
        return (0, int(digits))
    return (1, stem)


def _parse_frame_times(stderr: str, files: list[Path], fallback_fps: float) -> list[float]:
    times = [float(v) for v in _PTS_TIME_RE.findall(stderr or "")]
    count = len(files)
    if count == 0:
        return []
    if len(times) >= count:
        return times[:count]
    if times:
        step = 1.0 / max(0.01, fallback_fps)
        return times + [times[-1] + step * (i + 1) for i in range(count - len(times))]
    result: list[float] = []
    for index, path in enumerate(files):
        stem = path.stem.rsplit("_", 1)[-1]
        if "." in stem:
            try:
                result.append(float(stem))
                continue
            except ValueError:
                pass
        result.append(index / max(0.01, fallback_fps))
    return result


def _normalize_inferred(events: Optional[list[dict]]) -> list[dict]:
    out: list[dict] = []
    for item in events or []:
        if not isinstance(item, dict):
            continue
        evidence = item.get("evidence")
        if isinstance(evidence, (str, int, float)):
            evidence = [{"kind": "annotation", "ts": float(evidence)}]
        if not isinstance(evidence, list) or not evidence:
            evidence = [{"kind": "annotation", "ts": float(item.get("ts") or 0.0)}]
        confidence = item.get("confidence")
        if not isinstance(confidence, (int, float)) or isinstance(confidence, bool):
            confidence = 0.2
        entry = dict(item)
        entry["inferred"] = True
        entry["observed"] = False
        entry["confidence"] = max(0.0, min(1.0, float(confidence)))
        entry["evidence"] = evidence
        entry.setdefault("reason", "inferred from demonstration; requires validation")
        out.append(entry)
    return out


def import_video(video_path: str | Path, *, ffmpeg: Optional[str] = None,
                 output_dir: Optional[str | Path] = None,
                 runner: Optional[Callable] = None,
                 scene_threshold: float = 0.15,
                 fallback_fps: float = 1.0,
                 max_fps_frames: int = 60,
                 native_events: Optional[list[dict]] = None,
                 inferred_events: Optional[list[dict]] = None) -> dict:
    """Import a demonstration video using adaptive FFmpeg frame sampling.

    Scene-change sampling is attempted first; when it yields fewer than two
    frames a capped-fps fallback is used. Source timestamps come from FFmpeg
    ``showinfo`` ``pts_time`` output. Plain video produces no observed input
    actions and no invented coordinates or keyboard values.
    """
    exe = (ffmpeg or os.environ.get("RIVULET_FFMPEG") or "ffmpeg") if runner is not None \
        else _resolve_ffmpeg(ffmpeg)
    out = Path(output_dir) if output_dir is not None else Path(video_path).resolve().parent / "teach_frames"
    out.mkdir(parents=True, exist_ok=True)
    # Each import owns a fresh directory. Previous frames must never be mixed
    # into the current demonstration, even if an earlier extraction failed.
    out = Path(tempfile.mkdtemp(prefix="import-", dir=out))
    threshold = max(0.0, min(1.0, float(scene_threshold)))
    fps = max(0.1, min(2.0, float(fallback_fps)))
    scene_filter = f"select='eq(n,0)+gt(scene,{threshold})'"
    scene_dir = out / "scene"
    scene_dir.mkdir(parents=True, exist_ok=True)
    scene_cmd = [
        exe, "-hide_banner", "-loglevel", "info", "-i", str(video_path),
        "-vf", f"{scene_filter},showinfo",
        "-fps_mode", "vfr", "-frame_pts", "1", "-y",
        str(scene_dir / "scene_%d.jpg"),
    ]
    scene_result = _run_command(scene_cmd, runner)
    if getattr(scene_result, "returncode", 0):
        raise CuaError("FFMPEG_UNAVAILABLE", "FFmpeg scene extraction failed: "
                       + (getattr(scene_result, "stderr", "") or "")[-800:])
    files = sorted(scene_dir.glob("scene_*.*"), key=_file_sort_key)
    times = _parse_frame_times(getattr(scene_result, "stderr", "") or "", files, fps)
    mode = "scene"
    if len(files) < 2:
        fps_dir = out / "fps"
        fps_dir.mkdir(parents=True, exist_ok=True)
        fps_cmd = [
            exe, "-hide_banner", "-loglevel", "info", "-i", str(video_path),
            "-vf", f"fps={fps},showinfo", "-fps_mode", "vfr",
            "-frame_pts", "1", "-frames:v", str(max(1, int(max_fps_frames))), "-y",
            str(fps_dir / "fps_%06d.jpg"),
        ]
        fps_result = _run_command(fps_cmd, runner)
        if getattr(fps_result, "returncode", 0):
            raise CuaError("FFMPEG_UNAVAILABLE", "FFmpeg frame extraction failed: "
                           + (getattr(fps_result, "stderr", "") or "")[-800:])
        fps_files = sorted(fps_dir.glob("fps_*.*"), key=_file_sort_key)
        fps_times = _parse_frame_times(getattr(fps_result, "stderr", "") or "", fps_files, fps)
        if len(fps_files) > len(files):
            files, times, mode = fps_files, fps_times, "fps"
    if not files:
        raise CuaError("INVALID_PARAMETERS", "FFmpeg produced no demonstration frames")

    ordered = sorted(zip(times, files), key=lambda pair: float(pair[0]))
    frames: list[dict] = []
    previous_image: Optional[str] = None
    for index, (source_ts, path) in enumerate(ordered):
        try:
            data = base64.b64encode(path.read_bytes()).decode("ascii")
        except OSError:
            data = ""
        change = previous_image is None or data != previous_image
        frames.append({
            "index": index,
            "ts": float(source_ts),
            "source_ts": float(source_ts),
            "path": str(path.resolve()),
            "image": data,
            "change": change,
            "before_index": index - 1 if index > 0 else None,
            "before_frame": previous_image if change else None,
            "after_frame": data if change else None,
        })
        previous_image = data

    transitions: list[dict] = []
    for frame in frames:
        if frame["change"]:
            transitions.append({
                "before_ts": frames[frame["before_index"]]["source_ts"] if frame["before_index"] is not None else None,
                "after_ts": frame["source_ts"],
                "before_frame": frame["before_frame"],
                "after_frame": frame["after_frame"],
                "before_index": frame["before_index"],
                "after_index": frame["index"],
                "evidence": [{"kind": "frame_change", "ts": frame["source_ts"],
                              "source_ts": frame["source_ts"]}],
            })

    observed_events = [
        {
            "type": "frame",
            "action": "observe",
            "ts": frame["source_ts"],
            "source_ts": frame["source_ts"],
            "frame_index": frame["index"],
            "change": frame["change"],
            "observed": True,
            "evidence": [{"kind": "frame", "ts": frame["source_ts"],
                          "image": frame["image"], "path": frame["path"]}],
        }
        for frame in frames
    ]
    hooks = list(native_events or [])
    observed_events.extend(dict(e) for e in hooks)

    mouse_points = [
        {"x": e["x"], "y": e["y"], "ts": e.get("ts", e.get("source_ts", 0.0))}
        for e in hooks if isinstance(e, dict) and e.get("x") is not None and e.get("y") is not None
    ]
    mouse_observed = bool(mouse_points)
    mouse_trajectory = {
        "observed": mouse_observed,
        "inferred": not mouse_observed,
        "points": mouse_points,
        "reason": ("recorded by native input hooks" if mouse_observed else
                   "plain video has no native cursor/input telemetry; no coordinates fabricated"),
    }

    ambiguous = [
        {
            "step_index": t["after_index"],
            "reason": "input operation between frames is not observable in plain video",
            "evidence": t["evidence"],
            "confidence": 0.15,
        }
        for t in transitions if not hooks
    ]

    return {
        "schema_version": SCHEMA_VERSION,
        "source": "video",
        "video_path": str(video_path),
        "ffmpeg": exe,
        "sampling": {
            "mode": mode,
            "scene_threshold": threshold,
            "fallback_fps": fps,
            "scene_filter": scene_filter,
            "frame_pts": True,
        },
        "frames": frames,
        "ordered_frames": frames,
        "state_transitions": transitions,
        "mouse_trajectory": mouse_trajectory,
        "observed_events": observed_events,
        "inferred_events": _normalize_inferred(inferred_events),
        "ambiguous_steps": ambiguous,
        "redactions": [],
        "native_events": hooks,
    }


def ordered_image_batch(trajectory: dict) -> list[dict]:
    """Return timestamp-ordered DSH multimodal image content blocks."""
    if not isinstance(trajectory, dict):
        return []
    frames = trajectory.get("frames") or trajectory.get("ordered_frames") or []
    if not frames:
        frames = [
            {"source_ts": e.get("source_ts", e.get("ts", 0.0)),
             "ts": e.get("ts", 0.0),
             "image": (e.get("evidence") or [{}])[0].get("image") if e.get("evidence") else None,
             "path": (e.get("evidence") or [{}])[0].get("path") if e.get("evidence") else None}
            for e in trajectory.get("observed_events", []) if e.get("type") == "frame"
        ]
    blocks: list[dict] = []
    for frame in sorted(frames, key=lambda f: float(f.get("source_ts", f.get("ts", 0.0)))):
        image = _b64_of(frame.get("image") or frame.get("frame"))
        if not image and frame.get("path"):
            try:
                image = _b64_of(Path(frame["path"]).read_bytes())
            except OSError:
                image = None
        if not image:
            continue
        blocks.append({
            "type": "image",
            "image_url": {"url": "data:image/jpeg;base64," + image},
            "source_ts": float(frame.get("source_ts", frame.get("ts", 0.0))),
            "frame_index": frame.get("index"),
        })
    return blocks


# ── Trajectories ──────────────────────────────────────────────────────
def _diff_ratio(before: Optional[str], after: Optional[str]) -> Optional[float]:
    if not before or not after:
        return None
    try:
        from rivulet.stream.screen import visual_diff_ratio
        return float(visual_diff_ratio(before, after))
    except Exception:
        return None


def build_trajectory(recording: dict) -> dict:
    """Build the shared 1.1.1 trajectory contract from a native recording."""
    events = [e for e in recording.get("events", []) if isinstance(e, dict)]
    observed: list[dict] = []
    inferred: list[dict] = []
    transitions: list[dict] = []
    ambiguous: list[dict] = []
    frames: list[dict] = []
    last_frame: Optional[str] = recording.get("initial_frame")

    for index, event in enumerate(events):
        action = event.get("action") or event.get("type") or "observe"
        ts = float(event.get("ts") or 0.0)
        mono = event.get("monotonic")
        evidence = [{"kind": "native_input", "ts": ts, "monotonic": mono,
                     "seq": event.get("seq", index + 1)}]
        before = event.get("before_frame") or last_frame
        after = event.get("after_frame")
        if after:
            last_frame = after
        if before:
            frames.append({"source_ts": ts, "ts": ts, "image": before,
                           "index": len(frames), "role": "before", "step_index": index})
        if after:
            frames.append({"source_ts": ts, "ts": ts, "image": after,
                           "index": len(frames), "role": "after", "step_index": index})

        obs = {
            "type": "input",
            "action": action,
            "ts": ts,
            "monotonic": mono,
            "seq": event.get("seq", index + 1),
            "params": dict(event.get("params") or {}),
            "window": dict(event.get("window") or {}),
            "uia": dict(event.get("uia") or {}),
            "observed": True,
            "evidence": evidence,
        }
        observed.append(obs)

        uia = obs["uia"]
        has_semantic = bool((uia.get("automation_id") or "").strip())
        inf = {
            "type": "semantic_grounding",
            "action": action,
            "ts": ts,
            "inferred": True,
            "observed": False,
            "confidence": 0.9 if has_semantic else 0.35,
            "evidence": evidence,
            "reason": ("semantic target resolved from UIA automation_id/control_type"
                       if has_semantic else
                       "no UIA identifier available; coordinate-only step needs re-grounding"),
            "target": {
                "automation_id": uia.get("automation_id") or None,
                "control_type": uia.get("control_type") or None,
                "name": uia.get("name") or None,
            },
        }
        inferred.append(inf)

        diff = _diff_ratio(before, after)
        transition = {
            "step_index": index,
            "action": action,
            "before_ts": ts if before else None,
            "after_ts": ts if after else None,
            "before_frame": before,
            "after_frame": after,
            "visual_diff": diff,
            "evidence": evidence,
        }
        transitions.append(transition)
        if action in {"click", "right_click", "double_click", "move", "drag", "scroll", "type", "key"} \
                and not has_semantic:
            ambiguous.append({
                "step_index": index,
                "action": action,
                "reason": "no semantic UIA identifier recorded for this input",
                "confidence": 0.35,
                "evidence": evidence,
            })

    return {
        "schema_version": SCHEMA_VERSION,
        "source": "native",
        "session_id": recording.get("session_id"),
        "goal": recording.get("goal"),
        "started_at": recording.get("started_at"),
        "stopped_at": recording.get("stopped_at"),
        "observed_events": observed,
        "inferred_events": inferred,
        "state_transitions": transitions,
        "ambiguous_steps": ambiguous,
        "redactions": list(recording.get("redactions") or []),
        "frames": frames,
        "ordered_frames": frames,
        "mouse_trajectory": {
            "observed": True,
            "inferred": False,
            "points": [
                {"x": e["params"]["x"], "y": e["params"]["y"], "ts": e["ts"]}
                for e in observed if "x" in e["params"] and "y" in e["params"]
            ],
        },
    }


def build_video_trajectory(import_result: dict) -> dict:
    """Build the shared 1.1.1 trajectory contract from a video import."""
    observed = [dict(e) for e in import_result.get("observed_events", []) if isinstance(e, dict)]
    inferred = _normalize_inferred(import_result.get("inferred_events"))
    transitions = [dict(t) for t in import_result.get("state_transitions", [])]
    ambiguous = [dict(a) for a in import_result.get("ambiguous_steps", [])]
    for item in inferred:
        action = item.get("action")
        if action in {"type", "key"} and not item.get("keys") and not item.get("text"):
            ambiguous.append({
                "step_index": item.get("step_index"),
                "reason": "keyboard action inferred without observable keys/text; requires validation",
                "confidence": item.get("confidence"),
                "evidence": item.get("evidence"),
            })
    return {
        "schema_version": SCHEMA_VERSION,
        "source": "video",
        "video_path": import_result.get("video_path"),
        "goal": import_result.get("goal"),
        "observed_events": observed,
        "inferred_events": inferred,
        "state_transitions": transitions,
        "ambiguous_steps": ambiguous,
        "redactions": list(import_result.get("redactions") or []),
        "frames": list(import_result.get("frames") or []),
        "ordered_frames": list(import_result.get("frames") or []),
        "mouse_trajectory": dict(import_result.get("mouse_trajectory") or {
            "observed": False, "inferred": True, "points": [],
        }),
        "sampling": dict(import_result.get("sampling") or {}),
    }


# ── Skill extraction ───────────────────

def _semantic_target(obs: dict) -> dict:
    uia = obs.get("uia") or {}
    win = obs.get("window") or {}
    return {
        "automation_id": uia.get("automation_id") or None,
        "control_type": uia.get("control_type") or None,
        "name": uia.get("name") or None,
        "window_title": win.get("window_title") or None,
        "app": win.get("app_identity") or win.get("exe") or None,
        "hwnd": win.get("hwnd") or None,
        "pid": win.get("pid") or None,
        "semantic": bool(uia.get("automation_id") or win.get("window_title") or win.get("app_identity")),
    }


def _coordinate_hint(obs: dict) -> Optional[dict]:
    params = obs.get("params") or {}
    if params.get("x") is not None and params.get("y") is not None:
        return {"x": params["x"], "y": params["y"], "reference_only": True}
    if params.get("x1") is not None:
        hint = {k: params[k] for k in ("x1", "y1", "x2", "y2") if params.get(k) is not None}
        hint["reference_only"] = True
        return hint
    return None


def extract_skill(trajectory: dict, *, skill_id: str, goal: str,
                  parameters: Optional[dict] = None, version: int = 1) -> dict:
    """Extract a structured, semantic reusable draft skill from a trajectory."""
    if not _SKILL_NAME_RE.fullmatch(str(skill_id)):
        raise CuaError("SKILL_INVALID", "skill_id must match [A-Za-z0-9][A-Za-z0-9_-]{0,63}")
    params_decl = dict(parameters or {})
    observed = [e for e in trajectory.get("observed_events", [])
                if isinstance(e, dict) and e.get("action") in ALL_ACTIONS
                and e.get("action") != "observe"]
    # Video annotations are explicit human interpretations. Keep their
    # provenance and timestamps when compiling the draft.
    observed.extend(e for e in trajectory.get("annotations", []) if isinstance(e, dict))
    observed.sort(key=lambda event: float(event.get("ts") or 0))
    steps: list[dict] = []
    evidence_list: list[dict] = []
    preconditions: list[str] = []
    postconditions: list[str] = []
    ambiguous_steps: list[dict] = []

    for index, obs in enumerate(observed):
        action = str(obs["action"])
        if action not in {"click", "right_click", "double_click", "move", "drag",
                          "scroll", "type", "key", "verify"}:
            continue
        target = _semantic_target(obs)
        hint = _coordinate_hint(obs)
        step_params: dict = {}
        raw_params = dict(obs.get("params") or {})
        for key in ("text", "keys", "clicks", "button"):
            if key in raw_params:
                step_params[key] = raw_params[key]
        if "text" in step_params:
            text = step_params["text"]
            matched = next((name for name, spec in params_decl.items()
                            if isinstance(spec, dict) and spec.get("default") == text), None)
            if text == "{input_value}":
                # Native hooks intentionally never retain typed characters.
                # Each field receives its own explicitly supplied parameter.
                matched = f"input_{index + 1}"
                while matched in params_decl:
                    matched += "_"
                params_decl[matched] = {"description": "Value to enter in the selected control",
                                        "required": True}
            if matched is None and not params_decl:
                matched = f"input_{len(params_decl) + 1}"
                params_decl[matched] = {"default": text, "description": "Variable text input"}
            if matched:
                step_params["text"] = "{{" + matched + "}}"

        ts = float(obs.get("ts") or 0.0)
        step_evidence = list(obs.get("evidence") or [{"kind": "native_input", "ts": ts}])
        evidence_list.extend(step_evidence)
        app = target.get("app") or target.get("window_title")
        pre = [f"window available: {app}" if app else "target window requires resolution"]
        if target.get("automation_id"):
            pre.append(f"semantic control available: {target['automation_id']}")
        has_semantic = bool(target.get("automation_id")) and target["automation_id"] != _REDACTED
        confidence = (float(obs.get("confidence", 0.6)) if obs.get("observed") is False
                      else 0.9 if has_semantic else (0.6 if app else 0.35))
        if not has_semantic and hint is not None:
            ambiguous_steps.append({
                "step_index": len(steps),
                "reason": "step lacks a UIA automation_id; re-ground before execution",
                "confidence": confidence,
                "evidence": step_evidence,
            })

        step = {
            "action": action,
            "target": target,
            "coordinate_hint": hint,
            "precondition": pre,
            "postcondition": [f"observed state change after {action} at ts={ts}"],
            "evidence": step_evidence,
            "confidence": confidence,
            "observed": obs.get("observed", True),
            "parameters": step_params,
            "expectation": (obs.get("expectation") or {"value_matches": step_params["text"]}
                            if action == "type" and str(step_params.get("text", "")).startswith("{{")
                            else obs.get("expectation")),
        }
        steps.append(step)

    # Video-only demonstrations have no observed input operations: emit honest
    # verify steps for observed frame changes, never fabricated click/type steps.
    if not steps:
        for index, transition in enumerate(trajectory.get("state_transitions") or []):
            ts = float(transition.get("after_ts") or 0.0)
            step_evidence = list(transition.get("evidence") or [
                {"kind": "frame_change", "ts": ts}])
            steps.append({
                "action": "verify",
                "target": {"kind": "frame_change", "semantic": False,
                           "evidence_ts": ts},
                "coordinate_hint": None,
                "precondition": ["demonstration frame available"],
                "postcondition": [f"visible state change at ts={ts} (input operation unknown)"],
                "evidence": step_evidence,
                "confidence": 0.2,
                "observed": True,
                "parameters": {},
            })
            ambiguous_steps.append({
                "step_index": index,
                "reason": "input operation between frames not observable; validate before execution",
                "confidence": 0.2,
                "evidence": step_evidence,
            })
            evidence_list.extend(step_evidence)

    if steps:
        last = steps[-1]
        postconditions = list(last["postcondition"])
    skill = {
        "id": str(skill_id),
        "version": int(version),
        "goal": str(goal or trajectory.get("goal") or ""),
        "source": trajectory.get("source", "native"),
        "parameters": params_decl,
        "preconditions": preconditions[:1] or ["target application/window is available"],
        "steps": steps,
        "postconditions": postconditions or ["demonstrated end state reached (validate on live desktop)"],
        "recovery": [
            "Re-ground the semantic target via UIA before each step; coordinate_hint is only a fallback.",
            "On failed resolution or postcondition check, stop and create a new draft version.",
        ],
        "evidence": evidence_list,
        "ambiguous_steps": ambiguous_steps + list(trajectory.get("ambiguous_steps") or []),
        "redactions": list(trajectory.get("redactions") or []),
        "status": "draft",
    }
    problems = validate_skill(skill)
    if problems:
        raise CuaError("SKILL_INVALID", "Extracted skill failed validation",
                       details={"problems": problems})
    return skill


# ── Versioned registry ────────────────
def save_skill(skill: dict, *, base_dir: Optional[str | Path] = None) -> dict:
    problems = validate_skill(skill)
    if problems:
        raise CuaError("SKILL_INVALID", "Skill failed validation", details={"problems": problems})
    skill_id = str(skill["id"])
    if not _SKILL_NAME_RE.fullmatch(skill_id):
        raise CuaError("SKILL_INVALID", "Invalid skill id")
    if skill.get("status") != "draft":
        raise CuaError("SKILL_INVALID", "Only draft skills may be saved")
    root = Path(base_dir) if base_dir is not None else default_base_dir()
    path = _skill_path(skill_id, int(skill["version"]), root)
    if path.exists():
        existing = _read_json(path)
        if existing.get("status") != "draft":
            raise CuaError("SKILL_INVALID",
                           "Cannot overwrite a non-draft validated skill version; use next_version()",
                           details={"id": skill_id, "version": skill["version"]})
    _write_json(path, skill)
    return skill


def load_skill(skill_id: str, version: Optional[int] = None,
               *, base_dir: Optional[str | Path] = None) -> dict:
    if not _SKILL_NAME_RE.fullmatch(str(skill_id)):
        raise CuaError("SKILL_INVALID", "Invalid skill id")
    root = Path(base_dir) if base_dir is not None else default_base_dir()
    directory = _skill_dir(skill_id, root)
    if version is None:
        versions = [int(p.stem[1:]) for p in directory.glob("v*.json") if p.stem[1:].isdigit()]
        if not versions:
            raise FileNotFoundError(f"Skill not found: {skill_id}")
        version = max(versions)
    path = _skill_path(skill_id, int(version), root)
    if not path.is_file():
        raise FileNotFoundError(f"Skill version not found: {skill_id} v{version}")
    return _read_json(path)


def list_skills(*, base_dir: Optional[str | Path] = None) -> list[dict]:
    root = Path(base_dir) if base_dir is not None else default_base_dir()
    skills_root = root / "skills"
    if not skills_root.is_dir():
        return []
    result: list[dict] = []
    for path in sorted(skills_root.glob("*/v*.json")):
        if not path.stem[1:].isdigit():
            continue
        try:
            skill = _read_json(path)
        except (OSError, ValueError):
            continue
        result.append({
            "id": skill.get("id", path.parent.name),
            "version": skill.get("version", int(path.stem[1:])),
            "status": skill.get("status"),
            "goal": skill.get("goal", ""),
            "path": str(path.resolve()),
        })
    return sorted(result, key=lambda item: (str(item["id"]), int(item["version"])))


def set_status(skill_id: str, version: int, status: str,
               *, base_dir: Optional[str | Path] = None) -> dict:
    if status not in _SKILL_STATUSES:
        raise CuaError("SKILL_INVALID", f"Invalid skill status: {status}")
    skill = load_skill(skill_id, version, base_dir=base_dir)
    if status == skill.get("status"):
        return skill
    if status != "disabled":
        raise CuaError("SKILL_INVALID",
                       "Validation requires a successful trial; create a new draft for revisions",
                       details={"id": skill_id, "version": version})
    updated = dict(skill)
    updated["status"] = status
    root = Path(base_dir) if base_dir is not None else default_base_dir()
    _unregister_version(skill_id, version, root)
    _write_json(_skill_path(skill_id, int(version), root), updated)
    return updated


def _promote_validated(skill_id: str, version: int, root: Path) -> dict:
    skill = load_skill(skill_id, version, base_dir=root)
    if skill.get("status") != "draft":
        raise CuaError("SKILL_INVALID", "Only a draft can be validated")
    updated = dict(skill, status="validated")
    _write_json(_skill_path(skill_id, version, root), updated)
    return updated


def _unregister_version(skill_id: str, version: int, root: Path) -> None:
    registry_path = root / "registrations.json"
    registry = _read_json(registry_path) if registry_path.is_file() else {}
    key = f"{skill_id}:{version}"
    from rivulet.skill_loader import default_skill_roots
    # Earlier versions registered into the default skills folder without an
    # index. Only deactivate it when its descriptor identifies this version.
    locations = list(registry.get(key, []))
    if root.resolve() == default_base_dir().resolve():
        locations.append(str(default_skill_roots()[-1] / skill_id))
    for location in set(locations):
        directory = Path(location)
        descriptor, entry = directory / "descriptor.json", directory / "SKILL.md"
        if descriptor.is_file() and entry.is_file():
            data = _read_json(descriptor)
            if data.get("id") == skill_id and data.get("version") == version:
                entry.replace(directory / f"SKILL.disabled-v{version}.md")
    if registry.pop(key, None) is not None:
        _write_json(registry_path, registry)


def next_version(skill_id: str, *, base_dir: Optional[str | Path] = None) -> int:
    if not _SKILL_NAME_RE.fullmatch(str(skill_id)):
        raise CuaError("SKILL_INVALID", "Invalid skill id")
    root = Path(base_dir) if base_dir is not None else default_base_dir()
    directory = _skill_dir(skill_id, root)
    versions = [int(p.stem[1:]) for p in directory.glob("v*.json") if p.stem[1:].isdigit()]
    return max(versions, default=0) + 1


# ── Trial run ────────────────────────
def _accepted_kwargs(fn: Callable, candidates: dict) -> dict:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return {}
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return candidates
    return {k: v for k, v in candidates.items() if k in params}


def _call_resolver(resolver: Callable, step: dict, skill: dict) -> dict:
    kwargs = _accepted_kwargs(
        resolver, {"coordinate_hint": step.get("coordinate_hint"),
                   "step": step, "skill": skill})
    return resolver(step["target"], **kwargs) or {}


def _call_executor(executor: Callable, action: str, params: dict, step: dict) -> Any:
    return executor(action, params, **_accepted_kwargs(executor, {"step": step}))


def _substitute(value: Any, parameters: dict) -> Any:
    if isinstance(value, str):
        for name, replacement in parameters.items():
            value = value.replace("{{" + name + "}}", str(replacement))
        return value
    if isinstance(value, dict):
        return {key: _substitute(item, parameters) for key, item in value.items()}
    if isinstance(value, list):
        return [_substitute(item, parameters) for item in value]
    return value


def trial_run(skill_id: str, version: int, *, executor: Callable,
              resolver: Callable, base_dir: Optional[str | Path] = None,
              postcondition_checker: Optional[Callable] = None,
              parameters: Optional[dict] = None, strict: bool = False) -> dict:
    """Validate a skill against the live environment via semantic re-grounding.

    On success a draft is promoted to ``validated``. On failure a NEW draft
    version is created and suggested; the tested version is never overwritten
    if it is already validated.
    """
    skill = load_skill(skill_id, version, base_dir=base_dir)
    root = Path(base_dir) if base_dir is not None else default_base_dir()
    if skill.get("status") == "disabled":
        raise CuaError("SKILL_INVALID", "Disabled skills cannot be executed")
    overrides = dict(parameters or {})
    declarations = skill.get("parameters") or {}
    if isinstance(declarations, dict):
        for name, declaration in declarations.items():
            if name in overrides or not isinstance(declaration, dict):
                continue
            if "default" in declaration:
                overrides[name] = declaration["default"]
            elif declaration.get("required"):
                raise CuaError("SKILL_INVALID", f"Missing required skill parameter: {name}")
    if strict:
        for index, step in enumerate(skill["steps"]):
            target = step.get("target") or {}
            expectation = _substitute(step.get("expectation"), overrides)
            args = _substitute(step.get("parameters") or {}, overrides)
            if step.get("action") not in {"click", "right_click", "double_click", "type", "scroll"}:
                raise CuaError("SKILL_INVALID", f"Step {index + 1} has no executable action")
            if not (target.get("automation_id") or target.get("name")):
                raise CuaError("SKILL_INVALID", f"Step {index + 1} needs a semantic target")
            if not isinstance(expectation, dict) or not (
                "window_title" in expectation or "value_matches" in expectation
                or (isinstance(expectation.get("target"), dict)
                    and expectation.get("property") in {"name", "enabled", "focused", "role"}
                    and "equals" in expectation)
            ):
                raise CuaError("SKILL_INVALID", f"Step {index + 1} needs a verifiable postcondition")
            if "value_matches" in expectation and step["action"] != "type":
                raise CuaError("SKILL_INVALID", f"Step {index + 1} cannot verify a text value")
            if step["action"] == "type" and not isinstance(args.get("text"), str):
                raise CuaError("SKILL_INVALID", f"Step {index + 1} needs text")
            if step["action"] == "scroll" and (
                type(args.get("clicks")) is not int or not 1 <= abs(args["clicks"]) <= 20
            ):
                raise CuaError("SKILL_INVALID", f"Step {index + 1} needs a valid scroll amount")
            serialized = json.dumps([args, expectation], ensure_ascii=False)
            if "{{" in serialized or _REDACTED in serialized or "{input_value}" in serialized:
                raise CuaError("SKILL_INVALID", f"Step {index + 1} contains unresolved values")
    step_results: list[dict] = []
    evidence: list[dict] = []
    failure: Optional[dict] = None
    ok = True

    for index, step in enumerate(skill["steps"]):
        resolved = _call_resolver(resolver, step, skill)
        if not isinstance(resolved, dict):
            resolved = {"resolved": False, "reason": "resolver returned no grounding"}
        resolved_ok = bool(resolved.get("resolved", resolved.get("x") is not None)) \
            and resolved.get("ok") is not False
        step_params = _substitute(dict(step.get("parameters") or {}), overrides)
        live_step = dict(step, expectation=_substitute(step.get("expectation"), overrides))
        if resolved.get("x") is not None and resolved.get("y") is not None:
            step_params["x"] = resolved["x"]
            step_params["y"] = resolved["y"]
        for field in ("element_id", "observation_token"):
            if resolved.get(field) is not None:
                step_params[field] = resolved[field]
        step_params["target"] = step["target"]
        if step.get("coordinate_hint") is not None:
            step_params["coordinate_hint"] = step["coordinate_hint"]

        result: Any = {"ok": False, "error": "semantic target could not be resolved"}
        if resolved_ok:
            try:
                result = _call_executor(executor, step["action"], step_params, live_step)
            except Exception as exc:
                result = {"ok": False, "error": str(exc)}
        result_dict = result if isinstance(result, dict) else {"ok": bool(result)}
        post_ok = result_dict.get("ok") is True and result_dict.get("postcondition_ok") is not False
        if post_ok and postcondition_checker is not None:
            try:
                post_ok = bool(postcondition_checker(step, result_dict, skill=skill))
            except Exception as exc:
                post_ok = False
                result_dict["error"] = str(exc)

        step_evidence = {
            "step_index": index,
            "ts": time.time(),
            "action": step["action"],
            "target": step["target"],
            "resolution": resolved,
            "result": result_dict,
            "ok": bool(post_ok),
        }
        step_results.append({
            "step_index": index,
            "action": step["action"],
            "target": step["target"],
            "resolved": resolved,
            "ok": bool(post_ok),
            "evidence": step_evidence,
            "error": result_dict.get("error"),
        })
        evidence.append(step_evidence)
        if not post_ok:
            ok = False
            failure = {
                "step_index": index,
                "reason": result_dict.get("error") or "postcondition check failed",
                "detail": result_dict,
            }
            break

    if ok:
        status = "validated"
        if skill.get("status") != "validated":
            skill = _promote_validated(skill_id, version, root)
    else:
        new_version = next_version(skill_id, base_dir=root)
        draft = dict(skill)
        draft["version"] = new_version
        draft["status"] = "draft"
        draft["evidence"] = list(skill.get("evidence") or []) + evidence
        draft["recovery"] = list(skill.get("recovery") or []) + [
            f"Trial run of v{version} failed at step {failure['step_index']}; re-ground and validate v{new_version}."
        ]
        save_skill(draft, base_dir=root)
        failure["suggested_version"] = new_version
        status = "draft"

    return {
        "ok": ok,
        "status": status,
        "step_results": step_results,
        "evidence": evidence,
        "failure": failure,
        "suggested_version": (failure or {}).get("suggested_version") if failure else None,
        "skill_id": skill_id,
        "version": version,
    }


def register_validated_skill(skill_id: str, version: int, *, host: Any = None,
                             base_dir: Optional[str | Path] = None,
                             skills_root: Optional[str | Path] = None) -> dict:
    """Write a host-loadable skill descriptor (SKILL.md + JSON) and notify host."""
    skill = load_skill(skill_id, version, base_dir=base_dir)
    if skill.get("status") != "validated":
        raise CuaError("SKILL_INVALID",
                       "Only validated skills can be registered",
                       details={"id": skill_id, "version": version, "status": skill.get("status")})
    if skills_root is None:
        from rivulet.skill_loader import default_skill_roots
        skills_root = default_skill_roots()[-1]
    directory = Path(skills_root) / skill_id
    directory.mkdir(parents=True, exist_ok=True)
    if (directory / "SKILL.md").exists():
        descriptor_path = directory / "descriptor.json"
        if not descriptor_path.is_file() or _read_json(descriptor_path).get("id") != skill_id:
            raise CuaError("SKILL_INVALID", "A different skill already uses this directory")
    description = " ".join(str(skill.get("goal") or skill_id).split())[:500] or skill_id
    descriptor = dict(skill)
    descriptor["schema_version"] = SCHEMA_VERSION
    (directory / "descriptor.json").write_text(
        json.dumps(descriptor, indent=2, ensure_ascii=False), encoding="utf-8")
    try:
        import yaml
        body = "```yaml\n" + yaml.safe_dump(
            {"id": skill["id"], "version": skill["version"],
             "status": skill["status"], "steps": skill["steps"]},
            allow_unicode=True, sort_keys=False).rstrip() + "\n```\n"
    except ImportError:
        body = "```json\n" + json.dumps(
            {"id": skill["id"], "version": skill["version"], "status": skill["status"],
             "steps": skill["steps"]}, indent=2, ensure_ascii=False) + "\n```\n"
    front = f"---\nname: {skill_id}\ndescription: {description.replace(chr(10), ' ')}\n---\n"
    skill_md = directory / "SKILL.md"
    skill_md.write_text(front + body, encoding="utf-8")
    root = Path(base_dir) if base_dir is not None else default_base_dir()
    registry_path = root / "registrations.json"
    registry = _read_json(registry_path) if registry_path.is_file() else {}
    key = f"{skill_id}:{version}"
    locations = registry.setdefault(key, [])
    location = str(directory.resolve())
    if location not in locations:
        locations.append(location)
    _write_json(registry_path, registry)

    host_result = None
    if host is not None:
        callback = getattr(host, "register", host)
        host_result = callback({
            "id": skill_id,
            "version": int(version),
            "name": skill_id,
            "description": description,
            "path": str(skill_md.resolve()),
            "descriptor": descriptor,
        })
    return {
        "id": skill_id,
        "version": int(version),
        "status": "validated",
        "path": str(skill_md.resolve()),
        "descriptor_path": str((directory / "descriptor.json").resolve()),
        "host_result": host_result,
    }
