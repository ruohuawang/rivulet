"""Window-scoped desktop observation and input on Windows.

Coordinates are pixels in the returned frame. Foreground input requires an
explicitly activated, identity-checked window and an explicit foreground action.
"""
from __future__ import annotations

import base64
import io
import json
import math
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from PIL import Image, ImageChops, ImageStat

from rivulet.stream.screen import ScreenFrame
from rivulet.vision.background_helper import validate_region
from rivulet.vision.background_pool import PersistentHelperPool
from rivulet.vision.background_win32 import BackgroundError, WindowApi

__all__ = ["BackgroundDesktop", "BackgroundError", "WindowObservation",
           "map_region_point", "map_frame_to_window_point"]


@dataclass
class WindowObservation:
    frame: ScreenFrame | None
    window: dict
    elements: list[dict] = field(default_factory=list)
    ts: float = field(default_factory=time.time)
    uia_available: bool = False
    uia_complete: bool = False
    mode: str = "full"
    crop: dict | None = None
    image_bytes: int = 0
    timings_ns: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.image_bytes == 0 and self.frame is not None:
            self.image_bytes = len(self.frame.jpeg)


def _validate_frame_coords(x, y, frame):
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
           for v in (x, y)):
        raise BackgroundError("INVALID_PARAMETERS", "Coordinates must be finite numbers")
    if not (0 <= x < frame.width and 0 <= y < frame.height):
        raise BackgroundError("INVALID_PARAMETERS", "Coordinates are outside the window image")


def _region_box(crop):
    if crop is None:
        return None
    return {k: crop[k] for k in ("left", "top", "width", "height")}


def map_region_point(observation, x, y):
    """Map a physical window-pixel point into observation.frame coordinates.

    Returns floats (sub-frame precision) so the inverse round-trips within one
    physical pixel even when the crop is downscaled.
    """
    frame = observation.frame
    crop = observation.crop
    if frame is None:
        raise BackgroundError("INVALID_PARAMETERS", "Observation has no image frame")
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
           for v in (x, y)):
        raise BackgroundError("INVALID_PARAMETERS", "Coordinates must be finite numbers")
    if crop is not None:
        left, top, width, height = crop["left"], crop["top"], crop["width"], crop["height"]
        if not (left <= x < left + width and top <= y < top + height):
            raise BackgroundError("INVALID_PARAMETERS", "Point is outside the observed region")
        return ((x - left) * frame.width / width, (y - top) * frame.height / height)
    if not (0 <= x < frame.phys_width and 0 <= y < frame.phys_height):
        raise BackgroundError("INVALID_PARAMETERS", "Point is outside the window image")
    return (x * frame.width / frame.phys_width, y * frame.height / frame.phys_height)


def map_frame_to_window_point(observation, x, y):
    """Map an observation.frame coordinate into physical window pixels."""
    frame = observation.frame
    if frame is None:
        raise BackgroundError("INVALID_PARAMETERS", "Observation has no image frame")
    return BackgroundDesktop._point(frame, x, y, crop=observation.crop)


class BackgroundDesktop:
    map_region_point = staticmethod(map_region_point)
    map_frame_to_window_point = staticmethod(map_frame_to_window_point)

    def __init__(self, *, api=None, helper_timeout=20, persistent_helper=False):
        self.api = api if api is not None else WindowApi()
        self.helper_timeout = helper_timeout
        self.persistent_helper = bool(persistent_helper)
        self.pool = PersistentHelperPool(helper_timeout=helper_timeout) if self.persistent_helper else None
        self._last_timings_ns = {}
        self._visual_watches = {}
        self._watch_lock = threading.RLock()

    def change_events(self, window):
        """Return the accessibility event hint source for an authorized window."""
        from rivulet.vision.hybrid_visual import accessibility_events
        key = (window["hwnd"], window["pid"], window.get("process_started"))
        with self._watch_lock:
            if key not in self._visual_watches:
                self._visual_watches[key] = accessibility_events(window)
            return self._visual_watches[key]

    def stop_change_events(self, window):
        if not window:
            return
        key = (window.get("hwnd"), window.get("pid"), window.get("process_started"))
        with self._watch_lock:
            watch = self._visual_watches.pop(key, None)
        if watch:
            watch.close()

    def close(self):
        with self._watch_lock:
            watches = list(self._visual_watches.values())
            self._visual_watches.clear()
        for watch in watches:
            if watch is not None:
                watch.close()
        if self.pool is not None:
            self.pool.close()

    def list_windows(self):
        return self.api.list_windows()

    def select_window(self, hwnd: int):
        if isinstance(hwnd, bool) or not isinstance(hwnd, int) or hwnd <= 0:
            raise BackgroundError("INVALID_PARAMETERS", "A positive window handle is required")
        return self.api.require(self.api.identity(hwnd))

    @staticmethod
    def _helper_command():
        if getattr(sys, "frozen", False):
            return [sys.executable, "--dsh-window-helper"]
        return [sys.executable, "-m", "rivulet.vision.background_helper"]

    @staticmethod
    def _helper_env():
        """Ensure the helper imports the same source tree as the parent process."""
        if getattr(sys, "frozen", False):
            return None
        root = str(Path(__file__).resolve().parents[2])
        env = os.environ.copy()
        existing = env.get("PYTHONPATH", "")
        parts = [p for p in existing.split(os.pathsep) if p and Path(p) != Path(root)]
        env["PYTHONPATH"] = os.pathsep.join([root] + parts)
        return env

    def _helper(self, request, cancelled=None):
        if self.pool is not None:
            return self.pool.command(request, cancelled)
        start_ns = time.monotonic_ns()
        if cancelled and cancelled():
            raise BackgroundError("CANCELLED", "Operation cancelled")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            process = subprocess.Popen(self._helper_command(), stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       creationflags=flags, env=self._helper_env())
        except OSError as exc:
            raise BackgroundError("WORKER_ERROR", str(exc)) from exc
        deadline = time.monotonic() + self.helper_timeout
        payload = json.dumps(request, ensure_ascii=True).encode("ascii")
        completed = threading.Event()
        result = {}

        def exchange():
            try:
                result["output"] = process.communicate(payload)
            except Exception as exc:
                result["error"] = exc
            finally:
                completed.set()

        # On Windows communicate() can block while writing a large stdin payload.
        # Keep the deadline and cancellation checks on the calling thread.
        io_thread = threading.Thread(target=exchange, name="window-helper-io", daemon=True)
        io_thread.start()
        try:
            while not completed.wait(0.05):
                if (cancelled and cancelled()) or time.monotonic() >= deadline:
                    try:
                        process.kill()
                    except OSError:
                        pass
                    io_thread.join(timeout=2)
                    code = "CANCELLED" if cancelled and cancelled() else "TIMEOUT"
                    raise BackgroundError(code, "Window helper did not finish",
                                          dispatched=request["operation"] == "action")
            if "error" in result:
                raise BackgroundError("WORKER_ERROR", str(result["error"]),
                                      dispatched=request["operation"] == "action")
            stdout, stderr = result["output"]
            if process.returncode:
                raise BackgroundError("WORKER_ERROR", stderr.decode("utf-8", "replace")[-500:],
                                      dispatched=request["operation"] == "action")
            response = json.loads(stdout.decode("utf-8"))
            if not isinstance(response, dict) or not isinstance(response.get("ok"), bool):
                raise ValueError("Invalid helper response")
        except (ValueError, UnicodeError) as exc:
            raise BackgroundError("WORKER_ERROR", "Invalid window helper response",
                                  dispatched=request["operation"] == "action") from exc
        finally:
            if process.poll() is None:
                try:
                    process.kill()
                except OSError:
                    pass
                io_thread.join(timeout=2)
        if not response.get("ok"):
            raise BackgroundError(response.get("code", "WORKER_ERROR"),
                                  response.get("error", "Window helper failed"),
                                  dispatched=request["operation"] == "action" and bool(response.get("dispatched")))
        if not isinstance(response.get("result"), dict):
            raise BackgroundError("WORKER_ERROR", "Invalid window helper result",
                                  dispatched=request["operation"] == "action")
        result = response["result"]
        timings = {k: int(v) for k, v in (result.get("timings_ns") or {}).items()
                   if isinstance(v, (int, float)) and not isinstance(v, bool)}
        timings["helper_spawn_ipc"] = time.monotonic_ns() - start_ns
        self._last_timings_ns = timings
        return result

    def observe(self, ref, max_edge=1600, quality=75, include_uia=True, cancelled=None,
                mode="full", region=None, allow_unmasked=False, allow_partial_mask=False):
        if mode not in ("semantic", "region", "full"):
            raise BackgroundError("INVALID_PARAMETERS", "Invalid observation mode")
        if not 256 <= int(max_edge) <= 4096 or not 20 <= int(quality) <= 95:
            raise BackgroundError("INVALID_PARAMETERS", "Invalid capture settings")
        if mode == "region":
            validate_region(region)
        before = self.api.require(ref)
        if mode != "semantic" and hasattr(self, "_visual_watches"):
            self.change_events(before)
        self._last_timings_ns = {}
        helper_start = time.monotonic_ns()
        result = self._helper({"operation": "observe", "window": before, "max_edge": int(max_edge),
                               "quality": int(quality), "include_uia": bool(include_uia),
                               "mode": mode, "region": region,
                               "allow_unmasked": bool(allow_unmasked),
                               "allow_partial_mask": bool(allow_partial_mask)}, cancelled)
        helper_spawn_ipc_ns = time.monotonic_ns() - helper_start
        after = self.api.require(ref)
        if before["bounds"] != after["bounds"] or before["dpi"] != after["dpi"]:
            raise BackgroundError("STALE_OBSERVATION", "Window moved or changed during capture")
        uia_available = bool(result.get("uia_available"))
        uia_complete = bool(result.get("uia_complete"))
        timings_ns = dict(self._last_timings_ns)
        for key, value in (result.get("timings_ns") or {}).items():
            timings_ns[key] = int(value)
        timings_ns["helper_spawn_ipc"] = helper_spawn_ipc_ns
        self._last_timings_ns = timings_ns
        if mode != "semantic":
            if not (allow_unmasked or allow_partial_mask) and (
                    not include_uia or not uia_available or not uia_complete):
                raise BackgroundError("SENSITIVE_MASK_INCOMPLETE",
                                      "Cannot guarantee sensitive element masking before emitting image bytes")
            if not result.get("image"):
                raise BackgroundError("WORKER_ERROR", "Window helper returned no image bytes")
        frame = None if mode == "semantic" else ScreenFrame(
            jpeg=base64.b64decode(result["image"]), width=result["width"],
            height=result["height"], phys_width=result["physical_width"],
            phys_height=result["physical_height"], label="window")
        crop = result.get("crop") if mode == "region" else None
        observation = WindowObservation(frame, after, result.get("elements", []),
                                        uia_available=uia_available, uia_complete=uia_complete,
                                        mode=mode, crop=crop,
                                        image_bytes=0 if frame is None else len(frame.jpeg),
                                        timings_ns=timings_ns)
        observation._allow_unmasked = bool(allow_unmasked)
        observation._allow_partial_mask = bool(allow_partial_mask)
        return observation

    @staticmethod
    def _element_id(args):
        target = args.get("semantic_target") or {}
        if not isinstance(target, dict):
            target = {}
        return str(args.get("element_id") or target.get("element_id") or target.get("id") or "")

    @staticmethod
    def _point(frame, x, y, crop=None):
        """Map frame coordinates to physical window pixels (applying crop offset/scale)."""
        if frame is None:
            raise BackgroundError("INVALID_PARAMETERS", "Pixel coordinates require an image observation")
        _validate_frame_coords(x, y, frame)
        if crop is not None:
            ox, oy, pw, ph = crop["left"], crop["top"], crop["width"], crop["height"]
        else:
            ox, oy, pw, ph = 0, 0, frame.phys_width, frame.phys_height
        return (ox + min(pw - 1, int(x * pw / frame.width + 1e-9)),
                oy + min(ph - 1, int(y * ph / frame.height + 1e-9)))

    @staticmethod
    def _observation_point(observation, x, y):
        return BackgroundDesktop._point(observation.frame, x, y, crop=observation.crop)

    @staticmethod
    def _contains(bounds, point, crop=None):
        """bounds are physical window pixels; crop translates crop-local points if given."""
        if crop is not None:
            point = (point[0] + crop["left"], point[1] + crop["top"])
        return (bounds.get("left", 0) <= point[0] < bounds.get("right", 0)
                and bounds.get("top", 0) <= point[1] < bounds.get("bottom", 0))

    @staticmethod
    def _image_change(before, after, point=None):
        if before.frame is None or after.frame is None:
            return 1.0
        if (before.frame.width, before.frame.height) != (after.frame.width, after.frame.height):
            return 1.0
        with Image.open(io.BytesIO(before.frame.jpeg)) as a, Image.open(io.BytesIO(after.frame.jpeg)) as b:
            if point is not None:
                crop = before.crop
                if crop is not None:
                    x = int((point[0] - crop["left"]) * a.width / crop["width"])
                    y = int((point[1] - crop["top"]) * a.height / crop["height"])
                else:
                    x = int(point[0] * a.width / before.frame.phys_width)
                    y = int(point[1] * a.height / before.frame.phys_height)
                box = (max(0, x - 24), max(0, y - 24), min(a.width, x + 25), min(a.height, y + 25))
                a, b = a.crop(box), b.crop(box)
            diff = ImageChops.difference(a.convert("RGB"), b.convert("RGB"))
            return sum(ImageStat.Stat(diff).mean) / (3 * 255)

    def validate(self, ref, observation, action, args, cancelled=None):
        if not isinstance(observation, WindowObservation):
            raise BackgroundError("STALE_OBSERVATION", "A window observation is required")
        if time.time() - observation.ts > 15 or time.time() < observation.ts:
            raise BackgroundError("STALE_OBSERVATION", "Observation expired")
        current = self.api.require(ref)
        for key in ("hwnd", "pid", "process_started", "exe", "dpi"):
            if current.get(key) != observation.window.get(key):
                raise BackgroundError("STALE_OBSERVATION", "Window identity or DPI changed")
        old_bounds, new_bounds = observation.window["bounds"], current["bounds"]
        for lo, hi in (("left", "right"), ("top", "bottom")):
            if old_bounds[hi] - old_bounds[lo] != new_bounds[hi] - new_bounds[lo]:
                raise BackgroundError("STALE_OBSERVATION", "Window size changed")
        max_edge = max(256, observation.frame.width, observation.frame.height) if observation.frame else 1600
        fresh = self.observe(ref, max_edge=max_edge, mode=observation.mode,
                             region=_region_box(observation.crop),
                             allow_unmasked=getattr(observation, "_allow_unmasked", False),
                             allow_partial_mask=getattr(observation, "_allow_partial_mask", False),
                             cancelled=cancelled)
        element_id = self._element_id(args)
        if element_id:
            old = next((e for e in observation.elements if e.get("id") == element_id), None)
            new = next((e for e in fresh.elements if e.get("id") == element_id), None)
            if not old or not new or any(old.get(k) != new.get(k) for k in ("name", "role", "bounds", "automation_id")):
                return False, "semantic_target_changed", fresh
            if (new.get("sensitive") or new.get("restricted") or new.get("is_password")
                    or not new.get("enabled", False)):
                return False, "target_blocked", fresh
        elif action in {"click", "right_click", "double_click", "move", "drag"}:
            keys = ("x1", "y1") if action == "drag" else ("x", "y")
            point = self._observation_point(observation, args.get(keys[0]), args.get(keys[1]))
            self.api.require_visual_target(ref["hwnd"], *point)
            if any(self._contains(e.get("bounds", {}), point) and
                   (e.get("sensitive") or e.get("restricted") or e.get("is_password")) for e in fresh.elements):
                return False, "target_blocked", fresh
            if (observation.frame is not None and fresh.frame is not None
                    and self._image_change(observation, fresh, point) > 0.035):
                return False, "target_changed", fresh
        return True, "current", fresh

    def dispatch(self, ref, action, args, observation=None, expectation=None,
                 cancelled: Callable[[], bool] | None = None, return_observation=False):
        args = dict(args or {})
        sent = False
        timings = {}
        self._last_timings_ns = {}

        def collect_timings():
            for key, value in (getattr(self, "_last_timings_ns", {}) or {}).items():
                timings[key] = timings.get(key, 0) + int(value)

        route = "uia" if action in {"invoke", "set_value", "type", "scroll", "toggle", "select", "expand"} else "window_message"
        try:
            if cancelled and cancelled():
                raise BackgroundError("CANCELLED", "Operation cancelled")
            valid, reason, fresh = self.validate(ref, observation, action, args, cancelled=cancelled)
            collect_timings()
            if not valid:
                raise BackgroundError("STALE_OBSERVATION", reason)
            if self.api.target_busy(ref["hwnd"]):
                raise BackgroundError("BLOCKED_POLICY", "User is interacting with the target window")
            element_id = self._element_id(args)
            if args.get("foreground") is True:
                # This path uses real pointer/keyboard input only after the
                # selected window has been explicitly activated.
                from rivulet.vision import act
                route = "foreground"
                if action == "click":
                    if element_id:
                        element = next(e for e in fresh.elements if e.get("id") == element_id)
                        b = element["bounds"]
                        point = ((b["left"] + b["right"]) // 2, (b["top"] + b["bottom"]) // 2)
                    else:
                        point = self._observation_point(observation, args.get("x"), args.get("y"))
                    x, y = self.api.require_foreground_point(fresh.window, *point)
                    self.api.require_visual_target(ref["hwnd"], *point)
                    self.api.require_foreground_point(fresh.window, *point)
                    result = json.loads(act.click(x, y))
                elif action in {"type", "key"}:
                    if element_id:
                        element = next((e for e in fresh.elements if e.get("id") == element_id), None)
                    else:
                        # The model can act on the visually focused field without
                        # receiving a control ID. Bind it to the same safe UIA
                        # control in both observations before sending keyboard input.
                        old_focus = [e for e in observation.elements if e.get("focused")]
                        new_focus = [e for e in fresh.elements if e.get("focused")]
                        element = new_focus[0] if len(old_focus) == len(new_focus) == 1 else None
                        if element and any(old_focus[0].get(k) != element.get(k)
                                           for k in ("id", "name", "role", "bounds", "automation_id")):
                            element = None
                    if (not element or not element.get("focused") or not element.get("enabled", False)
                            or element.get("sensitive") or element.get("restricted") or element.get("is_password")):
                        raise BackgroundError("STALE_OBSERVATION", "A focused, non-sensitive element is required")
                    if self.api.base.foreground_hwnd() != ref["hwnd"]:
                        raise BackgroundError("STALE_OBSERVATION",
                                              "Selected window lost foreground. Reactivate it and observe again; "
                                              "existing window authorization remains valid.")
                    if action == "key":
                        from rivulet.vision.key_policy import normalize_combo
                        keys = normalize_combo(str(args.get("keys") or args.get("value") or ""))
                        if keys not in {"enter", "tab", "esc", "backspace", "ctrl+a", "shift+tab"}:
                            raise BackgroundError("BLOCKED_POLICY", "Key is outside the focused input allowlist")
                        result = json.loads(act.press_key(keys))
                    else:
                        value = args.get("value")
                        if not isinstance(value, str) or any(ord(c) < 32 for c in value):
                            raise BackgroundError("INVALID_PARAMETERS", "Text must be a single string")
                        if args.get("replace") is True:
                            select = json.loads(act.press_key("ctrl+a"))
                            if select.get("error"):
                                raise BackgroundError("DISPATCH_FAILED", str(select["error"]), dispatched=True)
                            sent = True
                            if self.api.base.foreground_hwnd() != ref["hwnd"]:
                                raise BackgroundError("FOREGROUND_AUTHORIZATION_REQUIRED", "Window focus changed", dispatched=True)
                        result = json.loads(act.type_text(value))
                else:
                    raise BackgroundError("UNSUPPORTED_ACTION", "Unsupported foreground action")
                sent = True
                if result.get("error"):
                    raise BackgroundError("DISPATCH_FAILED", str(result["error"]), dispatched=True)
                verified = False
            elif route == "uia":
                if not element_id:
                    if action == "scroll" and "x" in args and "y" in args:
                        point = self._point(fresh.frame, args["x"], args["y"], crop=fresh.crop)
                        candidates = [e for e in fresh.elements if "scroll" in e.get("patterns", [])
                                      and self._contains(e.get("bounds", {}), point)
                                      and not e.get("sensitive") and e.get("enabled")]
                        if candidates:
                            element_id = min(candidates, key=lambda e: (
                                (e["bounds"]["right"] - e["bounds"]["left"])
                                * (e["bounds"]["bottom"] - e["bounds"]["top"])))["id"]
                    if not element_id:
                        raise BackgroundError("UNSUPPORTED_ACTION", "This action requires an accessible element")
                result = self._helper({**args, "operation": "action", "window": fresh.window, "action": action,
                                       "element_id": element_id,
                                       "target_signature": next(e for e in fresh.elements if e["id"] == element_id)}, cancelled)
                collect_timings()
                sent = bool(result.get("dispatched"))
                verified = bool(result.get("verified"))
            elif action in {"click", "right_click", "double_click", "move", "drag"}:
                frame = observation.frame
                bounds_origin = observation.window["bounds"]
                phys_width = frame.phys_width if frame else bounds_origin["right"] - bounds_origin["left"]
                phys_height = frame.phys_height if frame else bounds_origin["bottom"] - bounds_origin["top"]
                if element_id:
                    el = next(e for e in fresh.elements if e["id"] == element_id)
                    bounds = el["bounds"]
                    start = ((bounds["left"] + bounds["right"]) // 2,
                             (bounds["top"] + bounds["bottom"]) // 2)
                    if not (0 <= start[0] < phys_width and 0 <= start[1] < phys_height):
                        raise BackgroundError("INVALID_PARAMETERS", "Element is outside the window")
                else:
                    keys = ("x1", "y1") if action == "drag" else ("x", "y")
                    start = self._observation_point(observation, args.get(keys[0]), args.get(keys[1]))
                end = self._observation_point(observation, args["x2"], args["y2"]) if action == "drag" else start
                self.api.require_visual_target(ref["hwnd"], *start)
                if action == "drag":
                    self.api.require_visual_target(ref["hwnd"], *end)
                recipient, _, _ = self.api.recipient(ref["hwnd"], *start)

                def post(message, flags, point):
                    nonlocal sent
                    if cancelled and cancelled():
                        raise BackgroundError("CANCELLED", "Operation cancelled", dispatched=sent)
                    if self.api.target_busy(ref["hwnd"]):
                        raise BackgroundError("BLOCKED_POLICY", "User is interacting with the target window", dispatched=sent)
                    self.api.post(fresh.window, recipient, message, flags, *point)
                    sent = True

                post(0x0200, 0, start)
                if action != "move":
                    right = action == "right_click"
                    down, up, flag = (0x0204, 0x0205, 2) if right else (0x0201, 0x0202, 1)
                    count = 2 if action == "double_click" else 1
                    for click in range(count):
                        double = click and self.api.supports_double_click(recipient)
                        post((0x0206 if right else 0x0203) if double else down, flag, start)
                        last = start
                        try:
                            if action == "drag":
                                for step in range(1, 13):
                                    point = (round(start[0] + (end[0] - start[0]) * step / 12),
                                             round(start[1] + (end[1] - start[1]) * step / 12))
                                    post(0x0200, flag, point)
                                    last = point
                                    time.sleep(0.025)
                        finally:
                            # Release the original recipient even after cancellation.
                            self.api.post(fresh.window, recipient, up, 0, *last)
                        if count == 2 and click == 0:
                            time.sleep(0.05)
                verified = False
            else:
                raise BackgroundError("UNSUPPORTED_ACTION", "Action is unavailable in background mode")
            evidence = {"uia_readback": verified} if verified else {}
            after = None
            if expectation or return_observation:
                max_edge = max(256, observation.frame.width, observation.frame.height) if observation.frame else 1600
                try:
                    def capture_after():
                        return self.observe(ref, max_edge=max_edge, mode=observation.mode,
                                            region=_region_box(observation.crop),
                                            allow_unmasked=getattr(observation, "_allow_unmasked", False),
                                            allow_partial_mask=getattr(observation, "_allow_partial_mask", False),
                                            cancelled=cancelled)
                    if (args.get("foreground") is True and observation.mode != "semantic"
                            and hasattr(self, "_visual_watches")):
                        from rivulet.vision.hybrid_visual import VisualScheduler
                        after, settle_info = VisualScheduler().settle(
                            capture_after, self._image_change,
                            events=self.change_events(fresh.window), cancelled=cancelled)
                        evidence["hybrid_visual"] = settle_info
                    else:
                        after = capture_after()
                except BackgroundError as exc:
                    # A closing dialog cannot be captured. Only an explicit native
                    # closure postcondition can be established without a new frame.
                    if (exc.code == "STALE_OBSERVATION" and sent
                            and isinstance(expectation, dict) and len(expectation) == 1
                            and expectation.get("window_dismissed") is True
                            and not (cancelled and cancelled())
                            and self.api.is_window_dismissed(ref["hwnd"])):
                        collect_timings()
                        receipt = {"status": "VERIFIED", "route": route, "dispatched": True,
                                   "evidence": {"window_dismissed": True}, "timings_ns": timings}
                        if return_observation:
                            receipt["_observation"] = None
                        return receipt
                    raise
                collect_timings()
            if expectation:
                evidence["expectation"] = self.check_expectation(after, expectation, cancelled=cancelled)
                collect_timings()
                verified = evidence["expectation"] is True
            elif (args.get("foreground") is True and sent and after is not None
                  and observation.frame is not None and after.frame is not None):
                # A changed frame or focused control proves observable progress
                # after dispatch. It does not establish the user's final goal.
                change = self._image_change(observation, after)
                old_focus = [e.get("id") for e in observation.elements if e.get("focused")]
                new_focus = [e.get("id") for e in after.elements if e.get("focused")]
                focus_changed = len(new_focus) == 1 and new_focus != old_focus
                evidence["visual_change"] = round(change, 4)
                evidence["focus_changed"] = focus_changed
                evidence["verification_scope"] = "visual_progress"
                verified = change > 0.01 or focus_changed
            receipt = {"status": "VERIFIED" if verified else "UNKNOWN", "route": route,
                       "dispatched": sent, "evidence": evidence, "timings_ns": timings}
            if return_observation:
                receipt["_observation"] = after
            return receipt
        except BackgroundError as exc:
            dispatched = bool(sent or exc.dispatched)
            return {"status": "UNKNOWN" if dispatched else "NOT_EXECUTED", "route": route,
                    "dispatched": dispatched, "code": exc.code, "error": str(exc),
                    "evidence": {}, "timings_ns": timings}
        except Exception as exc:
            return {"status": "UNKNOWN" if sent else "NOT_EXECUTED", "route": route,
                    "dispatched": sent, "code": "WORKER_ERROR", "error": str(exc),
                    "evidence": {}, "timings_ns": timings}

    def check_expectation(self, observation, expectation, cancelled=None):
        """Check a fresh observation; private value comparisons return only a boolean."""
        if not isinstance(expectation, dict):
            return None
        if "value_matches" not in expectation:
            return self._check_expectation(observation, expectation)
        element_id = expectation.get("element_id")
        if not element_id:
            target = expectation.get("target") or {}
            keys = {"automation_id": "automation_id", "name": "name",
                    "control_type": "role", "role": "role"}
            conditions = [(keys[k], v) for k, v in target.items() if k in keys and v]
            matches = [e for e in observation.elements if conditions and not e.get("sensitive")
                       and all(e.get(k) == v for k, v in conditions)]
            if len(matches) != 1:
                return None
            element_id = matches[0]["id"]
        element = next((e for e in observation.elements if e.get("id") == element_id), None)
        value = expectation["value_matches"]
        if not element or element.get("sensitive") or not isinstance(value, str) or len(value) > 10000:
            return None
        check = self._helper({"operation": "verify", "action": "verify_value",
                              "window": observation.window, "element_id": element_id, "value": value,
                              "target_signature": element}, cancelled)
        return check.get("matches")

    @staticmethod
    def _check_expectation(observation, expectation):
        if not isinstance(expectation, dict):
            return None
        element_id = expectation.get("element_id")
        target = expectation.get("target")
        if not element_id and isinstance(target, dict):
            keys = {"automation_id": "automation_id", "name": "name",
                    "control_type": "role", "role": "role"}
            conditions = [(keys[k], v) for k, v in target.items() if k in keys and v]
            if not conditions:
                return None
            matches = [e for e in observation.elements if not e.get("sensitive")
                       and all(e.get(k) == v for k, v in conditions)]
            if len(matches) != 1:
                return None
            element_id = matches[0]["id"]
        if element_id:
            element = next((e for e in observation.elements if e.get("id") == element_id), None)
            if "exists" in expectation:
                return True if element and expectation["exists"] is True else None
            if element and expectation.get("property") in {"name", "enabled", "focused", "role"}:
                return element.get(expectation["property"]) == expectation.get("equals")
        if "window_title" in expectation:
            return observation.window.get("title") == expectation["window_title"]
        if "window_title_contains" in expectation:
            text = expectation["window_title_contains"]
            return isinstance(text, str) and bool(text) and text.casefold() in str(
                observation.window.get("title") or "").casefold()
        return None
