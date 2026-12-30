"""Explicit, window-scoped Windows demonstration recording.

The low-level hooks only enqueue input for the selected window. Text characters
are never recorded by the hooks. Evidence is obtained from the window capture
backend and editable controls are masked before it reaches persistent storage.
"""
from __future__ import annotations

import ctypes
import io
import os
import queue
import threading
import time
from ctypes import wintypes
from typing import Callable


def masked_evidence(observation) -> bytes | None:
    """Return a JPEG with editable fields masked, or no evidence if uncertain."""
    from PIL import Image, ImageDraw

    elements = observation.elements
    window = observation.window
    bounds = window.get("bounds") or {}
    width = bounds.get("right", 0) - bounds.get("left", 0)
    height = bounds.get("bottom", 0) - bounds.get("top", 0)
    if (not getattr(observation, "uia_available", False)
            or not getattr(observation, "uia_complete", False)
            or not elements or width <= 0 or height <= 0):
        return None
    try:
        image = Image.open(io.BytesIO(observation.frame.jpeg)).convert("RGB")
        draw = ImageDraw.Draw(image)
        for element in elements:
            role = str(element.get("role") or "").lower()
            patterns = " ".join(str(p).lower() for p in element.get("patterns", ()))
            sensitive = (element.get("is_password") or element.get("sensitive")
                         or any(word in role for word in ("edit", "text", "password", "document"))
                         or "value" in patterns)
            if not sensitive:
                continue
            rect = element.get("bounds")
            if isinstance(rect, dict):
                rect = [rect.get(k) for k in ("left", "top", "right", "bottom")]
            if not isinstance(rect, (tuple, list)) or len(rect) != 4:
                return None
            left, top, right, bottom = map(float, rect)
            if right <= left or bottom <= top:
                return None
            # Backend bounds are physical pixels relative to the window.
            box = (max(0, int(left * image.width / width) - 2),
                   max(0, int(top * image.height / height) - 2),
                   min(image.width, int(right * image.width / width) + 2),
                   min(image.height, int(bottom * image.height / height) + 2))
            if box[2] > box[0] and box[3] > box[1]:
                draw.rectangle(box, fill=(32, 32, 32))
        output = io.BytesIO()
        image.save(output, "JPEG", quality=75)
        return output.getvalue()
    except (OSError, TypeError, ValueError, KeyError):
        return None


def target_at(observation, x: int, y: int) -> dict:
    """Resolve a physical window-relative point to the smallest containing UIA control."""
    if (not observation or not getattr(observation, "uia_available", False)
            or not getattr(observation, "uia_complete", False)):
        return {}
    candidates = []
    for element in observation.elements:
        rect = element.get("bounds")
        if isinstance(rect, dict):
            rect = [rect.get(k) for k in ("left", "top", "right", "bottom")]
        try:
            left, top, right, bottom = map(float, rect)
        except (TypeError, ValueError):
            continue
        if left <= x < right and top <= y < bottom:
            if element.get("is_password") or element.get("sensitive"):
                return {"sensitive": True}
            candidates.append(((right - left) * (bottom - top), element))
    if not candidates:
        return {}
    element = min(candidates, key=lambda pair: pair[0])[1]
    if "is_password" not in element or not (element.get("automation_id") or element.get("name")):
        return {}
    return {"control_type": element.get("role", ""), "name": element.get("name", ""),
            "automation_id": element.get("automation_id", ""),
            "is_password": bool(element.get("is_password")),
            "sensitive": bool(element.get("sensitive") or element.get("is_password"))}


def focused_target(observation) -> dict:
    """Require a unique UIA focus and an explicit password status."""
    if (not observation or not getattr(observation, "uia_available", False)
            or not getattr(observation, "uia_complete", False)):
        return {}
    focused = [element for element in observation.elements if element.get("focused")]
    if len(focused) != 1 or "is_password" not in focused[0]:
        return {}
    element = focused[0]
    if not element.get("is_password") and not element.get("sensitive"):
        bounds = element.get("bounds") or {}
        try:
            x = (float(bounds["left"]) + float(bounds["right"])) / 2
            y = (float(bounds["top"]) + float(bounds["bottom"])) / 2
        except (KeyError, TypeError, ValueError):
            return {}
        if target_at(observation, x, y).get("sensitive"):
            return {}
    if not (element.get("automation_id") or element.get("name")):
        return {}
    return {"control_type": element.get("role", ""), "name": element.get("name", ""),
            "automation_id": element.get("automation_id", ""),
            "is_password": bool(element["is_password"]),
            "sensitive": bool(element.get("sensitive") or element["is_password"])}


def classify_key(vk: int, modifiers: tuple[str, ...]) -> tuple[str, str | None] | None:
    """Discard printable key codes at the hook boundary."""
    names = {0x0D: "enter", 0x09: "tab", 0x1B: "esc", 0x08: "backspace",
             0x2E: "delete", 0x25: "left", 0x26: "up", 0x27: "right",
             0x28: "down", 0x24: "home", 0x23: "end", 0x21: "pageup", 0x22: "pagedown"}
    if vk in names:
        return "key", "+".join((*modifiers, names[vk]))
    if modifiers in (("ctrl",), ("alt",)) and vk in {ord(c) for c in "ACFOSVXYZ"}:
        return "key", "+".join((*modifiers, chr(vk).lower()))
    if any(mod in modifiers for mod in ("ctrl", "alt")):
        return None
    if 0x30 <= vk <= 0x5A or 0xBA <= vk <= 0xE2 or vk == 0x20:
        return "text", None
    return None


class NativeRecorder:
    """Own a pair of Windows hooks for the duration of an explicit recording."""

    def __init__(self, desktop, window: dict, on_input: Callable):
        self.desktop, self.window, self.on_input = desktop, window, on_input
        self._queue = queue.Queue(maxsize=256)
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._discard = threading.Event()
        self._delivery_lock = threading.Lock()
        self._thread = None
        self._consumer = None
        self._thread_id = 0
        self._error = None
        self._last_observation = None
        self._down = {}
        self._last_text = 0.0

    def start(self):
        if os.name != "nt":
            raise RuntimeError("Native recording requires Windows")
        # A capture must succeed before hooks are installed.
        self._last_observation = self.desktop.observe(self.window, include_uia=True)
        if (not self._last_observation.uia_available or not self._last_observation.uia_complete
                or not self._last_observation.elements):
            raise RuntimeError("A complete UI Automation tree is required for safe native recording")
        self._consumer = threading.Thread(target=self._consume, daemon=True, name="teach-evidence")
        self._thread = threading.Thread(target=self._hooks, daemon=True, name="teach-hooks")
        self._consumer.start()
        self._thread.start()
        if not self._ready.wait(5) or self._error:
            self.stop()
            raise RuntimeError(f"Unable to start native recording: {self._error or 'hook timeout'}")

    def stop(self):
        self._stop.set()
        if self._thread_id and os.name == "nt":
            ctypes.windll.user32.PostThreadMessageW(self._thread_id, 0x0012, 0, 0)
        if self._thread:
            self._thread.join(timeout=5)
        if self._consumer:
            self._consumer.join(timeout=10)
            if self._consumer.is_alive():
                with self._delivery_lock:
                    self._discard.set()
                self._error = self._error or "Some pending recording events could not be captured"

    def pause(self, paused: bool):
        if paused:
            self._paused.set()
        else:
            self._paused.clear()

    def _enqueue(self, item):
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            self._error = "Recording event queue overflow"
            self._stop.set()

    def _hooks(self):
        from ctypes import WINFUNCTYPE

        user = ctypes.WinDLL("user32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        pointer = ctypes.c_void_p
        result = ctypes.c_ssize_t
        hook_proc = WINFUNCTYPE(result, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        user.SetWindowsHookExW.argtypes = [ctypes.c_int, hook_proc, pointer, wintypes.DWORD]
        user.SetWindowsHookExW.restype = pointer
        user.CallNextHookEx.argtypes = [pointer, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        user.CallNextHookEx.restype = result
        user.UnhookWindowsHookEx.argtypes = [pointer]
        user.GetForegroundWindow.restype = pointer
        user.WindowFromPoint.argtypes = [wintypes.POINT]
        user.WindowFromPoint.restype = pointer
        user.GetAncestor.argtypes = [pointer, wintypes.UINT]
        user.GetAncestor.restype = pointer
        user.GetWindowThreadProcessId.argtypes = [pointer, ctypes.POINTER(wintypes.DWORD)]
        user.GetAsyncKeyState.argtypes = [ctypes.c_int]
        kernel.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel.GetModuleHandleW.restype = pointer

        class MouseData(ctypes.Structure):
            _fields_ = [("point", wintypes.POINT), ("data", wintypes.DWORD),
                        ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                        ("extra", ctypes.c_size_t)]

        class KeyData(ctypes.Structure):
            _fields_ = [("vk", wintypes.DWORD), ("scan", wintypes.DWORD),
                        ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                        ("extra", ctypes.c_size_t)]

        def matches(hwnd):
            if not hwnd or user.GetAncestor(hwnd, 2) != self.window["hwnd"]:
                return False
            pid = wintypes.DWORD()
            user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            return pid.value == self.window["pid"]

        @hook_proc
        def mouse(code, message, data):
            try:
                if code >= 0 and not self._stop.is_set() and not self._paused.is_set():
                    event = ctypes.cast(data, ctypes.POINTER(MouseData)).contents
                    if not event.flags & 1 and matches(user.WindowFromPoint(event.point)):
                        if message in (0x0201, 0x0202, 0x0204, 0x0205, 0x020A, 0x020E):
                            delta = ctypes.c_short(event.data >> 16).value
                            self._enqueue(("mouse", int(message), event.point.x, event.point.y,
                                           delta, time.time(), time.monotonic()))
            except Exception:
                pass
            return user.CallNextHookEx(None, code, message, data)

        @hook_proc
        def keyboard(code, message, data):
            try:
                if (code >= 0 and message in (0x0100, 0x0104)
                        and not self._stop.is_set() and not self._paused.is_set()):
                    event = ctypes.cast(data, ctypes.POINTER(KeyData)).contents
                    if not event.flags & 0x10 and matches(user.GetForegroundWindow()):
                        modifiers = tuple(name for key, name in
                                          ((0x11, "ctrl"), (0x12, "alt"), (0x10, "shift"))
                                          if user.GetAsyncKeyState(key) & 0x8000)
                        classified = classify_key(int(event.vk), modifiers)
                        if classified:
                            # The queue contains a text marker or a named
                            # command, never a printable key or scan code.
                            self._enqueue(("key", *classified, time.time(), time.monotonic()))
            except Exception:
                pass
            return user.CallNextHookEx(None, code, message, data)

        hooks = []
        try:
            self._thread_id = kernel.GetCurrentThreadId()
            msg = wintypes.MSG()
            # Create the thread message queue before publishing readiness.
            user.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
            module = kernel.GetModuleHandleW(None)
            for kind, callback in ((14, mouse), (13, keyboard)):
                hook = user.SetWindowsHookExW(kind, callback, module, 0)
                if not hook:
                    raise ctypes.WinError(ctypes.get_last_error())
                hooks.append(hook)
            self._ready.set()
            while not self._stop.is_set() and user.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user.TranslateMessage(ctypes.byref(msg))
                user.DispatchMessageW(ctypes.byref(msg))
        except Exception as exc:
            self._error = str(exc)
        finally:
            for hook in hooks:
                user.UnhookWindowsHookEx(hook)
            self._ready.set()

    def _consume(self):
        while not self._stop.is_set() or not self._queue.empty():
            try:
                item = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                self._process(item)
            except Exception:
                # Losing evidence must never result in a guessed target.
                self._last_observation = None

    def _process(self, item):
        before = self._last_observation
        if item[0] == "mouse" and item[1] in (0x0201, 0x0204):
            if not before:
                return
            _, message, screen_x, screen_y, _, _, _ = item
            bounds = before.window["bounds"]
            x, y = screen_x - bounds["left"], screen_y - bounds["top"]
            self._down[message] = (x, y, target_at(before, x, y))
            self._last_text = 0
            return
        if item[0] == "key":
            _, kind, _, _, mono = item
            if kind == "text":
                if self._last_text and mono - self._last_text < 1.0:
                    self._last_text = mono
                    return
                self._last_text = mono
            else:
                self._last_text = 0
        time.sleep(0.12)
        after = self.desktop.observe(self.window, include_uia=True)
        self._last_observation = after
        if not before or before.window.get("bounds") != after.window.get("bounds"):
            self._down.clear()
            return
        bounds = after.window["bounds"]
        uia = {}
        if item[0] == "mouse":
            _, message, screen_x, screen_y, delta, wall, mono = item
            x, y = screen_x - bounds["left"], screen_y - bounds["top"]
            uia = target_at(before or after, x, y)
            if message in (0x0202, 0x0205):
                start = self._down.pop(0x0201 if message == 0x0202 else 0x0204, None)
                if not start:
                    return
                sx, sy, uia = start
                if abs(x - sx) + abs(y - sy) > 6:
                    action, params = "drag", {"x1": sx, "y1": sy, "x2": x, "y2": y}
                else:
                    action = "click" if message == 0x0202 else "right_click"
                    params = {"x": sx, "y": sy}
            else:
                if message != 0x020A or not delta:
                    return
                action, params = "scroll", {"x": x, "y": y, "clicks": int(delta / 120)}
        else:
            _, kind, key, wall, mono = item
            # The focus may have moved since the hook ran. Require the same
            # identifiable control in the observations on either side.
            previous_target = focused_target(before)
            uia = focused_target(after)
            if not uia or uia != previous_target or uia.get("is_password") or uia.get("sensitive"):
                self._last_text = 0
                return
            if kind == "key" and key:
                action, params = "key", {"keys": key}
            elif kind == "text":
                role = str(uia.get("control_type") or "").lower()
                if role not in {"edit", "document"}:
                    return
                action, params = "type", {"text": "{input_value}"}
            else:
                return
        if not uia or uia.get("is_password") or uia.get("sensitive"):
            return
        before_image = masked_evidence(before) if before else None
        after_image = masked_evidence(after)
        with self._delivery_lock:
            if not self._discard.is_set():
                self.on_input(action, params, uia=uia, window=after.window,
                              before_frame=before_image, after_frame=after_image,
                              ts=wall, monotonic=mono)
