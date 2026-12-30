"""Connect the window backend to the existing Stream executor and approval flow."""
from __future__ import annotations

import os
import threading
import time

from rivulet.effects.desktop_authority import DesktopEvidence, VisualDesktopAuthority
from rivulet.vision.background import BackgroundDesktop, BackgroundError


class BackgroundStream:
    def __init__(self, hwnd, max_edge, quality, cancelled=None):
        self.desktop = BackgroundDesktop()
        self.window = self.desktop.select_window(hwnd)
        self.max_edge, self.quality = max_edge, quality
        self.current = None
        self.last_value_target = None
        self.cancelled = cancelled
        self.lock = threading.RLock()

    def capture(self, *, seq=0, label=""):
        with self.lock:
            self.current = self.desktop.observe(self.window, max_edge=self.max_edge, quality=self.quality)
            self.current.frame.seq = seq
            self.current.frame.label = label
            return self.current.frame

    def execute(self, cmd, mapper):
        if cmd.name == "wait":
            end = time.monotonic() + max(0, min(30, float(cmd.args.get("seconds", 0))))
            while time.monotonic() < end:
                if self.cancelled and self.cancelled():
                    return {"ok": False, "action": cmd.name, "gui": False, "detail": "任务已取消"}
                time.sleep(min(0.05, max(0, end - time.monotonic())))
            return {"ok": True, "action": cmd.name, "name": cmd.name, "gui": False, "detail": ""}
        if cmd.name in {"say", "done", "screenshot"}:
            return {"ok": True, "action": cmd.name, "name": cmd.name, "gui": False, "detail": ""}
        with self.lock:
            if self.current is None:
                return {"ok": False, "action": cmd.name, "gui": False, "detail": "需要先观察目标窗口"}
            args = dict(cmd.args)
            if mapper.space == "norm1000":
                for key in ("x", "x1", "x2"):
                    if key in args:
                        args[key] = args[key] * self.current.frame.width / 1000
                for key in ("y", "y1", "y2"):
                    if key in args:
                        args[key] = args[key] * self.current.frame.height / 1000
            if cmd.name == "type":
                focused = [e for e in self.current.elements if e.get("focused") and
                           "value" in e.get("patterns", []) and not e.get("sensitive")]
                if not focused and self.last_value_target:
                    focused = [e for e in self.current.elements if all(
                        e.get(k) == self.last_value_target.get(k)
                        for k in ("id", "name", "role", "automation_id", "bounds"))
                        and "value" in e.get("patterns", []) and not e.get("sensitive")]
                if len(focused) == 1:
                    args["element_id"] = focused[0]["id"]
            if cmd.name == "click":
                try:
                    point = self.desktop._point(self.current.frame, args.get("x"), args.get("y"))
                    candidates = [e for e in self.current.elements if "value" in e.get("patterns", [])
                                  and not e.get("sensitive") and self.desktop._contains(e.get("bounds", {}), point)]
                    self.last_value_target = candidates[0] if len(candidates) == 1 else None
                except BackgroundError:
                    self.last_value_target = None
            result = self.desktop.dispatch(self.window, cmd.name, args, observation=self.current,
                                           cancelled=self.cancelled)
        return {"ok": bool(result.get("dispatched")), "action": cmd.name, "name": cmd.name,
                "gui": bool(result.get("dispatched")), "dispatched": bool(result.get("dispatched")),
                "status": result["status"], "route": result["route"],
                "detail": result.get("error") or "窗口消息已投递，等待观察结果"}


class WindowDesktopAuthority(VisualDesktopAuthority):
    """Keep task approval scoped to the selected window and its process generation."""
    def __init__(self, background):
        super().__init__()
        self.background = background

    def _window(self):
        return self.background.desktop.api.require(self.background.window)

    def task_evidence(self, task_id, run_id):
        if not task_id or not run_id:
            return None
        try:
            window = self._window()
        except BackgroundError:
            return None
        identity = (window["pid"], window["exe"], window["process_started"], window["hwnd"])
        return DesktopEvidence(str(task_id), str(run_id), identity, "", window["title"], None, True)

    def inspect_session(self, cmd, mapper, task_id, run_id, *, diagnostics=None):
        base = super().inspect_session(cmd, mapper, task_id, run_id, diagnostics=diagnostics)
        if base is None:
            return None
        evidence = self.task_evidence(task_id, run_id)
        if evidence is None:
            if diagnostics is not None:
                diagnostics.append("目标窗口已失效")
            return None
        return DesktopEvidence(evidence.task_id, evidence.run_id, evidence.window, "",
                               evidence.public_app, base.snapshot, True)

    def public_scope(self, evidence):
        pid, exe, created, hwnd = evidence.window
        return {"backend": "window", "mode": "session", "app_identity": os.path.basename(exe),
                "resources": [f"窗口 {evidence.public_app}"], "target_hwnd": hwnd,
                "process_id": pid, "process_path": exe, "process_created_at": created,
                "actions": ["后台窗口操作"], "duration_label": "当前任务"}

    def verify(self, grant, evidence, cmd, mapper):
        fresh = self.inspect_session(cmd, mapper, evidence.task_id, evidence.run_id)
        return bool(grant and fresh and fresh.window == evidence.window and
                    self.task_grant(evidence.task_id, evidence.run_id) == grant)
