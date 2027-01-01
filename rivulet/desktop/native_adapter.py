"""Native host adapter to the shared CUA Core (P0 dual-entry consistency).

Qt-free: the native conversation tool registration and task controller pass
host context (task/run/conversation ID, cancel signal, model capabilities,
authorization scope) into this adapter and receive the same unified receipts
as the DSH plugin. Routing, observation, dispatch, permission, recovery, Teach
and skill logic live ONLY in ``rivulet.integrations.hybrid``.
"""
from __future__ import annotations

import threading
from typing import Any, Callable, Optional

from rivulet.integrations.dsh_background import request_desktop_consent
from rivulet.integrations.dsh_lease import DesktopLease
from rivulet.integrations.hybrid.authorization import (
    CORE_VERSION, HostAuthorization, controlled_state_dir,
)
from rivulet.integrations.hybrid.contracts import (
    HostScope, ObservationRequest, UnifiedReceipt, CoreError,
)
from rivulet.integrations.hybrid.service import SharedCuaService

__all__ = ["NativeAdapter", "TOOL_TO_CORE", "NATIVE_TOOL_DEFS", "register_native_cua_tools"]

# Explicit tool -> Core method mapping for the delivery documentation.
TOOL_TO_CORE: dict[str, str] = {
    "cua_windows": "BackgroundDesktop.list_windows",
    "cua_window_select": "SharedCuaService.select",
    "cua_observe": "SharedCuaService.observe",
    "cua_find": "SharedCuaService.find",
    "cua_action": "SharedCuaService.action",
    "cua_batch": "SharedCuaService.batch",
    "cua_verify": "SharedCuaService.verify",
    "cua_wait": "SharedCuaService.wait",
    "cua_pause": "SharedCuaService.pause",
    "cua_resume": "SharedCuaService.resume",
    "cua_cancel": "SharedCuaService.cancel",
    "cua_route": "SharedCuaService.route_info",
    "cua_teach_start": "TeachService.start",
    "cua_teach_pause": "TeachService.pause",
    "cua_teach_resume": "TeachService.resume",
    "cua_teach_stop": "TeachService.stop",
    "cua_teach_cancel": "TeachService.cancel",
    "cua_teach_import_video": "TeachService.import_video",
    "cua_teach_get_frames": "TeachService.get_frames",
    "cua_teach_annotate": "TeachService.annotate",
    "cua_teach_interpret": "TeachService.interpret_trajectory",
    "cua_teach_extract": "TeachService.extract",
    "cua_teach_edit": "TeachService.edit",
    "cua_teach_register": "TeachService.register",
    "cua_teach_history": "TeachService.history",
    "cua_skill_list": "SkillRegistry.list",
    "cua_skill_get": "SkillRegistry.get",
    "cua_skill_update": "SkillRegistry.edit",
    "cua_skill_disable": "SkillRegistry.disable",
    "cua_skill_delete": "SkillRegistry.delete",
    "cua_skill_export": "SkillRegistry.export",
    "cua_skill_import": "SkillRegistry.import_document",
    "cua_skill_run": "SkillExecutor.run",
    "cua_skill_pause": "SkillExecutor.run(pause)",
    "cua_skill_resume": "SkillExecutor.run(re-resolve)",
    "cua_skill_cancel": "SkillExecutor.run(cancel)",
}

_OBJ = {"type": "object", "additionalProperties": True}
NATIVE_TOOL_DEFS: dict[str, dict] = {
    "cua_windows": {"description": "列出当前可操作的顶层窗口（标题与进程信息），不读取窗口内容。",
                    "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
    "cua_window_select": {"description": "选择并授权桌面窗口。需要真实可见点击时设置 activate=true 激活窗口。",
                          "parameters": {"type": "object", "properties": {"hwnd": {"type": "integer"}, "activate": {"type": "boolean"}},
                                         "required": ["hwnd"], "additionalProperties": False}},
    "cua_observe": {"description": "默认获取已授权窗口的完整截图供视觉定位。region 获取局部图像，semantic 仅在需要辅助诊断时读取控件。",
                    "parameters": {"type": "object", "properties": {
                        "mode": {"type": "string", "enum": ["semantic", "region", "full"]},
                        "include_image": {"type": "boolean"}, "screenshot": {"type": "boolean"},
                        "visual_localization": {"type": "boolean"}, "region": {"type": "object"},
                        "semantic_target": {"type": "object"}}, "additionalProperties": False}},
    "cua_find": {"description": "按语义目标查找当前窗口元素，返回是否唯一。",
                 "parameters": {"type": "object", "properties": {"semantic_target": {"type": "object"}},
                                "required": ["semantic_target"], "additionalProperties": False}},
    "cua_action": {"description": "按最新截图的像素坐标 x、y 点击已激活窗口。聚焦后可用 type/key 和 value。默认使用最新图像令牌并返回新截图。",
                   "parameters": {"type": "object", "properties": {
                       "action": {"type": "string"}, "observation_token": {"type": "string"},
                       "x": {"type": "number"}, "y": {"type": "number"},
                       "value": {"type": "string"}, "replace": {"type": "boolean"},
                       "expectation": {"type": "object"}, "include_image": {"type": "boolean"},
                       "verifier": {"type": "string"}}, "required": ["action"], "additionalProperties": True}},
    "cua_batch": {"description": "执行 1–5 个独立 grounded 且可核验的语义动作。",
                  "parameters": {"type": "object", "properties": {"steps": {"type": "array", "maxItems": 5}},
                                 "required": ["steps"], "additionalProperties": False}},
    "cua_verify": {"description": "用可信后置条件核验状态并解决 UNKNOWN 回执。",
                   "parameters": {"type": "object", "properties": {
                       "expectation": {"type": "object"}, "previous_action_id": {"type": "string"},
                       "verifier": {"type": "string"}}, "additionalProperties": False}},
    "cua_wait": {"description": "显式采集同范围视觉基线并等待变化。",
                 "parameters": {"type": "object", "properties": {
                     "timeout_s": {"type": "number"}, "threshold": {"type": "number"},
                     "region": {"type": "object"}}, "additionalProperties": False}},
    "cua_pause": {"description": "暂停桌面 lease，停止后续派发。", "parameters": _OBJ},
    "cua_resume": {"description": "重新确认窗口身份与授权后恢复。", "parameters": _OBJ},
    "cua_cancel": {"description": "取消当前任务并停止后续派发。", "parameters": _OBJ},
    "cua_route": {"description": "查看当前能力、路由与 reason code，不派发输入。", "parameters": _OBJ},
    "cua_teach_start": {"description": "开始授权窗口的示范录制。", "parameters": _OBJ},
    "cua_teach_pause": {"description": "暂停录制。", "parameters": _OBJ},
    "cua_teach_resume": {"description": "继续录制。", "parameters": _OBJ},
    "cua_teach_stop": {"description": "结束并保存示范清单。", "parameters": _OBJ},
    "cua_teach_cancel": {"description": "取消录制并清理临时数据。", "parameters": _OBJ},
    "cua_teach_import_video": {"description": "导入用户选择的本地示范视频。", "parameters": _OBJ},
    "cua_teach_get_frames": {"description": "按时间顺序获取关键帧组。", "parameters": _OBJ},
    "cua_teach_annotate": {"description": "人工标注视频推断步骤。", "parameters": _OBJ},
    "cua_teach_interpret": {"description": "经用户确认后分批把视频关键帧交给已配置模型理解，返回待复核草稿步骤（不编造控件 ID、输入文本或坐标）。", "parameters": _OBJ},
    "cua_teach_extract": {"description": "从轨迹提取参数化技能草稿。", "parameters": _OBJ},
    "cua_teach_edit": {"description": "编辑技能草稿。", "parameters": _OBJ},
    "cua_teach_register": {"description": "人工确认后注册已验证技能。", "parameters": _OBJ},
    "cua_teach_history": {"description": "查看 Teach 操作历史。", "parameters": _OBJ},
    "cua_skill_list": {"description": "列出共享技能库。", "parameters": _OBJ},
    "cua_skill_get": {"description": "读取指定技能版本。", "parameters": _OBJ},
    "cua_skill_update": {"description": "修订技能并创建新版本。", "parameters": _OBJ},
    "cua_skill_disable": {"description": "禁用技能版本。", "parameters": _OBJ},
    "cua_skill_delete": {"description": "删除技能及关联媒体。", "parameters": _OBJ},
    "cua_skill_export": {"description": "导出技能。", "parameters": _OBJ},
    "cua_skill_import": {"description": "导入技能。", "parameters": _OBJ},
    "cua_skill_run": {"description": "绑定参数并通过共享 Router 执行技能。", "parameters": _OBJ},
    "cua_skill_pause": {"description": "暂停技能运行。", "parameters": _OBJ},
    "cua_skill_resume": {"description": "恢复技能运行并重新确认身份/未决回执。", "parameters": _OBJ},
    "cua_skill_cancel": {"description": "取消技能运行。", "parameters": _OBJ},
}


class NativeAdapter:
    """Translate native host context into shared Core requests."""

    def __init__(self, *, service: Optional[SharedCuaService] = None,
                 conversation_id: str = "", task_id: str = "",
                 run_id: str = "",
                 cancel: Optional[Callable[[], bool]] = None,
                 model_capabilities: Optional[dict] = None,
                 consent: Optional[Callable[[dict, str], bool]] = None,
                 lease: Optional[DesktopLease] = None,
                 state_dir: Optional[Any] = None,
                 composition: Any = None):
        self.scope = HostScope(host="native", conversation_id=str(conversation_id or ""),
                               run_id=str(run_id or task_id or ""))
        self.model_capabilities = dict(model_capabilities or {})
        self._cancel_check = cancel or (lambda: False)
        self.paused = threading.Event()
        self._composition = composition
        if service is None:
            from rivulet.desktop.native_composition import get_native_composition
            root = state_dir or controlled_state_dir()
            comp = get_native_composition(consent=consent, lease=lease, state_dir=root)
            self._composition = composition or comp
            self.service = comp.service
        else:
            self.service = service

    @staticmethod
    def _build_service(*, consent, lease, state_dir) -> SharedCuaService:
        from rivulet.desktop.native_composition import get_native_composition
        root = state_dir or controlled_state_dir()
        return get_native_composition(consent=consent, lease=lease, state_dir=root).service

    def with_scope(self, *, conversation_id: Optional[str] = None,
                   task_id: Optional[str] = None,
                   run_id: Optional[str] = None,
                   cancel: Optional[Callable[[], bool]] = None,
                   model_capabilities: Optional[dict] = None) -> "NativeAdapter":
        """Create a per-conversation view sharing the same Core service."""
        return NativeAdapter(
            service=self.service,
            conversation_id=conversation_id if conversation_id is not None
            else self.scope.conversation_id,
            task_id=task_id or "",
            run_id=run_id if run_id is not None else self.scope.run_id,
            cancel=cancel or self._cancel_check,
            model_capabilities={**self.model_capabilities, **(model_capabilities or {})},
            composition=self._composition,
        )

    def _control_scopes(self) -> list[HostScope]:
        """A task-scoped adapter controls only its own scope; the host-level
        adapter (no run_id) controls every active native task scope."""
        if self._composition is not None and not self.scope.run_id:
            scopes = self._composition.active_scopes()
            if scopes:
                return scopes
        return [self.scope]

    def _receipt(self, receipt: UnifiedReceipt) -> dict:
        out = receipt.to_dict()
        out["host"] = "native"
        out["core_version"] = CORE_VERSION
        out["scope"] = self.scope.to_dict()
        return out

    def execute(self, tool_name: str, params: Optional[dict] = None) -> dict:
        params = dict(params or {})
        core = self.service
        try:
            if self._cancel_check():
                return self._receipt(UnifiedReceipt(status="CANCELLED", code="CANCELLED",
                                                    reason_code="CANCELLED"))
            if tool_name == "cua_windows":
                windows = []
                if core.provider is not None and hasattr(core.provider, "list_windows"):
                    windows = list(core.provider.list_windows() or [])
                return {"status": "VERIFIED", "code": "OK", "route": "uia",
                        "host": "native", "core_version": CORE_VERSION,
                        "windows": windows, "scope": self.scope.to_dict()}
            if tool_name == "cua_window_select":
                return self._receipt(core.select(self.scope, params.get("hwnd"), activate=params.get("activate") is True))
            if tool_name == "cua_observe":
                return self._receipt(core.observe(self.scope, ObservationRequest(
                    mode=params.get("mode", "full"),
                    include_image=params.get("include_image") is True,
                    screenshot=params.get("screenshot") is True,
                    visual_localization=params.get("visual_localization") is True,
                    region=params.get("region")), target=params.get("semantic_target")))
            if tool_name == "cua_find":
                return self._receipt(core.find(self.scope, params.get("semantic_target") or {}))
            if tool_name == "cua_action":
                action = str(params.get("action") or "")
                if action not in {"click", "type", "key"}:
                    return {"status": "NOT_EXECUTED", "code": "USE_VISIBLE_CUA_INPUT",
                            "error": "请观察界面并通过 click、type 或 key 操作。", "host": "native"}
                if action in {"click", "type", "key"}:
                    if (params.get("element_id") or params.get("semantic_target")
                            or params.get("target")):
                        return {"status": "NOT_EXECUTED", "code": "USE_VISIBLE_CUA_INPUT",
                                "error": "请使用最新截图的坐标与图像令牌执行操作。", "host": "native"}
                    params["foreground"] = True
                    params["include_image"] = True
                    if not params.get("observation_token"):
                        params["observation_token"] = core.latest_visual_token(self.scope)
                return self._receipt(core.action(self.scope, params))
            if tool_name == "cua_batch":
                return {"status": "NOT_EXECUTED", "code": "USE_VISIBLE_CUA_INPUT",
                        "error": "请逐步观察并点击，每次界面变化后重新观察。", "host": "native"}
            if tool_name == "cua_verify":
                return self._receipt(core.verify(
                    self.scope, params.get("expectation") or {},
                    params.get("previous_action_id") or "",
                    params.get("verifier") or "internal_observation", visual=True))
            if tool_name == "cua_wait":
                return self._receipt(core.wait(
                    self.scope, timeout_s=params.get("timeout_s", 5.0),
                    threshold=params.get("threshold", 0.01), region=params.get("region")))
            if tool_name == "cua_pause":
                scopes = self._control_scopes()
                out = {scope.key: core.pause(scope) for scope in scopes}
                return out[scopes[0].key] if len(scopes) == 1 else {"paused": out}
            if tool_name == "cua_resume":
                scopes = self._control_scopes()
                out = {}
                for scope in scopes:
                    try:
                        out[scope.key] = core.resume(scope)
                    except CoreError as exc:
                        out[scope.key] = {"status": "BLOCKED", "code": exc.code,
                                          "error": exc.message}
                return out[scopes[0].key] if len(scopes) == 1 else {"resumed": out}
            if tool_name == "cua_cancel":
                reason = params.get("reason") or "user_cancel"
                scopes = self._control_scopes()
                for scope in scopes:
                    core.cancel(reason=reason, scope=scope)
                if len(scopes) > 1:
                    return {"cancelled": True, "reason": reason,
                            "scopes": [s.to_dict() for s in scopes]}
                return core.cancel(reason=reason, scope=scopes[0])
            if tool_name == "cua_route":
                return core.route_info(target=params.get("semantic_target") or params.get("target"),
                                       scope=self.scope)
            if tool_name.startswith("cua_teach_"):
                return self._teach(tool_name[len("cua_teach_"):], params)
            if tool_name.startswith("cua_skill_"):
                return self._skill(tool_name[len("cua_skill_"):], params)
            return {"status": "NOT_EXECUTED", "code": "UNSUPPORTED_ACTION",
                    "error": f"Unknown native CUA tool: {tool_name}", "host": "native"}
        except CoreError as exc:
            return {"status": "NOT_EXECUTED", "code": exc.code, "error": exc.message,
                    "details": exc.details, "host": "native", "scope": self.scope.to_dict()}
        except Exception as exc:
            return {"status": "FAILED", "code": "WORKER_ERROR", "error": str(exc),
                    "host": "native", "scope": self.scope.to_dict()}

    def _teach(self, op: str, params: dict) -> dict:
        teach = self.service.teach
        mapping = {
            "start": lambda: teach.start(self.scope, goal=params.get("goal", ""),
                                         window=params.get("window") or {},
                                         native_window=params.get("window_hwnd")),
            "pause": lambda: teach.pause(True),
            "resume": lambda: teach.resume(),
            "stop": lambda: teach.stop(self.scope),
            "cancel": lambda: teach.cancel(self.scope),
            "import_video": lambda: teach.import_video(
                self.scope, video_path=params.get("video_path", ""),
                allow_model_transfer=params.get("allow_model_transfer") is True),
            "get_frames": lambda: teach.get_frames(
                params.get("trajectory") or {}, offset=params.get("offset", 0),
                limit=params.get("limit", 3),
                allow_model_transfer=params.get("allow_model_transfer") is True),
            "annotate": lambda: teach.annotate(
                params.get("trajectory") or {}, params.get("annotations") or [], scope=self.scope),
            "interpret": lambda: {"interpretation": teach.interpret_trajectory(
                params.get("trajectory") or {}, scope=self.scope,
                goal=params.get("goal", ""),
                allow_model_transfer=params.get("allow_model_transfer") is True,
                cancel=self._cancel_check)},
            "extract": lambda: teach.extract(
                params.get("trajectory") or {}, skill_id=params.get("skill_id", ""),
                goal=params.get("goal", ""), parameters=params.get("parameters"),
                version=params.get("version", 1)),
            "edit": lambda: teach.edit(params.get("skill") or {}),
            "register": lambda: teach.register(
                params.get("skill_id", ""), revision=params.get("revision"),
                consent=params.get("confirm") is True),
            "history": lambda: {"operations": teach.history()},
            "open_panel": lambda: teach.open_panel(),
        }
        if op not in mapping:
            return {"status": "NOT_EXECUTED", "code": "INVALID_PARAMETERS",
                    "error": f"Unsupported teach operation: {op}"}
        return mapping[op]()

    def _skill(self, op: str, params: dict) -> dict:
        registry = self.service.registry
        skill_id = str(params.get("skill_id") or "")
        mapping = {
            "list": lambda: {"skills": registry.list()},
            "get": lambda: {"skill": registry.get(skill_id, params.get("revision"))},
            "update": lambda: {"skill": registry.edit(
                skill_id, revision=params.get("revision"), patch=params.get("patch"),
                rename=params.get("name"), expected_revision=params.get("expected_revision"))},
            "disable": lambda: {"skill": registry.disable(skill_id, revision=params.get("revision"))},
            "delete": lambda: registry.delete(skill_id, revision=params.get("revision")),
            "export": lambda: registry.export(skill_id, revision=params.get("revision"),
                                              include_media=params.get("include_media") is True),
            "import": lambda: {"skill": registry.import_document(params.get("payload") or {})},
        }
        if op in mapping:
            return mapping[op]()
        if op in ("run", "pause", "resume", "cancel"):
            if op == "cancel":
                self.service.cancel(reason="skill_cancel", scope=self.scope)
                return {"status": "CANCELLED"}
            return self.service.executor.run(
                skill_id, scope=self.scope, parameters=params.get("parameters"),
                revision=params.get("revision"), router=self.service.router,
                observe=lambda: self.service.observe(self.scope),
                executor=lambda action, p, step=None: self.execute("cua_action", {
                    **p, "action": action, "expectation": (step or {}).get("expectation")}),
                cancel=self._cancel_check,
                pause=self.paused.is_set if op == "resume" else (lambda: False))
        return {"status": "NOT_EXECUTED", "code": "INVALID_PARAMETERS",
                "error": f"Unsupported skill operation: {op}"}


def compact_cua_result(result: dict) -> str:
    """Keep receipts valid JSON within the tool registry's text budget."""
    import json
    from rivulet.core import InlineToolResult
    result = dict(result)
    image = result.pop("image", None)
    observation = result.get("observation")
    if isinstance(observation, dict):
        observation = dict(observation)
        if observation.get("mode") in ("full", "region"):
            # UIA remains available inside Core for masking and safety checks.
            # Visual observations expose pixels without competing target lists.
            observation.pop("ui_elements", None)
            observation.pop("uia_available", None)
            observation.pop("uia_complete", None)
            observation.pop("dom_candidates", None)
        # The full candidate list duplicates ui_elements and is needed only
        # inside Core for routing and verification.
        observation.pop("uia_candidates", None)
        if isinstance(observation.get("dom_candidates"), list):
            observation["dom_candidates"] = observation["dom_candidates"][:40]
        result["observation"] = observation
    text = json.dumps(result, ensure_ascii=False)
    if len(text) > 45000 and isinstance(observation, dict):
        elements = observation.get("ui_elements")
        if isinstance(elements, list):
            observation["ui_elements_truncated"] = True
            while elements and len(text) > 45000:
                elements = elements[:len(elements) // 2]
                observation["ui_elements"] = elements
                text = json.dumps(result, ensure_ascii=False)
    if len(text) > 45000:
        result["observation"] = {"truncated": True}
        result.pop("details", None)
        text = json.dumps(result, ensure_ascii=False)
    uri = "data:image/jpeg;base64," + image if isinstance(image, str) and image else None
    return InlineToolResult(text, uri)


def register_native_cua_tools(registry: Any, adapter: NativeAdapter, on_activity=None,
                              preview_enabled=None) -> list[str]:
    """Register DSH-equivalent CUA tools in the native ToolRegistry."""
    import time
    last_preview = 0.0

    def dispatch(name, args):
        nonlocal last_preview
        action = name in ("cua_action", "cua_batch")
        count = len((args or {}).get("steps") or []) if name == "cua_batch" else int(action)
        if on_activity:
            on_activity({"kind": "start" if action else "observe", "tool": name, "count": count})
        try:
            result = adapter.execute(name, args)
        except Exception:
            if on_activity:
                on_activity({"kind": "result", "tool": name, "status": "FAILED", "count": count})
            raise
        if on_activity:
            receipts = ((result.get("details") or {}).get("steps") or []
                        if name == "cua_batch" else [result] if action else [])
            verified = [r["action_id"] for r in receipts
                        if r.get("status") == "VERIFIED" and r.get("action_id")]
            route = next((r.get("route") for r in reversed(receipts) if r.get("route")),
                         result.get("route", ""))
            image = ""
            if (preview_enabled and preview_enabled() and result.get("status") == "VERIFIED"
                    and name in ("cua_window_select", "cua_observe", "cua_action", "cua_batch", "cua_verify")
                    and time.monotonic() - last_preview >= 1.0):
                last_preview = time.monotonic()
                try:
                    image = adapter.service.preview_window(adapter.scope)
                except Exception:
                    # A preview failure must never change an action receipt.
                    image = ""
            on_activity({"kind": "result", "tool": name,
                         "status": result.get("status", ""),
                         "route": route, "count": count,
                         "verified_ids": verified, "image": image})
        return compact_cua_result(result)

    for name, spec in NATIVE_TOOL_DEFS.items():
        if name == "cua_batch":
            continue
        registry.register(name, spec["description"], spec["parameters"],
                          lambda args, n=name: dispatch(n, args))
    return [name for name in NATIVE_TOOL_DEFS if name != "cua_batch"]
