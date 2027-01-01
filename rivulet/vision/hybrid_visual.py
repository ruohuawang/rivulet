"""Change hints and screenshot scheduling for Hybrid Visual.

Signals are hints only. Pixel observations remain the grounding source. The
caller owns authorization, masking, capture and the lifetime of each watch.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass


def structure_digest(elements):
    """Compare relevant UI state without retaining text in the scheduler."""
    keys = ("id", "role", "name", "bounds", "focused", "enabled", "sensitive", "restricted")
    rows = [{k: e.get(k) for k in keys} for e in elements if isinstance(e, dict)]
    return hashlib.sha256(json.dumps(rows, sort_keys=True, default=str).encode()).hexdigest()


@dataclass(frozen=True)
class VisualTiming:
    poll_s: float = 0.20
    quiet_s: float = 0.20
    timeout_s: float = 1.5
    pixel_threshold: float = 0.01


class VisualScheduler:
    """Coalesce events and sample pixels until a bounded quiet period.

    A missing event source still permits periodic pixel checks. A timeout
    returns the latest real observation, never a fabricated stable frame.
    """
    def __init__(self, timing=None, *, clock=time.monotonic, sleep=time.sleep):
        self.timing = timing or VisualTiming()
        self.clock, self.sleep = clock, sleep

    def settle(self, capture, difference, *, baseline=None, events=None, cancelled=None):
        start = self.clock()
        stable_since = start
        previous = baseline
        latest = baseline
        last_structure = structure_digest(getattr(baseline, "elements", [])) if baseline else None
        sequence = events.sequence if events is not None else 0
        hints = set()
        while True:
            if cancelled and cancelled():
                from rivulet.vision.background_win32 import BackgroundError
                raise BackgroundError("CANCELLED", "Operation cancelled")
            latest = capture()
            now = self.clock()
            current_sequence = events.sequence if events is not None else sequence
            if current_sequence != sequence:
                sequence = current_sequence
                stable_since = now
                hints.add("accessibility_event")
            if previous is None:
                stable_since = now
            digest = structure_digest(getattr(latest, "elements", []))
            if last_structure is not None and digest != last_structure:
                stable_since = now
                hints.add("structure_diff")
            if previous is not None and difference(previous, latest) > self.timing.pixel_threshold:
                stable_since = now
                hints.add("pixel_diff")
            previous, last_structure = latest, digest
            elapsed = self.clock() - start
            if self.clock() - stable_since >= self.timing.quiet_s:
                return latest, {"stable": True, "hints": sorted(hints), "elapsed_s": round(elapsed, 3)}
            if elapsed >= self.timing.timeout_s:
                return latest, {"stable": False, "hints": sorted(hints), "elapsed_s": round(elapsed, 3)}
            self.sleep(min(self.timing.poll_s, max(0, self.timing.timeout_s - elapsed)))

    def wait_for_change(self, capture, difference, baseline, *, events=None,
                        timeout_s=5.0, threshold=0.01, cancelled=None):
        """Capture on a hint or periodically to cover unreported pixel changes."""
        deadline = self.clock() + max(0, timeout_s)
        next_probe = self.clock()
        last_capture = float("-inf")
        sequence = events.sequence if events is not None else None
        latest, diff = None, 0.0
        while self.clock() < deadline:
            if cancelled and cancelled():
                from rivulet.vision.background_win32 import BackgroundError
                raise BackgroundError("CANCELLED", "Operation cancelled")
            now = self.clock()
            current = events.sequence if events is not None else sequence
            event_due = current != sequence and now - last_capture >= min(0.15, self.timing.poll_s)
            if now >= next_probe or event_due:
                sequence = current
                latest = capture()
                last_capture = self.clock()
                diff = difference(baseline, latest)
                if diff > 0 and diff >= threshold:
                    return latest, diff
                next_probe = self.clock() + self.timing.poll_s
            else:
                self.sleep(min(0.05, max(0, deadline - now), max(0, next_probe - now)))
        return latest, diff


class WindowsAccessibilityEvents:
    """Observe WinEvent accessibility notifications for one authorized window.

    Windows exposes these MSAA/WinEvent notifications to many UIA providers.
    Missing or unavailable notifications are covered by pixel polling.
    """
    def __init__(self, hwnd, pid):
        self.hwnd, self.pid = int(hwnd), int(pid)
        self.sequence = 0
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        import os
        if os.name != "nt" or self._thread is not None:
            return self
        self._thread = threading.Thread(target=self._run, name="rivulet-uia-events", daemon=True)
        self._thread.start()
        return self

    def _run(self):
        import ctypes
        from ctypes import wintypes
        user = ctypes.WinDLL("user32", use_last_error=True)
        callback_type = ctypes.WINFUNCTYPE(None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND,
                                         wintypes.LONG, wintypes.LONG, wintypes.DWORD, wintypes.DWORD)
        user.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user.GetAncestor.restype = wintypes.HWND
        user.SetWinEventHook.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE,
            callback_type, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD]
        user.SetWinEventHook.restype = wintypes.HANDLE
        user.UnhookWinEvent.argtypes = [wintypes.HANDLE]

        @callback_type
        def callback(hook, event, hwnd, obj, child, thread, stamp):
            if hwnd and (int(hwnd) == self.hwnd or int(user.GetAncestor(hwnd, 2) or 0) == self.hwnd):
                self.sequence += 1

        # Focus, selection, show/hide, reorder, state, name and value changes.
        hooks = []
        try:
            for first, last in ((0x8002, 0x8005), (0x8006, 0x8006),
                                (0x800A, 0x800A), (0x800C, 0x800E)):
                hook = user.SetWinEventHook(first, last, None, callback, self.pid, 0, 0)
                if hook:
                    hooks.append(hook)
            msg = wintypes.MSG()
            while not self._stop.is_set():
                while user.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    user.TranslateMessage(ctypes.byref(msg))
                    user.DispatchMessageW(ctypes.byref(msg))
                self._stop.wait(0.05)
        finally:
            for hook in hooks:
                user.UnhookWinEvent(hook)

    def close(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1)


class PollingAccessibilityEvents:
    """Adapt a scoped platform snapshot to the same change sequence interface."""
    def __init__(self, probe, *, interval=0.25, clock=time.monotonic):
        self.probe, self.interval, self.clock = probe, interval, clock
        self._sequence, self._digest, self._last = 0, None, float("-inf")

    @property
    def sequence(self):
        now = self.clock()
        if now - self._last >= self.interval:
            self._last = now
            try:
                value = self.probe()
                digest = structure_digest(value) if value is not None else None
            except Exception:
                digest = None
            if digest is not None and self._digest is not None and digest != self._digest:
                self._sequence += 1
            self._digest = digest
        return self._sequence


def platform_accessibility_probe(window, platform=None):
    """Build an optional read-only AX/AT-SPI probe for an explicitly bound window.

    Missing libraries, permissions or ambiguous window names return None. No
    application is launched and no permission request is made.
    """
    import sys
    platform = platform or sys.platform
    pid, title = window.get("pid"), str(window.get("title") or "")
    if not pid or not title:
        return None
    if platform == "darwin":
        def mac_probe():
            from ApplicationServices import AXUIElementCreateApplication, AXUIElementCopyAttributeValue
            app = AXUIElementCreateApplication(int(pid))
            def attr(el, name):
                error, value = AXUIElementCopyAttributeValue(el, name, None)
                return value if error == 0 else None
            windows = [w for w in (attr(app, "AXWindows") or []) if attr(w, "AXTitle") == title]
            if len(windows) != 1:
                return None
            rows, queue = [], [windows[0]]
            while queue and len(rows) < 200:
                el = queue.pop(0)
                rows.append({"role": attr(el, "AXRole"), "name": attr(el, "AXTitle"),
                             "enabled": attr(el, "AXEnabled"), "focused": attr(el, "AXFocused")})
                queue.extend((attr(el, "AXChildren") or [])[:200])
            return rows
        return mac_probe
    if platform.startswith("linux"):
        def linux_probe():
            import pyatspi
            desktop = pyatspi.Registry.getDesktop(0)
            apps = [a for a in desktop if getattr(a, "get_process_id", lambda: None)() == int(pid)]
            windows = [w for a in apps for w in a if w.name == title]
            if len(windows) != 1:
                return None
            rows, queue = [], [windows[0]]
            while queue and len(rows) < 200:
                el = queue.pop(0)
                states = el.getState()
                rows.append({"role": el.getRoleName(), "name": el.name,
                             "enabled": states.contains(pyatspi.STATE_ENABLED),
                             "focused": states.contains(pyatspi.STATE_FOCUSED)})
                queue.extend(list(el)[:200])
            return rows
        return linux_probe
    return None


def accessibility_events(window, platform=None):
    """Select an available platform hint source, or return None for pixel-only mode."""
    import sys
    platform = platform or sys.platform
    if platform == "win32" and window.get("hwnd") and window.get("pid"):
        return WindowsAccessibilityEvents(window["hwnd"], window["pid"]).start()
    probe = platform_accessibility_probe(window, platform)
    return PollingAccessibilityEvents(probe) if probe is not None else None


class DomChangeSignal:
    """Optional observer for an already authorized Playwright page.

    It never opens a browser, connects to CDP or dispatches input.
    """
    _SCRIPT = """origin => {
      if (location.origin !== origin) throw new Error('Origin changed');
      if (!window.__rivuletHybridVisual) {
        const state = { count: 0, documentId: Math.random().toString(36).slice(2) };
        state.observer = new MutationObserver(records => { state.count += records.length; });
        state.observer.observe(document, {subtree:true, childList:true, attributes:true, characterData:true});
        window.__rivuletHybridVisual = state;
      }
      const s = window.__rivuletHybridVisual;
      return { count: s.count, documentId: s.documentId };
    }"""

    def __init__(self, page, origin):
        self.page = page
        self.origin = origin
        self.sequence = 0
        self._previous = None
        self.changed = False

    def poll(self):
        state = self.page.evaluate(self._SCRIPT, self.origin)
        current = (state["documentId"], int(state["count"]))
        self.changed = self._previous is not None and current != self._previous
        if self.changed:
            self.sequence += 1
        self._previous = current
        return self.sequence

    def close(self):
        self.page.evaluate("""origin => { if (location.origin !== origin) return;
          const s = window.__rivuletHybridVisual;
          if (s) { s.observer.disconnect(); delete window.__rivuletHybridVisual; } }""", self.origin)
