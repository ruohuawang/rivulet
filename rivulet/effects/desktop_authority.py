"""Short-lived desktop grants backed by Windows window and control evidence.

Only the executor creates grants. Coordinates and model descriptions never
establish a target identity.
"""
from __future__ import annotations

import re
import os
import threading
import time
import uuid
from dataclasses import dataclass

from rivulet.vision.desktop_actions import (
    DesktopActionReader, _normalize_kind, _SENSITIVE_RE, _command_text,
)

_EXTRA_LINK_RISK = re.compile(
    r"(?i)download|upload|subscribe|sign.?in|log.?in|register|authorize|"
    r"下载|上传|订阅|登录|注册|授权"
)


@dataclass(frozen=True)
class DesktopEvidence:
    task_id: str
    run_id: str
    window: tuple
    control: str
    public_app: str
    snapshot: object
    session: bool = False


@dataclass(frozen=True)
class DesktopGrant:
    id: str
    task_id: str
    run_id: str
    app: str
    expires: float


class DesktopAuthority:
    """An explicit task grant covers ordinary desktop actions across windows."""

    def __init__(self, verifier=None, *, clock=time.time, ttl_s=None):
        self.verifier = verifier or DesktopActionReader()
        self.clock = clock
        self.ttl_s = None if ttl_s is None else max(1.0, float(ttl_s))
        self._lock = threading.RLock()
        self._grants = {}
        self._revoked = set()
        self._run_input = {}

    def task_evidence(self, task_id, run_id):
        """Consent describes the task scope, independent of the first control.

        Window identity is optional and used only to restore focus after consent.
        Each actual dispatch still requires fresh desktop evidence.
        """
        if not task_id or not run_id:
            return None
        window = ()
        try:
            api = self.verifier.provider.win32
            hwnd = api.foreground_hwnd() if api else 0
            _, pid = api.window_pid(hwnd) if hwnd else (0, 0)
            exe, created = api.process_identity(pid) if pid else ('', 0)
            if hwnd and pid and exe and created:
                window = (pid, exe, created, hwnd)
        except Exception:
            pass
        return DesktopEvidence(str(task_id), str(run_id), window, '', 'Windows 桌面', None, True)

    def task_grant(self, task_id, run_id):
        with self._lock:
            return next((g for g in self._grants.values()
                         if g.task_id == str(task_id) and g.run_id == str(run_id)
                         and (not g.expires or self.clock() < g.expires)), None)

    def inspect_session(self, cmd, mapper, task_id, run_id, *, diagnostics=None):
        """Inspect a Windows desktop action for an explicitly approved session.

        Win32 establishes window/process identity even when a visual control has
        no UIA identifier. Unknown controls are covered only by the user's
        explicit cross-window desktop grant. Known sensitive actions are blocked.
        """
        def reject(reason):
            if diagnostics is not None:
                diagnostics.append(reason)
            return None

        kind = _normalize_kind(cmd)
        if kind == "open_url" and task_id and run_id:
            url = str((getattr(cmd, "args", {}) or {}).get("url", ""))
            return DesktopEvidence(str(task_id), str(run_id), (), "", "默认浏览器",
                                   ("open_url", url), True)
        if not task_id or not run_id or kind not in {"click", "type", "key", "move", "scroll"}:
            return reject('动作类型不受支持或缺少任务身份')
        args = getattr(cmd, "args", {}) or {}
        if _SENSITIVE_RE.search(_command_text(cmd)):
            return reject('动作包含敏感操作信息')
        if kind == "click" and (str(args.get("button") or "left").lower() != "left"
                                or int(args.get("clicks") or 1) != 1):
            return reject('当前授权仅支持普通单击')
        if kind == "type" and any(ord(c) < 32 for c in str(args.get("text") or "")):
            return reject('输入包含控制字符')
        if kind == "key" and str(args.get("keys") or "").lower().strip() not in {
                "enter", "tab", "esc", "escape", "up", "down", "left", "right",
                "home", "end", "pageup", "pagedown", "ctrl+l", "ctrl+tab", "alt+tab", "win",
                "ctrl+a", "ctrl+c", "ctrl+v", "space", "backspace", "f5", "win+r"}:
            return reject('按键组合不在允许范围内')
        try:
            provider = self.verifier.provider
            api = provider.win32
            if api is None:
                return reject('Windows 窗口身份服务不可用')

            def window_identity(hwnd):
                if not hwnd or not api.is_window(hwnd):
                    return reject('目标窗口身份不可用')
                _, pid = api.window_pid(hwnd)
                exe, created = api.process_identity(pid)
                if not pid or not exe or not created:
                    return reject('目标进程身份不可用')
                if os.path.basename(exe).lower() in {"consent.exe", "winlogon.exe", "logonui.exe"}:
                    return reject('系统安全窗口不可操作')
                return (pid, exe, created, int(hwnd))

            foreground = window_identity(api.foreground_hwnd())
            if not foreground:
                return reject('无法核验当前前台窗口')
            # The Windows Run dialog accepts arbitrary commands. Only a cleared
            # field followed by a plain browser name may be submitted here.
            run_dialog = (os.path.basename(foreground[1]).lower() == 'explorer.exe'
                          and hasattr(api, 'window_title')
                          and api.window_title(foreground[3]).strip().lower() in {'run', '运行'})
            if run_dialog:
                with self._lock:
                    state = self._run_input.get((str(task_id), str(run_id)))
                keys = str(args.get('keys') or '').lower().strip()
                if kind == 'key' and keys == 'ctrl+a':
                    pass
                elif kind == 'type' and state == (foreground, 'selected'):
                    if not re.fullmatch(r'(?i)(firefox|chrome|msedge|brave|opera)(\.exe)?',
                                        str(args.get('text') or '').strip()):
                        return reject('运行窗口不接受此输入')
                elif kind == 'key' and keys == 'enter' and state == (foreground, 'typed'):
                    pass
                else:
                    return reject('运行窗口操作未通过核验')
            if kind == "key" and str(args.get("keys") or "").lower().strip() == "ctrl+l":
                if os.path.basename(foreground[1]).lower() not in {
                        "firefox.exe", "chrome.exe", "msedge.exe", "brave.exe",
                        "opera.exe", "vivaldi.exe"}:
                    return reject('请先打开浏览器，再定位地址栏')
            coords = self.verifier.physical_coords(cmd, mapper)
            if kind in {"click", "move", "scroll"} and coords is not None:
                hwnd = api.window_from_point(*coords)
                target = window_identity(api.ancestor_root(hwnd) or hwnd) if hwnd else None
                ctx = provider.context_at(*coords)
            else:
                target = foreground
                ctx = provider.focused_control() if kind in {"type", "key"} else provider.foreground_context()
            if not target:
                return reject('无法核验目标窗口')
            if ctx.sensitive or ctx.is_password or _SENSITIVE_RE.search(ctx.control_name or ""):
                return reject('目标控件包含敏感操作')
            if kind == "click" and _EXTRA_LINK_RISK.search(ctx.control_name or ""):
                return reject('目标链接需要单独确认')
            if (kind == "type" or (kind == "key" and str(args.get("keys") or "").lower().strip()
                                   not in {"alt+tab", "win"})) and os.path.basename(target[1]).lower() in {
                    "cmd.exe", "powershell.exe", "pwsh.exe", "windowsterminal.exe",
                    "wt.exe", "conhost.exe"}:
                return reject('终端输入已被拦截')
            # Bind this particular dispatch to the observed target and focus.
            # A session grant may span windows, but each dispatch is rechecked.
            control = (ctx.target_control_identity, ctx.focus_control_identity,
                       ctx.control_name, ctx.control_type)
            snapshot = (foreground, target, control)
            return DesktopEvidence(str(task_id), str(run_id), target, repr(control),
                                   os.path.basename(target[1]), snapshot, True)
        except Exception:
            return reject('Windows 窗口或控件信息读取失败')

    def record_dispatch(self, evidence, cmd, succeeded):
        """Track the narrow Run-dialog browser launch sequence per task."""
        key = (evidence.task_id, evidence.run_id)
        with self._lock:
            self._run_input.pop(key, None)
            if not succeeded or _normalize_kind(cmd) == "open_url":
                return
            foreground = evidence.snapshot[0]
            if os.path.basename(foreground[1]).lower() != 'explorer.exe':
                return
            args = getattr(cmd, 'args', {}) or {}
            kind = _normalize_kind(cmd)
            if kind == 'key' and str(args.get('keys', '')).lower().strip() == 'ctrl+a':
                self._run_input[key] = (foreground, 'selected')
            elif kind == 'type':
                self._run_input[key] = (foreground, 'typed')

    def public_scope(self, evidence):
        scope = {"backend": "desktop", "mode": "session", "app_identity": "Windows 桌面",
                 "resources": ["当前 Windows 桌面，包含跨窗口操作"],
                 "actions": ["普通点击", "文本输入", "导航按键", "滚动", "移动", "打开指定网页"],
                 "duration_label": "当前任务"}
        if evidence.window:
            pid, exe, created, hwnd = evidence.window
            scope.update(window_handle=hwnd, process_id=pid, process_path=exe,
                         process_created_at=created, initial_app=os.path.basename(exe))
        return scope

    def authorize(self, evidence, request_id):
        if not evidence or not evidence.session or evidence.snapshot is not None or not request_id:
            return None
        grant = DesktopGrant("desktop-" + uuid.uuid4().hex, evidence.task_id,
                             evidence.run_id, "Windows 桌面",
                             self.clock() + self.ttl_s if self.ttl_s is not None else 0)
        with self._lock:
            if (evidence.task_id, evidence.run_id) in self._revoked:
                return None
            self._grants[grant.id] = grant
        return grant

    def verify(self, grant, evidence, cmd, mapper):
        if not grant or not evidence:
            return False
        fresh = self.inspect_session(cmd, mapper, evidence.task_id, evidence.run_id)
        return bool(fresh and fresh.snapshot == evidence.snapshot
                    and self.task_grant(evidence.task_id, evidence.run_id) == grant)

    def revoke(self, grant_id):
        with self._lock:
            grant = self._grants.pop(str(grant_id), None)
            if grant is None:
                return False
            self._revoked.add((grant.task_id, grant.run_id))
            return True

    def is_task_revoked(self, task_id, run_id):
        with self._lock:
            return (str(task_id), str(run_id)) in self._revoked

    def deny_task(self, task_id, run_id):
        with self._lock:
            self._revoked.add((str(task_id), str(run_id)))

    def finish(self, task_id):
        with self._lock:
            self._run_input = {k: v for k, v in self._run_input.items() if k[0] != task_id}
            self._grants = {k: g for k, g in self._grants.items() if g.task_id != task_id}
            self._revoked = {key for key in self._revoked if key[0] != task_id}

    def list_for(self, task_id):
        with self._lock:
            return [{"grant_id": g.id, "task_id": g.task_id, "app_identity": g.app,
                     "mode": "session",
                     "expires_at": g.expires, "status": "active"}
                    for g in self._grants.values()
                    if g.task_id == task_id and (not g.expires or self.clock() < g.expires)]

    def list_active(self):
        with self._lock:
            return [item for tid in {g.task_id for g in self._grants.values()}
                    for item in self.list_for(tid)]


def restore_approved_window(scope):
    """Return focus after the approval dialog, only to the verified window.

    Do not take focus from a different application selected by the user.
    """
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        from rivulet.vision.uia_context import Win32Api
        api = Win32Api()
        hwnd = int(scope["window_handle"])
        pid = int(scope["process_id"])
        if not api.is_window(hwnd) or api.window_pid(hwnd)[1] != pid:
            return False
        if api.process_identity(pid) != (scope["process_path"], scope["process_created_at"]):
            return False
        foreground = api.foreground_hwnd()
        if foreground == hwnd:
            return True
        if not foreground or api.window_pid(foreground)[1] != os.getpid():
            return False
        set_foreground = api.user32.SetForegroundWindow
        set_foreground.argtypes = [wintypes.HWND]
        set_foreground.restype = wintypes.BOOL
        return bool(set_foreground(hwnd)) and api.foreground_hwnd() == hwnd
    except Exception:
        return False

class VisualDesktopAuthority(DesktopAuthority):
    """Task consent for screenshot-driven input, independent of UI Automation.

    The model locates controls in the latest screenshot. Windows accessibility
    trees and focus identities can change when an approval window closes, even
    when the visual target remains unchanged.
    """

    def task_evidence(self, task_id, run_id):
        if not task_id or not run_id:
            return None
        return DesktopEvidence(str(task_id), str(run_id), (), "", "Windows 桌面", None, True)

    def inspect_session(self, cmd, mapper, task_id, run_id, *, diagnostics=None):
        def reject(reason):
            if diagnostics is not None:
                diagnostics.append(reason)
            return None

        kind = _normalize_kind(cmd)
        if not task_id or not run_id or kind not in {"click", "move", "drag", "scroll", "type", "key"}:
            return reject("动作类型不受支持或缺少任务身份")
        args = getattr(cmd, "args", {}) or {}
        if _SENSITIVE_RE.search(_command_text(cmd)):
            return reject("动作包含敏感操作信息")
        if kind == "type" and any(ord(c) < 32 for c in str(args.get("text") or "")):
            return reject("输入包含控制字符")
        if kind == "key" and str(args.get("keys") or "").lower().strip() not in {
                "enter", "tab", "esc", "escape", "up", "down", "left", "right",
                "home", "end", "pageup", "pagedown", "ctrl+l", "ctrl+tab",
                "alt+tab", "win", "ctrl+a", "ctrl+c", "ctrl+v", "space",
                "backspace", "f5"}:
            return reject("按键组合不在允许范围内")
        snapshot = (kind,)
        return DesktopEvidence(str(task_id), str(run_id), (), "", "Windows 桌面", snapshot, True)

    def verify(self, grant, evidence, cmd, mapper):
        if not grant or not evidence:
            return False
        fresh = self.inspect_session(cmd, mapper, evidence.task_id, evidence.run_id)
        return bool(fresh and self.task_grant(evidence.task_id, evidence.run_id) == grant)

    def record_dispatch(self, evidence, cmd, succeeded):
        # Visual actions do not depend on Windows control identities.
        return None
