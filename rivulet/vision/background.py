"""Strict window-scoped desktop observation and input on Windows.

Coordinates are pixels in the returned frame. The backend never invokes system
mouse/keyboard input, changes the clipboard, or activates a window.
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
from typing import Callable

from PIL import Image, ImageChops, ImageStat

from rivulet.stream.screen import ScreenFrame
from rivulet.vision.background_win32 import BackgroundError, WindowApi

__all__ = ["BackgroundDesktop", "BackgroundError", "WindowObservation"]


@dataclass
class WindowObservation:
    frame: ScreenFrame
    window: dict
    elements: list[dict] = field(default_factory=list)
    ts: float = field(default_factory=time.time)
    uia_available: bool = False
    uia_complete: bool = False


class BackgroundDesktop:
    def __init__(self, *, api=None, helper_timeout=20):
        self.api = api if api is not None else WindowApi()
        self.helper_timeout = helper_timeout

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

    def _helper(self, request, cancelled=None):
        if cancelled and cancelled():
            raise BackgroundError("CANCELLED", "Operation cancelled")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            process = subprocess.Popen(self._helper_command(), stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       creationflags=flags)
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
        return response["result"]

    def observe(self, ref, max_edge=1600, quality=75, include_uia=True, cancelled=None):
        if not 256 <= int(max_edge) <= 4096 or not 20 <= int(quality) <= 95:
            raise BackgroundError("INVALID_PARAMETERS", "Invalid capture settings")
        before = self.api.require(ref)
        result = self._helper({"operation": "observe", "window": before, "max_edge": int(max_edge),
                               "quality": int(quality), "include_uia": bool(include_uia)}, cancelled)
        after = self.api.require(ref)
        if before["bounds"] != after["bounds"] or before["dpi"] != after["dpi"]:
            raise BackgroundError("STALE_OBSERVATION", "Window moved or changed during capture")
        frame = ScreenFrame(jpeg=base64.b64decode(result["image"]), width=result["width"],
                            height=result["height"], phys_width=result["physical_width"],
                            phys_height=result["physical_height"], label="window")
        return WindowObservation(frame, after, result.get("elements", []),
                                 uia_available=bool(result.get("uia_available")),
                                 uia_complete=bool(result.get("uia_complete")))

    @staticmethod
    def _element_id(args):
        target = args.get("semantic_target") or {}
        if not isinstance(target, dict):
            target = {}
        return str(args.get("element_id") or target.get("element_id") or target.get("id") or "")

    @staticmethod
    def _point(frame, x, y):
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
               for v in (x, y)):
            raise BackgroundError("INVALID_PARAMETERS", "Coordinates must be finite numbers")
        if not (0 <= x < frame.width and 0 <= y < frame.height):
            raise BackgroundError("INVALID_PARAMETERS", "Coordinates are outside the window image")
        return (min(frame.phys_width - 1, int(x * frame.phys_width / frame.width)),
                min(frame.phys_height - 1, int(y * frame.phys_height / frame.height)))

    @staticmethod
    def _contains(bounds, point):
        return (bounds.get("left", 0) <= point[0] < bounds.get("right", 0)
                and bounds.get("top", 0) <= point[1] < bounds.get("bottom", 0))

    @staticmethod
    def _image_change(before, after, point=None):
        if (before.frame.width, before.frame.height) != (after.frame.width, after.frame.height):
            return 1.0
        with Image.open(io.BytesIO(before.frame.jpeg)) as a, Image.open(io.BytesIO(after.frame.jpeg)) as b:
            if point is not None:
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
        fresh = self.observe(ref, max_edge=max(256, observation.frame.width, observation.frame.height),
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
            point = self._point(observation.frame, args.get(keys[0]), args.get(keys[1]))
            self.api.require_visual_target(ref["hwnd"], *point)
            if any(self._contains(e.get("bounds", {}), point) and
                   (e.get("sensitive") or e.get("restricted") or e.get("is_password")) for e in fresh.elements):
                return False, "target_blocked", fresh
            if self._image_change(observation, fresh, point) > 0.035:
                return False, "target_changed", fresh
        return True, "current", fresh

    def dispatch(self, ref, action, args, observation=None, expectation=None,
                 cancelled: Callable[[], bool] | None = None, return_observation=False):
        args = dict(args or {})
        sent = False
        route = "uia" if action in {"invoke", "set_value", "type", "scroll", "toggle", "select", "expand"} else "window_message"
        try:
            if cancelled and cancelled():
                raise BackgroundError("CANCELLED", "Operation cancelled")
            valid, reason, fresh = self.validate(ref, observation, action, args, cancelled=cancelled)
            if not valid:
                raise BackgroundError("STALE_OBSERVATION", reason)
            if self.api.target_busy(ref["hwnd"]):
                raise BackgroundError("BLOCKED_POLICY", "User is interacting with the target window")
            element_id = self._element_id(args)
            if route == "uia":
                if not element_id:
                    if action == "scroll" and "x" in args and "y" in args:
                        point = self._point(fresh.frame, args["x"], args["y"])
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
                sent = bool(result.get("dispatched"))
                verified = bool(result.get("verified"))
            elif action in {"click", "right_click", "double_click", "move", "drag"}:
                frame = observation.frame
                if element_id:
                    el = next(e for e in fresh.elements if e["id"] == element_id)
                    bounds = el["bounds"]
                    start = ((bounds["left"] + bounds["right"]) // 2,
                             (bounds["top"] + bounds["bottom"]) // 2)
                    if not (0 <= start[0] < frame.phys_width and 0 <= start[1] < frame.phys_height):
                        raise BackgroundError("INVALID_PARAMETERS", "Element is outside the window")
                else:
                    keys = ("x1", "y1") if action == "drag" else ("x", "y")
                    start = self._point(frame, args.get(keys[0]), args.get(keys[1]))
                end = self._point(frame, args.get("x2"), args.get("y2")) if action == "drag" else start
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
                after = self.observe(ref, max_edge=max(256, observation.frame.width, observation.frame.height),
                                     cancelled=cancelled)
            if expectation:
                evidence["expectation"] = self.check_expectation(after, expectation, cancelled=cancelled)
                verified = evidence["expectation"] is True
            receipt = {"status": "VERIFIED" if verified else "UNKNOWN", "route": route,
                       "dispatched": sent, "evidence": evidence}
            if return_observation:
                receipt["_observation"] = after
            return receipt
        except BackgroundError as exc:
            dispatched = bool(sent or exc.dispatched)
            return {"status": "UNKNOWN" if dispatched else "NOT_EXECUTED", "route": route,
                    "dispatched": dispatched, "code": exc.code, "error": str(exc), "evidence": {}}
        except Exception as exc:
            return {"status": "UNKNOWN" if sent else "NOT_EXECUTED", "route": route,
                    "dispatched": sent, "code": "WORKER_ERROR", "error": str(exc), "evidence": {}}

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
        return None
