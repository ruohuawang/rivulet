"""Observation ring, semantic targets and postcondition evidence for DSH CUA.

A screenshot by itself is never proof that an action succeeded. ``evaluate_postcondition``
requires target-local visual change for pointer actions, full visual change plus
window/focus identity for keyboard actions, or explicit expectation checks.
Inconclusive evidence returns ``UNKNOWN`` (never a blind retry).
"""
from __future__ import annotations

import base64
import io
import json
import math
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from PIL import Image

from rivulet.integrations.cua_schema import (
    TOKEN_PREFIX,
    make_observation_token,
    verify_observation_token as _schema_verify_observation_token,
)
from rivulet.stream.actions import ActionCommand, CoordMapper
from rivulet.stream.screen import (
    ScreenFrame,
    capture_frame,
    visual_diff_ratio,
    target_visual_diff,
)
from rivulet.vision.uia_context import WindowsUIAProvider

__all__ = ["Observation", "ObservationRing"]

MIN_FPS = 5
MAX_FPS = 15
DEFAULT_CHANGE_THRESHOLD = 0.01
DEFAULT_POINTER_THRESHOLD = 0.01
DEFAULT_KEYBOARD_THRESHOLD = 0.005


@dataclass
class Observation:
    """A framed screen observation plus grounding identity and token."""
    frame: ScreenFrame
    token: str
    window: dict = field(default_factory=dict)
    display: dict = field(default_factory=dict)
    region: dict = field(default_factory=dict)
    diff: float = 0.0
    ui_elements: list[dict] = field(default_factory=list)
    text: str = ""
    ts: float = 0.0

    def context(self) -> dict:
        return {"win": dict(self.window), "disp": dict(self.display),
                "region": dict(self.region)}

    def as_dict(self, *, include_image: bool = True) -> dict:
        frame = self.frame
        if hasattr(frame, "meta"):
            frame_meta = frame.meta()
        elif isinstance(frame, dict):
            frame_meta = {k: v for k, v in frame.items() if k != "jpeg"}
        else:
            frame_meta = {k: getattr(frame, k) for k in (
                "seq", "width", "height", "phys_width", "phys_height",
                "label", "path", "diff", "ts") if hasattr(frame, k)}
        out: dict[str, Any] = {
            "token": self.token,
            "frame": frame_meta,
            "window": dict(self.window),
            "display": dict(self.display),
            "region": dict(self.region),
            "diff": float(self.diff),
            "ts": float(self.ts),
        }
        if self.ui_elements:
            out["ui_elements"] = [dict(e) for e in self.ui_elements]
        if include_image:
            jpeg = getattr(frame, "jpeg", b"") or b""
            out["image"] = base64.b64encode(jpeg).decode("ascii")
        return out


def _as_observation(value: Any) -> Optional[Observation]:
    if value is None:
        return None
    if isinstance(value, Observation):
        return value
    if isinstance(value, dict):
        if isinstance(value.get("observation"), Observation):
            return value["observation"]
        frame = value.get("frame")
        if isinstance(frame, dict):
            fields = ("jpeg", "width", "height", "phys_width", "phys_height",
                      "seq", "ts", "label", "path", "diff")
            frame = ScreenFrame(**{k: frame[k] for k in fields if k in frame})
        if not isinstance(frame, ScreenFrame):
            return None
        return Observation(
            frame=frame,
            token=str(value.get("token") or ""),
            window=dict(value.get("window") or {}),
            display=dict(value.get("display") or {}),
            region=dict(value.get("region") or {}),
            diff=float(value.get("diff") or 0.0),
            ui_elements=list(value.get("ui_elements") or []),
            text=str(value.get("text") or ""),
            ts=float(value.get("ts") or frame.ts),
        )
    return None


def _crop_frame(frame: ScreenFrame, region: dict) -> tuple[ScreenFrame, dict]:
    """Crop a model-frame region and return the new frame plus token metadata."""
    box = region if isinstance(region, dict) else {}
    try:
        x = float(box.get("x", box.get("left", 0)))
        y = float(box.get("y", box.get("top", 0)))
        width = float(box.get("width") or 0)
        height = float(box.get("height") or 0)
        if "right" in box and "left" in box and not box.get("width"):
            width = float(box["right"]) - x
        if "bottom" in box and "top" in box and not box.get("height"):
            height = float(box["bottom"]) - y
    except (TypeError, ValueError):
        raise ValueError("region 坐标必须为有限数字")
    if not all(math.isfinite(v) for v in (x, y, width, height)) or width <= 0 or height <= 0:
        raise ValueError("region 宽高必须为正数")
    left = max(0, min(int(round(x)), max(0, frame.width - 1)))
    top = max(0, min(int(round(y)), max(0, frame.height - 1)))
    right = max(left + 1, min(int(round(x + width)), frame.width))
    bottom = max(top + 1, min(int(round(y + height)), frame.height))
    with Image.open(io.BytesIO(frame.jpeg)) as img:
        crop = img.crop((left, top, right, bottom)).convert("RGB")
        buf = io.BytesIO()
        crop.save(buf, format="JPEG", quality=75)
        jpeg = buf.getvalue()
    crop_w, crop_h = right - left, bottom - top
    phys_w = max(1, int(round(frame.phys_width * crop_w / max(1, frame.width))))
    phys_h = max(1, int(round(frame.phys_height * crop_h / max(1, frame.height))))
    cropped = ScreenFrame(
        jpeg=jpeg, width=crop_w, height=crop_h,
        phys_width=phys_w, phys_height=phys_h,
        seq=frame.seq, ts=frame.ts, label=frame.label,
    )
    meta = {"x": left, "y": top, "width": crop_w, "height": crop_h,
            "phys_width": phys_w, "phys_height": phys_h}
    return cropped, meta


class ObservationRing:
    """Optional 5–15 FPS ring buffer of framed observations with diff tracking."""

    def __init__(
        self,
        capture: Optional[Callable[[], ScreenFrame]] = None,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        provider: Optional[Any] = None,
        maxlen: int = 8,
        token_factory: Callable[..., str] = make_observation_token,
        diff_fn: Callable[[Any, Any], float] = visual_diff_ratio,
        target_diff_fn: Callable[[Any, Any, Any, Any], float] = target_visual_diff,
        change_threshold: float = DEFAULT_CHANGE_THRESHOLD,
        pointer_threshold: float = DEFAULT_POINTER_THRESHOLD,
        keyboard_threshold: float = DEFAULT_KEYBOARD_THRESHOLD,
    ):
        self.capture = capture or (lambda: capture_frame(max_edge=1600, quality=75))
        self.clock = clock
        self.sleep = sleep
        self.provider = provider if provider is not None else WindowsUIAProvider()
        self.maxlen = max(1, int(maxlen))
        self.token_factory = token_factory
        self.diff_fn = diff_fn
        self.target_diff_fn = target_diff_fn
        self.change_threshold = float(change_threshold)
        self.pointer_threshold = float(pointer_threshold)
        self.keyboard_threshold = float(keyboard_threshold)
        self._frames: deque[Observation] = deque(maxlen=self.maxlen)
        self._by_token: dict[str, Observation] = {}
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.fps = 0
        self._seq = 0
        self.semantic_ttl_s = 0.4
        self._semantic_cache: list[dict] = []
        self._semantic_ts = -1e9
        self.change_event = threading.Event()

    # ── ring lifecycle ─────────────────────────────────────────────
    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and not self._stop.is_set())

    def start(self, fps: float = 5) -> None:
        clamped = max(MIN_FPS, min(MAX_FPS, int(round(float(fps)))))
        self.fps = clamped
        if self.running:
            return
        self._stop.clear()
        self.change_event.clear()
        self._thread = threading.Thread(
            target=self._loop, name="rivulet-dsh-observation-ring", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        self.fps = 0
        if thread and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def _loop(self) -> None:
        interval = 1.0 / max(1, self.fps)
        while not self._stop.is_set():
            try:
                obs = self.observe()
                if obs.diff >= self.change_threshold:
                    self.change_event.set()
                else:
                    self.change_event.clear()
            except Exception:
                self.change_event.clear()
            self._stop.wait(interval)

    # ── identity & capture ─────────────────────────────────────────
    def _window_identity(self) -> dict:
        try:
            ctx = self.provider.foreground_context()
        except Exception:
            return {}
        hwnd = int(getattr(ctx, "hwnd", 0) or 0)
        if not hwnd:
            return {}
        return {
            "hwnd": hwnd,
            "pid": int(getattr(ctx, "pid", 0) or 0),
            "created": float(getattr(ctx, "process_created_at", 0.0) or 0.0),
            "exe": str(getattr(ctx, "exe_path", "") or ""),
            "title": str(getattr(ctx, "window_title", "") or ""),
            "focus_hwnd": int(getattr(ctx, "focus_hwnd", 0) or 0),
            "focus_control_identity": str(getattr(ctx, "focus_control_identity", "") or ""),
            "verified": bool(getattr(ctx, "verified", False)),
            "reason": str(getattr(ctx, "reason", "") or ""),
        }

    @staticmethod
    def _display_identity(frame: ScreenFrame) -> dict:
        return {"phys_width": int(frame.phys_width), "phys_height": int(frame.phys_height)}

    def observe(self, region: Optional[dict] = None) -> Observation:
        """Capture a fresh observation, optionally cropping to ``region``."""
        frame = self.capture()
        if region is not None:
            frame, region_meta = _crop_frame(frame, region)
        else:
            region_meta = {}
        window = self._window_identity()
        display = self._display_identity(frame)
        now = float(self.clock())
        with self._lock:
            prev = self._frames[-1] if self._frames else None
            diff = visual_diff_ratio(prev.frame, frame) if prev is not None else 1.0
            self._seq += 1
            frame.seq = self._seq
            token = self.token_factory(
                window=window, display=display, region=region_meta,
                seq=self._seq, ts=now,
            )
            obs = Observation(
                frame=frame, token=token, window=window, display=display,
                region=region_meta, diff=float(diff),
                ui_elements=self.semantic_targets(), ts=now,
            )
            self._frames.append(obs)
            self._by_token[token] = obs
            if len(self._by_token) > self.maxlen * 4:
                for old in list(self._by_token)[:-self.maxlen * 2]:
                    self._by_token.pop(old, None)
            return obs

    def latest(self) -> Optional[Observation]:
        with self._lock:
            return self._frames[-1] if self._frames else None

    def resolve_token(self, token: Any) -> Optional[Observation]:
        if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX):
            return None
        with self._lock:
            return self._by_token.get(token)

    def verify_observation_token(self, token: Any) -> tuple[bool, str, Observation]:
        """Validate a token against the current window/display/region context."""
        obs = self.observe()
        ok, reason = _schema_verify_observation_token(token, obs.context(), now=float(self.clock()))
        return ok, reason, obs

    def wait_for_change(self, timeout_s: float = 5.0, threshold: float = DEFAULT_CHANGE_THRESHOLD,
                        baseline_token: Optional[str] = None) -> dict:
        timeout = max(0.1, min(60.0, float(timeout_s)))
        thr = max(0.0, min(1.0, float(threshold)))
        baseline = self.resolve_token(baseline_token) if baseline_token else None
        if baseline is None:
            baseline = self.latest() or self.observe()
        deadline = self.clock() + timeout
        interval = 1.0 / max(MIN_FPS, min(MAX_FPS, self.fps or MIN_FPS))
        last: Optional[Observation] = None
        while True:
            last = self.observe()
            diff = float(self.diff_fn(baseline.frame, last.frame))
            if diff >= thr:
                return {"changed": True, "diff": diff, "observation": last, "timed_out": False}
            remaining = deadline - self.clock()
            if remaining <= 0:
                return {"changed": False, "diff": diff, "observation": last, "timed_out": True}
            self.sleep(min(interval, remaining))

    # ── semantic UIA targets ───────────────────────────────────────
    def semantic_targets(self, points: tuple[tuple[int, int], ...] = ()) -> list[dict]:
        """UIA metadata; rects are diagnostic fallbacks, never authoritative identity."""
        if not points and 0 <= self.clock() - self._semantic_ts < self.semantic_ttl_s:
            return list(self._semantic_cache)
        out: list[dict] = []
        try:
            ctx = self.provider.foreground_context()
            if ctx is not None and int(getattr(ctx, "hwnd", 0) or 0):
                out.append({
                    "name": str(getattr(ctx, "control_name", "") or ""),
                    "control_type": str(getattr(ctx, "control_type", "") or ""),
                    "automation_id": str(getattr(ctx, "automation_id", "") or ""),
                    "focus_control_identity": str(getattr(ctx, "focus_control_identity", "") or ""),
                    "hwnd": int(ctx.hwnd),
                    "pid": int(getattr(ctx, "pid", 0) or 0),
                    "rect": list(getattr(ctx, "rect", ()) or ()),
                    "is_password": bool(getattr(ctx, "is_password", False)),
                    "verified": bool(getattr(ctx, "verified", False)),
                    "coordinate_space": "physical",
                    "coordinates_authoritative": False,
                })
        except Exception:
            pass
        for px, py in points:
            try:
                ctx = self.provider.context_at(int(px), int(py))
                if ctx is None or not int(getattr(ctx, "hwnd", 0) or 0):
                    continue
                out.append({
                    "name": str(getattr(ctx, "control_name", "") or ""),
                    "control_type": str(getattr(ctx, "control_type", "") or ""),
                    "automation_id": str(getattr(ctx, "automation_id", "") or ""),
                    "hwnd": int(ctx.hwnd),
                    "pid": int(getattr(ctx, "pid", 0) or 0),
                    "rect": list(getattr(ctx, "rect", ()) or ()),
                    "point": [int(px), int(py)],
                    "is_password": bool(getattr(ctx, "is_password", False)),
                    "verified": bool(getattr(ctx, "verified", False)),
                    "coordinate_space": "physical",
                    "coordinates_authoritative": False,
                })
            except Exception:
                continue
        if not points:
            self._semantic_cache = list(out)
            self._semantic_ts = float(self.clock())
        return out

    # ── postcondition verification ─────────────────────────────────
    @staticmethod
    def _text_sources(obs: Observation) -> list[str]:
        sources: list[str] = []
        if obs.text:
            sources.append(obs.text)
        for elem in obs.ui_elements or []:
            name = elem.get("name") if isinstance(elem, dict) else getattr(elem, "name", "")
            if name:
                sources.append(str(name))
        title = (obs.window or {}).get("title")
        if title:
            sources.append(str(title))
        return sources

    def _expectation_checks(self, expectation: dict,
                            before: Observation, after: Observation) -> dict[str, Optional[bool]]:
        checks: dict[str, Optional[bool]] = {}
        for key, expected in (expectation or {}).items():
            if expected is None:
                continue
            if key == "text_present":
                needles = [expected] if isinstance(expected, str) else list(expected or [])
                sources = self._text_sources(after)
                if not sources or not needles:
                    checks[key] = None
                else:
                    haystack = "\n".join(sources).lower()
                    checks[key] = all(str(n).lower() in haystack for n in needles)
            elif key == "file_exists":
                try:
                    checks[key] = Path(os.path.expanduser(str(expected))).exists()
                except (OSError, ValueError):
                    checks[key] = None
            elif key == "window_title_contains":
                title = (after.window or {}).get("title")
                checks[key] = (None if not title
                               else str(expected).lower() in str(title).lower())
            elif key == "uia_name":
                names = [str(e.get("name") or "") for e in (after.ui_elements or [])
                         if isinstance(e, dict) and e.get("name")]
                checks[key] = (None if not names
                               else any(str(expected).lower() in n.lower() for n in names))
            elif key == "visual_change":
                if not isinstance(expected, dict):
                    threshold = DEFAULT_CHANGE_THRESHOLD if expected else 0.0
                    expect_change = bool(expected)
                else:
                    expect_change = bool(expected.get("changed", True))
                    threshold = float(expected.get("threshold", DEFAULT_CHANGE_THRESHOLD))
                try:
                    diff = float(self.diff_fn(before.frame, after.frame))
                    checks[key] = (diff >= threshold) if expect_change else (diff < threshold)
                except Exception:
                    checks[key] = None
        return checks

    @staticmethod
    def _same_window(before: Observation, after: Observation) -> bool:
        wb, wa = before.window or {}, after.window or {}
        for key in ("hwnd", "pid"):
            bv, av = wb.get(key), wa.get(key)
            if bv not in (None, "", 0) and av not in (None, "", 0) and bv != av:
                return False
        return True

    def evaluate_postcondition(self, action: str, args: dict,
                               before_obs: Any, after_obs: Any,
                               expectation: Optional[dict] = None) -> dict:
        """Return ``{"status": VERIFIED|UNKNOWN|FAILED, "evidence": {...}, "reason": ...}``."""
        before, after = _as_observation(before_obs), _as_observation(after_obs)
        evidence: dict[str, Any] = {}
        if before is None or after is None:
            return {"status": "UNKNOWN", "reason": "missing_before_or_after_observation",
                    "evidence": evidence}

        checks = self._expectation_checks(expectation or {}, before, after)
        if checks:
            evidence["expectations"] = {k: (None if v is None else bool(v))
                                        for k, v in checks.items()}
            if any(v is False for v in checks.values()):
                return {"status": "FAILED", "reason": "expectation_not_met",
                        "evidence": evidence}
            if all(v is True for v in checks.values()):
                return {"status": "VERIFIED", "reason": "expectations_verified",
                        "evidence": evidence}
            return {"status": "UNKNOWN", "reason": "expectations_inconclusive",
                    "evidence": evidence}

        canonical = "click" if action in {"right_click", "double_click"} else action
        args = dict(args or {})
        pointer = {"click", "move", "drag", "scroll"}
        keyboard = {"type", "key"}
        evidence["window_before"] = dict(before.window or {})
        evidence["window_after"] = dict(after.window or {})
        try:
            full_diff = float(self.diff_fn(before.frame, after.frame))
        except Exception:
            full_diff = 0.0
        evidence["visual_diff"] = full_diff

        if canonical in pointer:
            mapper = CoordMapper(
                before.frame.width, before.frame.height,
                before.frame.phys_width, before.frame.phys_height,
            )
            cmd = ActionCommand(canonical, args)
            try:
                tdiff = float(self.target_diff_fn(before.frame, after.frame, cmd, mapper))
            except Exception:
                tdiff = full_diff
            evidence["target_visual_diff"] = tdiff
            evidence["threshold"] = self.pointer_threshold
            if tdiff >= self.pointer_threshold:
                return {"status": "VERIFIED", "reason": "target_visual_change",
                        "evidence": evidence}
            return {"status": "UNKNOWN", "reason": "no_target_visual_change",
                    "evidence": evidence}

        if canonical in keyboard:
            evidence["threshold"] = self.keyboard_threshold
            if not self._same_window(before, after):
                return {"status": "UNKNOWN", "reason": "window_identity_changed",
                        "evidence": evidence}
            if full_diff >= self.keyboard_threshold:
                return {"status": "VERIFIED", "reason": "keyboard_visual_change",
                        "evidence": evidence}
            return {"status": "UNKNOWN", "reason": "no_keyboard_visual_change",
                    "evidence": evidence}

        return {"status": "UNKNOWN", "reason": "no_postcondition_rule",
                "evidence": evidence}
