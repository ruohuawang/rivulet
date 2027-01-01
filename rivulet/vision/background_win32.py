"""Window-scoped Win32 operations. No desktop input or clipboard APIs are used."""
from __future__ import annotations

import ctypes as c
from ctypes import wintypes as w
from contextlib import contextmanager
import os
import re

from rivulet.vision.uia_context import Win32Api


class BackgroundError(RuntimeError):
    def __init__(self, code, message, *, dispatched=False):
        super().__init__(message)
        self.code = code
        self.dispatched = dispatched


class BitmapInfoHeader(c.Structure):
    _fields_ = [
        ("size", w.DWORD), ("width", w.LONG), ("height", w.LONG),
        ("planes", w.WORD), ("bits", w.WORD), ("compression", w.DWORD),
        ("image_size", w.DWORD), ("x_pixels", w.LONG), ("y_pixels", w.LONG),
        ("colors", w.DWORD), ("important", w.DWORD),
    ]


class WindowApi:
    def __init__(self):
        if os.name != "nt":
            raise BackgroundError("NO_DESKTOP", "Window background input requires Windows")
        self.base = Win32Api()
        self.user = self.base.user32
        self.gdi = c.WinDLL("gdi32", use_last_error=True)
        u, g = self.user, self.gdi
        signatures = (
            (u, "GetClientRect", w.BOOL, [w.HWND, c.POINTER(w.RECT)]),
            (u, "ClientToScreen", w.BOOL, [w.HWND, c.POINTER(w.POINT)]),
            (u, "ScreenToClient", w.BOOL, [w.HWND, c.POINTER(w.POINT)]),
            (u, "PhysicalToLogicalPointForPerMonitorDPI", w.BOOL, [w.HWND, c.POINTER(w.POINT)]),
            (u, "GetWindowDpiAwarenessContext", c.c_void_p, [w.HWND]),
            (u, "GetWindowLongW", w.LONG, [w.HWND, c.c_int]),
            (u, "GetClassLongW", w.DWORD, [w.HWND, c.c_int]),
            (u, "MapWindowPoints", c.c_int, [w.HWND, w.HWND, c.POINTER(w.POINT), w.UINT]),
            (u, "ChildWindowFromPointEx", w.HWND, [w.HWND, w.POINT, w.UINT]),
            (u, "IsIconic", w.BOOL, [w.HWND]),
            (u, "IsChild", w.BOOL, [w.HWND, w.HWND]),
            (u, "IsWindowEnabled", w.BOOL, [w.HWND]),
            (u, "PostMessageW", w.BOOL, [w.HWND, w.UINT, w.WPARAM, w.LPARAM]),
            (u, "SetForegroundWindow", w.BOOL, [w.HWND]),
            (u, "GetWindowThreadProcessId", w.DWORD, [w.HWND, c.POINTER(w.DWORD)]),
            (u, "AttachThreadInput", w.BOOL, [w.DWORD, w.DWORD, w.BOOL]),
            (u, "ShowWindowAsync", w.BOOL, [w.HWND, c.c_int]),
            (u, "WindowFromPoint", w.HWND, [w.POINT]),
            (u, "GetAncestor", w.HWND, [w.HWND, w.UINT]),
            (u, "PrintWindow", w.BOOL, [w.HWND, w.HDC, w.UINT]),
            (u, "GetDC", w.HDC, [w.HWND]),
            (u, "ReleaseDC", c.c_int, [w.HWND, w.HDC]),
            (g, "CreateCompatibleDC", w.HDC, [w.HDC]),
            (g, "CreateDIBSection", w.HBITMAP, [w.HDC, c.POINTER(BitmapInfoHeader), w.UINT, c.POINTER(c.c_void_p), w.HANDLE, w.DWORD]),
            (g, "SelectObject", w.HANDLE, [w.HDC, w.HANDLE]),
            (g, "DeleteObject", w.BOOL, [w.HANDLE]),
            (g, "DeleteDC", w.BOOL, [w.HDC]),
        )
        for dll, name, result, args in signatures:
            fn = getattr(dll, name)
            fn.restype, fn.argtypes = result, args
        self.enum_type = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
        self.kernel = c.WinDLL("kernel32", use_last_error=True)
        self.kernel.GetCurrentThreadId.restype = w.DWORD
        u.EnumWindows.argtypes = [self.enum_type, w.LPARAM]
        u.EnumWindows.restype = w.BOOL
        self.dpi_context = getattr(u, "SetThreadDpiAwarenessContext", None)
        if self.dpi_context:
            self.dpi_context.argtypes = [c.c_void_p]
            self.dpi_context.restype = c.c_void_p

    @contextmanager
    def physical_pixels(self):
        previous = self.dpi_context(c.c_void_p(-4)) if self.dpi_context else None
        try:
            yield
        finally:
            if previous:
                self.dpi_context(previous)

    def is_window_dismissed(self, hwnd):
        """A dismissed dialog is destroyed or hidden, and is never minimized."""
        hwnd = int(hwnd)
        if not self.user.IsWindow(hwnd):
            return True
        return not self.user.IsIconic(hwnd) and not self.user.IsWindowVisible(hwnd)

    def identity(self, hwnd):
        hwnd = int(hwnd)
        if not self.user.IsWindow(hwnd):
            raise BackgroundError("STALE_OBSERVATION", "Target window no longer exists")
        _, pid = self.base.window_pid(hwnd)
        path, started = self.base.process_identity(pid)
        if not pid or not started or not path:
            raise BackgroundError("BLOCKED_POLICY", "Cannot establish target process identity")
        rect, origin = w.RECT(), w.POINT(0, 0)
        with self.physical_pixels():
            if not self.user.GetClientRect(hwnd, c.byref(rect)) or not self.user.ClientToScreen(hwnd, c.byref(origin)):
                raise BackgroundError("STALE_OBSERVATION", "Cannot read window client geometry")
        width, height = rect.right - rect.left, rect.bottom - rect.top
        if width <= 0 or height <= 0 or width * height > 40_000_000:
            raise BackgroundError("STALE_OBSERVATION", "Window client area is unavailable")
        title = self.base.window_title(hwnd)
        return {"hwnd": hwnd, "pid": pid, "process_started": started, "exe": path,
                "title": title, "dpi": self.base.window_dpi(hwnd),
                "bounds": {"left": origin.x, "top": origin.y,
                           "right": origin.x + width, "bottom": origin.y + height}}

    def require(self, reference):
        current = self.identity(reference["hwnd"])
        if any(current.get(k) != reference.get(k) for k in ("hwnd", "pid", "process_started", "exe")):
            raise BackgroundError("STALE_OBSERVATION", "Target window identity changed")
        if self.user.IsIconic(current["hwnd"]) or not self.user.IsWindowVisible(current["hwnd"]):
            raise BackgroundError("STALE_OBSERVATION", "Target window is minimized or hidden")
        if int(self.user.GetAncestor(current["hwnd"], 2) or 0) != current["hwnd"]:
            raise BackgroundError("BLOCKED_POLICY", "Select a top-level window")
        return current

    def list_windows(self):
        windows = []

        @self.enum_type
        def visit(hwnd, _):
            if self.user.IsWindowVisible(hwnd) and not self.user.IsIconic(hwnd):
                try:
                    item = self.identity(hwnd)
                    if item["title"].strip():
                        windows.append(item)
                except BackgroundError:
                    pass
            return True

        self.user.EnumWindows(visit, 0)
        return windows

    def recipient(self, hwnd, x, y):
        """Resolve a child within the selected client area, ignoring other windows."""
        recipient = hwnd
        with self.physical_pixels():
            for _ in range(64):
                point = w.POINT(int(x), int(y))
                if recipient != hwnd:
                    self.user.MapWindowPoints(hwnd, recipient, c.byref(point), 1)
                child = self.user.ChildWindowFromPointEx(recipient, point, 7)
                if not child or child == recipient:
                    return recipient, point.x, point.y
                recipient = child
        raise BackgroundError("BLOCKED_POLICY", "Window child hierarchy exceeds the limit")

    def post(self, reference, recipient, message, flags, x, y):
        current = self.require(reference)
        old, new = reference["bounds"], current["bounds"]
        if (current["dpi"] != reference["dpi"] or
                any(old[hi] - old[lo] != new[hi] - new[lo]
                    for lo, hi in (("left", "right"), ("top", "bottom")))):
            raise BackgroundError("STALE_OBSERVATION", "Window geometry changed during input")
        hwnd = reference["hwnd"]
        if recipient != hwnd and not self.user.IsChild(hwnd, recipient):
            raise BackgroundError("STALE_OBSERVATION", "Mouse recipient was removed")
        if not self.user.IsWindowEnabled(recipient):
            raise BackgroundError("BLOCKED_POLICY", "Mouse recipient is disabled")
        point = w.POINT(int(x), int(y))
        with self.physical_pixels():
            if not self.user.ClientToScreen(hwnd, c.byref(point)):
                raise BackgroundError("STALE_OBSERVATION", "Cannot map target coordinates")
            if not self.user.PhysicalToLogicalPointForPerMonitorDPI(recipient, c.byref(point)):
                raise BackgroundError("STALE_OBSERVATION", "Cannot map recipient DPI")
        # Window messages carry coordinates in the recipient's DPI space.
        context = self.user.GetWindowDpiAwarenessContext(recipient)
        previous = self.dpi_context(context) if self.dpi_context and context else None
        try:
            if not self.user.ScreenToClient(recipient, c.byref(point)):
                raise BackgroundError("STALE_OBSERVATION", "Cannot map recipient client area")
        finally:
            if previous:
                self.dpi_context(previous)
        if not (-32768 <= point.x <= 32767 and -32768 <= point.y <= 32767):
            raise BackgroundError("INVALID_PARAMETERS", "Window message coordinates exceed range")
        packed = (point.y & 0xffff) << 16 | (point.x & 0xffff)
        if not self.user.PostMessageW(recipient, message, flags, packed):
            raise BackgroundError("DISPATCH_FAILED", f"PostMessage failed ({c.get_last_error()})")

    def target_busy(self, hwnd):
        """Only recent physical activity on the target foreground window blocks input."""
        if self.base.foreground_hwnd() != hwnd:
            return False
        class LastInput(c.Structure):
            _fields_ = [("size", w.UINT), ("time", w.DWORD)]
        info = LastInput(c.sizeof(LastInput), 0)
        self.user.GetLastInputInfo(c.byref(info))
        tick = c.WinDLL("kernel32").GetTickCount
        tick.restype = w.DWORD
        return ((int(tick()) - int(info.time)) & 0xffffffff) < 500

    def activate(self, reference):
        """Activate only the already selected, identity-checked window."""
        current = self.require(reference)
        hwnd = current["hwnd"]
        if self.user.IsIconic(hwnd):
            self.user.ShowWindowAsync(hwnd, 9)  # SW_RESTORE
        self.user.SetForegroundWindow(hwnd)
        if self.base.foreground_hwnd() == hwnd:
            return True
        # Windows may deny the first request. Attach input queues only for
        # this explicit activation, and always detach them before returning.
        foreground = self.base.foreground_hwnd()
        caller = int(self.kernel.GetCurrentThreadId())
        target_thread = int(self.user.GetWindowThreadProcessId(hwnd, None) or 0)
        foreground_thread = int(self.user.GetWindowThreadProcessId(foreground, None) or 0) if foreground else 0
        attached = []
        try:
            for thread_id in dict.fromkeys((foreground_thread, target_thread)):
                if thread_id and thread_id != caller and self.user.AttachThreadInput(caller, thread_id, True):
                    attached.append(thread_id)
            self.require(reference)
            self.user.SetForegroundWindow(hwnd)
            return self.base.foreground_hwnd() == hwnd
        finally:
            for thread_id in reversed(attached):
                self.user.AttachThreadInput(caller, thread_id, False)

    def require_foreground_point(self, reference, x, y):
        current = self.require(reference)
        hwnd = current["hwnd"]
        if self.base.foreground_hwnd() != hwnd:
            raise BackgroundError("STALE_OBSERVATION",
                                  "Selected window lost foreground. Reactivate it with cua_window_select "
                                  "and observe again; existing window authorization remains valid.")
        bounds = current["bounds"]
        point = w.POINT(bounds["left"] + int(x), bounds["top"] + int(y))
        if not (bounds["left"] <= point.x < bounds["right"] and bounds["top"] <= point.y < bounds["bottom"]):
            raise BackgroundError("STALE_OBSERVATION", "Point is outside the selected window")
        hit = self.user.WindowFromPoint(point)
        if not hit or int(self.user.GetAncestor(hit, 2) or 0) != hwnd:
            raise BackgroundError("STALE_OBSERVATION", "Another window covers the target point")
        return point.x, point.y

    def require_visual_target(self, hwnd, x, y):
        """Reject known sensitive native controls when UI Automation is unavailable."""
        recipient, _, _ = self.recipient(hwnd, x, y)
        class_name = self.base.window_class(recipient)
        title = self.base.window_title(recipient)
        if (not self.user.IsWindowEnabled(recipient)
                or re.search(r"password|passwd|credential|secret|密码|验证码|银行卡", title, re.I)
                or ("edit" in class_name.lower() and self.user.GetWindowLongW(recipient, -16) & 0x20)):
            raise BackgroundError("BLOCKED_POLICY", "Target control is sensitive or disabled")
        return recipient

    def supports_double_click(self, hwnd):
        return bool(self.user.GetClassLongW(hwnd, -26) & 0x0008)

    def capture(self, reference):
        """Print the client to a private bitmap. Called only in a disposable helper."""
        current = self.require(reference)
        bounds = current["bounds"]
        width, height = bounds["right"] - bounds["left"], bounds["bottom"] - bounds["top"]
        u, g = self.user, self.gdi
        with self.physical_pixels():
            screen_dc = u.GetDC(None)
            dc = g.CreateCompatibleDC(screen_dc) if screen_dc else None
            if not dc:
                if screen_dc:
                    u.ReleaseDC(None, screen_dc)
                raise BackgroundError("NO_DESKTOP", "Cannot create capture surface")
            bitmap = old = None
            try:
                header = BitmapInfoHeader(c.sizeof(BitmapInfoHeader), width, -height, 1, 32, 0,
                                          width * height * 4, 0, 0, 0, 0)
                bits = c.c_void_p()
                bitmap = g.CreateDIBSection(dc, c.byref(header), 0, c.byref(bits), None, 0)
                if not bitmap or not bits.value:
                    raise BackgroundError("NO_DESKTOP", "Cannot allocate capture bitmap")
                old = g.SelectObject(dc, bitmap)
                if not u.PrintWindow(current["hwnd"], dc, 3):
                    raise BackgroundError("NO_DESKTOP", "Window does not support client capture")
                from PIL import Image
                image = Image.frombytes("RGB", (width, height), c.string_at(bits, width * height * 4), "raw", "BGRX")
                after = self.require(reference)
                if after["bounds"] != bounds or after["dpi"] != current["dpi"]:
                    raise BackgroundError("STALE_OBSERVATION", "Window geometry changed during capture")
                # A flat result commonly means an unsupported accelerated surface.
                extrema = image.getextrema()
                if all(high - low < 3 for low, high in extrema):
                    raise BackgroundError("NO_DESKTOP", "Window capture is blank or unsupported")
                return image
            finally:
                if old:
                    g.SelectObject(dc, old)
                if bitmap:
                    g.DeleteObject(bitmap)
                g.DeleteDC(dc)
                u.ReleaseDC(None, screen_dc)
