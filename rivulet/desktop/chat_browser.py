"""Opt-in browser tools for ordinary chat, with explicit origin configuration."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit

from rivulet.paths import resolve_workspace_dir


def settings_path():
    return resolve_workspace_dir() / "desktop" / "chat_browser.json"


def normalize_settings(enabled=False, engine="firefox", origins=()):
    from rivulet.desktop.browser_task_runner import normalize_origins
    engine = str(engine).lower()
    if engine not in ("firefox", "chromium"):
        raise ValueError("请选择 Firefox 或 Chromium")
    clean = []
    for value in origins:
        value = str(value).strip()
        if not value:
            continue
        p = urlsplit(value)
        if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
            raise ValueError("请输入不含账号密码的 HTTP 或 HTTPS 网站地址")
        clean.append(value)
    normalized = normalize_origins(clean)
    if enabled and not normalized:
        raise ValueError("启用浏览器工具前，请填写至少一个允许的网站")
    return {"enabled": bool(enabled), "engine": engine, "origins": list(normalized)}


def load_settings(path=None):
    path = Path(path or settings_path())
    if not path.exists():
        return normalize_settings()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return normalize_settings(data.get("enabled", False), data.get("engine", "firefox"),
                                  data.get("origins", ()))
    except (ValueError, TypeError, OSError):
        return normalize_settings()


def save_settings(settings, path=None):
    clean = normalize_settings(settings.get("enabled", False), settings.get("engine", "firefox"),
                               settings.get("origins", ()))
    path = Path(path or settings_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="chat-browser-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(clean, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return clean


class ChatBrowserTools:
    """A browser session belongs to one chat request and closes with that request.

    When the shared CUA Core adapter is injected, browser tools go through the
    Core browser state machine (open → observe/find → action → verify), reusing
    the user-configured allowed origins without any CDP parameters. When the
    Core has no authorized connection/session it returns explicit guidance and
    never scans debug ports or opens a public one.
    """

    def __init__(self, settings, request_id, cancel, *, cua_adapter=None, goal=""):
        self.settings = normalize_settings(**settings)
        self.request_id = request_id
        self.cancel = cancel
        self.cua_adapter = cua_adapter
        self.goal = str(goal or "普通对话中的浏览器任务")
        self.runner = None
        self._opened = False
        self._token = ""

    def _start(self):
        from rivulet.desktop.browser_task_runner import BrowserTaskRunner
        if not self.settings["enabled"] or self.cancel.is_set():
            raise PermissionError("浏览器工具未启用或请求已停止")
        if self.runner is None:
            self.runner = BrowserTaskRunner(
                goal="普通对话中的浏览器工具", origins=tuple(self.settings["origins"]),
                task_id="chat-" + self.request_id, run_id=self.request_id,
                engine=self.settings["engine"],
                # The user explicitly configured these origins in tool settings.
                task_approval_handler=lambda info: "allow_task",
                independent_confirm_handler=lambda info: "deny:对话工具不自动批准额外操作",
            )
            try:
                prepared = self.runner.start_and_prepare()
                if not prepared.get("started"):
                    raise RuntimeError(prepared.get("reason") or "浏览器启动失败")
                approved = self.runner.authorize_task()
                if not approved.get("authorized"):
                    raise PermissionError(approved.get("reason") or "浏览器授权失败")
            except BaseException:
                self.close()
                raise

    def _core(self, name, args):
        from rivulet.kernel.task_grants import normalize_origin
        args = dict(args or {})
        if not self.settings["enabled"]:
            return {"status": "BLOCKED", "code": "BLOCKED_POLICY",
                    "error": "浏览器工具未启用，请先在对话工具设置中启用并配置允许的网站"}
        if self.cancel.is_set():
            return {"status": "CANCELLED", "code": "CANCELLED", "error": "请求已停止"}
        if name == "browser_navigate":
            url = str(args.get("url") or "")
            try:
                origin = normalize_origin(url)
            except ValueError:
                return {"status": "NOT_EXECUTED", "code": "INVALID_PARAMETERS",
                        "error": "无效的网页地址"}
            if origin not in self.settings["origins"]:
                return {"status": "BLOCKED", "code": "ORIGIN_NOT_AUTHORIZED",
                        "error": "网站不在浏览器工具允许范围，请在工具设置中配置"}
            if not self._opened:
                opened = self.cua_adapter._browser({
                    "action": "open", "url": url, "origin": origin,
                    "engine": self.settings["engine"],
                    "allowed_origins": list(self.settings["origins"]),
                    "launch": True, "goal": self.goal,
                })
                if opened.get("status") != "VERIFIED":
                    return opened
                self._opened = True
                self._token = str(opened.get("token") or "")
            result = self.cua_adapter._browser({
                "action": "navigate", "url": url, "target": url,
                "observation_token": self._token})
            self._token = str(result.get("token") or "")
            return result
        if not self._opened:
            guidance = self.cua_adapter._browser({"action": "guidance"})
            return {"status": "BLOCKED", "code": "ORIGIN_NOT_AUTHORIZED",
                    "error": "请先调用 browser_navigate 打开允许范围内的网站并授权受控浏览器会话",
                    "details": {"guidance": (guidance.get("details") or {}).get("guidance", {})}}
        if name == "browser_read":
            result = self.cua_adapter._browser({"action": "observe"})
            self._token = str(result.get("token") or "")
            return result
        op = {"browser_click": "click", "browser_fill": "fill",
              "browser_scroll": "scroll"}.get(name)
        if op is None:
            return {"status": "NOT_EXECUTED", "code": "UNSUPPORTED_ACTION",
                    "error": f"不支持的浏览器工具: {name}"}
        if not self._token:
            observed = self.cua_adapter._browser({"action": "observe"})
            if observed.get("status") != "VERIFIED":
                return observed
            self._token = str(observed.get("token") or "")
        payload = dict(args)
        payload.update({"action": op, "observation_token": self._token})
        result = self.cua_adapter._browser(payload)
        self._token = str(result.get("token") or "")
        return result

    def call(self, name, args):
        from rivulet.kernel.task_grants import normalize_origin
        if self.cancel.is_set():
            return json.dumps({"error": "请求已停止"}, ensure_ascii=False)
        if self.cua_adapter is not None and name in {"browser_navigate", "browser_read",
                                                     "browser_click", "browser_fill", "browser_scroll"}:
            # Shared Core browser state machine: same receipts and recovery as
            # desktop tasks; never auto-opens a debug port.
            result = self._core(name, args)
            result["backend"] = "shared_cua_core"
            return json.dumps(result, ensure_ascii=False, default=str)
        if name == "browser_navigate":
            try:
                origin = normalize_origin(str((args or {}).get("url", "")))
                if origin not in self.settings["origins"]:
                    return json.dumps({"error": "网站不在浏览器工具允许范围，请在工具设置中配置"}, ensure_ascii=False)
            except ValueError:
                return json.dumps({"error": "无效的网页地址"}, ensure_ascii=False)
        self._start()
        return self.runner.handle_tool(name, args)

    def register(self, registry):
        from rivulet.desktop.browser_task_runner import BROWSER_TOOL_NAMES, load_browser_tool_defs
        for name, spec in load_browser_tool_defs().items():
            if name in BROWSER_TOOL_NAMES:
                registry.register(name, spec["description"], spec["parameters"],
                                  lambda args, n=name: self.call(n, args))
        return set(BROWSER_TOOL_NAMES)

    def close(self):
        if self.cua_adapter is not None and self._opened:
            try:
                self.cua_adapter._browser({"action": "release"})
            except Exception:
                pass
            self._opened = False
            self._token = ""
        if self.runner is not None:
            self.runner.close(reason="chat_request_finished")
            self.runner = None
