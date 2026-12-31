"""Single composition root for the native desktop entry (T1).

Creates the shared CUA services once per process and injects them into the
native controller, chat service, capabilities panel and Teach panel:

* window provider (``BackgroundDesktop`` with the persistent helper),
* ``HostAuthorization`` + ``DesktopLease`` + consent UI callback,
* ``SharedCuaService`` (shared with DSH through the same state directory),
* ``BrowserSessionManager`` (controlled Playwright session factory),
* ``TeachService`` with a native model-provider interpreter,
* shared skill registry and the task-scoped ``NativeAdapter`` view.

Shared resources (provider, lease, registry) live for the process lifetime;
each task only owns its ``HostScope`` and is released by ``release_task``.
"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from rivulet.integrations.dsh_background import request_desktop_consent
from rivulet.integrations.dsh_lease import DesktopLease
from rivulet.integrations.hybrid.authorization import (
    CORE_VERSION, HostAuthorization, controlled_state_dir,
)
from rivulet.integrations.hybrid.browser_session import BrowserSessionManager
from rivulet.integrations.hybrid.contracts import HostScope
from rivulet.integrations.hybrid.service import SharedCuaService
from rivulet.integrations.hybrid.teach import ModelProviderInterpreter, TeachService


def native_control_consent(window: dict, purpose: str = "control") -> bool:
    """Honor the live desktop CUA preference for ordinary native control."""
    if purpose == "control":
        from rivulet.cua_preferences import read_cua_preferences
        from rivulet.paths import resolve_workspace_dir
        if read_cua_preferences(resolve_workspace_dir()).get("auto_approve") is True:
            return True
    return request_desktop_consent(window, purpose)

__all__ = [
    "NativeCuaComposition", "build_native_composition",
    "get_native_composition", "reset_native_composition",
    "native_model_provider", "TEACH_INTERPRET_SYSTEM_PROMPT",
]

TEACH_INTERPRET_SYSTEM_PROMPT = (
    "你是 Rivulet Teach 的示范视频理解器。输入是按时间排序的屏幕关键帧与任务目标。"
    "只输出 JSON 对象：{\"steps\": [...], \"needs_review\": true, \"reason\": \"\"}。"
    "每个 step 包含 action（click/right_click/double_click/type/scroll/key）、"
    "target（语义目标候选：name/role/text，可附 target_candidates）、"
    "params（只允许 clicks/button/keys；输入文本只写入 parameter_candidates，绝不猜测真实内容）、"
    "preconditions、postconditions、time_range（[start_s, end_s]）、"
    "evidence_frames（帧索引列表）、confidence、needs_review。"
    "绝不编造 UIA AutomationId、窗口句柄、桌面坐标或用户输入文本；不确定就标记 needs_review=true。"
)


def _parse_json_object(text: Any) -> dict:
    raw = str(text or "").strip()
    if not raw:
        return {}
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.DOTALL)
    if fence:
        raw = fence.group(1)
    else:
        start = raw.find("{")
        end = raw.rfind("}")
        if start >= 0 and end > start:
            raw = raw[start:end + 1]
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def native_model_provider(payload: dict) -> dict:
    """Interpret ordered frames with the user's configured image-capable model."""
    from rivulet.conf import build_llm, load_cfg
    from rivulet.core import LLMClient
    from rivulet.effects.egress_guard import EgressGuard

    config = build_llm(load_cfg())
    if not config.api_key and not config.inner_mode:
        raise RuntimeError("未配置可用的图像模型；请在设置中配置模型或改用手工标注")
    goal = str(payload.get("goal") or "")
    frames = list(payload.get("frames") or [])
    content: list[dict] = [{"type": "text", "text": f"任务目标：{goal or '（未填写）'}\n按时间顺序理解以下关键帧。"}]
    for frame in frames:
        if isinstance(frame, dict) and frame.get("type") == "image" and frame.get("image_url"):
            content.append({"type": "image_url", "image_url": frame["image_url"]})
    guard = EgressGuard(allow_policy_only=True)
    try:
        client = LLMClient(config, egress_guard=guard)
        response = client.chat([
            {"role": "system", "content": TEACH_INTERPRET_SYSTEM_PROMPT},
            {"role": "user", "content": content},
        ], task_id="teach-interpret", run_id="teach-interpret")
        if getattr(response, "error", ""):
            raise RuntimeError(f"模型理解失败：{response.error}")
        parsed = _parse_json_object(getattr(response, "content", ""))
        if not parsed:
            raise RuntimeError("模型未返回可解析的 JSON 步骤")
        return parsed
    finally:
        try:
            guard.close()
        except Exception:
            pass


class NativeCuaComposition:
    """Owns shared native CUA services and per-task scopes."""

    def __init__(self, *, state_dir: Optional[Any] = None,
                 consent: Optional[Callable[[dict, str], bool]] = None,
                 provider: Any = None,
                 session_factory: Optional[Callable[..., Any]] = None,
                 cdp_connector: Optional[Callable[[str], Any]] = None,
                 interpreter: Any = None,
                 teach_consent: Optional[Callable[[dict, str], bool]] = None,
                 lease: Any = None,
                 clock: Callable[[], float] = time.time):
        self.state_dir = Path(state_dir) if state_dir is not None else controlled_state_dir()
        self.clock = clock
        self.consent = consent or native_control_consent
        self.lease = lease or DesktopLease(self.state_dir / "native_lease.json", clock=clock)
        if provider is None:
            from rivulet.vision.background import BackgroundDesktop
            provider = BackgroundDesktop(persistent_helper=True)
        self.provider = provider
        authorization = HostAuthorization(
            HostScope(host="native"), state_dir=self.state_dir,
            consent=self.consent, lease=self.lease, clock=clock)
        if session_factory is None:
            try:
                from rivulet.vision.browser_adapter import ControlledBrowserSession
                session_factory = ControlledBrowserSession
            except Exception:
                session_factory = None
        self.browser_manager = BrowserSessionManager(
            state_dir=self.state_dir, session_factory=session_factory,
            cdp_connector=cdp_connector, clock=clock)
        self.teach = TeachService(
            base_dir=self.state_dir,
            interpreter=interpreter if interpreter is not None
            else ModelProviderInterpreter(native_model_provider),
            consent=teach_consent or consent or request_desktop_consent, clock=clock)
        self.service = SharedCuaService(
            provider=provider, authorization=authorization,
            browser_manager=self.browser_manager, teach=self.teach,
            lease=self.lease, consent=self.consent, state_dir=self.state_dir,
            clock=clock, owns_provider=True)
        self._adapter = None
        self._lock = threading.RLock()
        self._active_scopes: dict[str, HostScope] = {}
        self._closed = False

    # ── adapter / scope plumbing ─────────────────────────────────
    @property
    def adapter(self):
        from rivulet.desktop.native_adapter import NativeAdapter
        with self._lock:
            if self._adapter is None:
                self._adapter = NativeAdapter(service=self.service)
            return self._adapter

    def scope_for(self, conversation_id: str = "", run_id: str = "") -> HostScope:
        return HostScope(host="native", conversation_id=str(conversation_id or ""),
                         run_id=str(run_id or ""))

    def adapter_for(self, conversation_id: str = "", run_id: str = "",
                    cancel: Optional[Callable[[], bool]] = None):
        return self.adapter.with_scope(
            conversation_id=str(conversation_id or ""), run_id=str(run_id or ""),
            cancel=cancel)

    def bind_task(self, scope: HostScope,
                  cancel: Optional[Callable[[], bool]] = None) -> None:
        with self._lock:
            self._active_scopes[scope.key] = scope
        self.service.bind_cancel(scope, cancel)

    def active_scopes(self) -> list[HostScope]:
        with self._lock:
            return list(self._active_scopes.values())

    def cancel_task(self, scope: HostScope, reason: str = "user_cancel") -> dict:
        return self.service.cancel(reason=reason, scope=scope)

    def cancel_all(self, reason: str = "user_cancel") -> dict:
        cancelled = []
        for scope in self.active_scopes():
            try:
                self.service.cancel(reason=reason, scope=scope)
                cancelled.append(scope.key)
            except Exception:
                continue
        return {"cancelled": cancelled, "reason": reason}

    def pause_all(self) -> dict:
        results = {}
        for scope in self.active_scopes():
            try:
                results[scope.key] = self.service.pause(scope)
            except Exception as exc:
                results[scope.key] = {"error": str(exc)}
        return results

    def resume_all(self) -> dict:
        results = {}
        for scope in self.active_scopes():
            try:
                results[scope.key] = self.service.resume(scope)
            except Exception as exc:
                results[scope.key] = {"error": str(exc), "status": "BLOCKED"}
        return results

    def release_task(self, scope: HostScope) -> dict:
        with self._lock:
            self._active_scopes.pop(scope.key, None)
        return self.service.release_scope(scope)

    # ── introspection / lifecycle ────────────────────────────────
    def capability_summary(self) -> dict:
        info = dict(self.service.capability_summary())
        info["core_version"] = CORE_VERSION
        info["route"] = "shared_cua_core"
        return info

    def route_info(self, *, target: Optional[dict] = None,
                   action: Optional[dict] = None,
                   scope: Optional[HostScope] = None) -> dict:
        return self.service.route_info(target=target, action=action, scope=scope)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            scopes = list(self._active_scopes.values())
            self._active_scopes.clear()
        for scope in scopes:
            try:
                self.service.cancel(reason="native_close", scope=scope)
                self.service.release_scope(scope)
            except Exception:
                pass
        try:
            self.service.close()
        except Exception:
            pass


_SHARED_LOCK = threading.Lock()
_SHARED: dict[str, NativeCuaComposition] = {}


def build_native_composition(**kwargs) -> NativeCuaComposition:
    """Create a fresh composition (used by tests or isolated hosts)."""
    return NativeCuaComposition(**kwargs)


def get_native_composition(*, consent: Optional[Callable[[dict, str], bool]] = None,
                           state_dir: Optional[Any] = None,
                           **kwargs) -> NativeCuaComposition:
    """Return the process-wide native composition, creating it on first use."""
    root = str(Path(state_dir).resolve()) if state_dir is not None else str(controlled_state_dir().resolve())
    with _SHARED_LOCK:
        comp = _SHARED.get(root)
        if comp is None or comp._closed:
            if consent is not None:
                kwargs["consent"] = consent
            if state_dir is not None:
                kwargs["state_dir"] = state_dir
            comp = NativeCuaComposition(**kwargs)
            _SHARED[root] = comp
        return comp


def reset_native_composition() -> None:
    """Close and forget the shared composition (shutdown / tests)."""
    with _SHARED_LOCK:
        items = list(_SHARED.values())
        _SHARED.clear()
    for comp in items:
        try:
            comp.close()
        except Exception:
            pass
