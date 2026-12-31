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
    "cua_browser": "BrowserAdapter.authorize_instance/target/observe/dispatch/verify",
    "cua_teach_start": "TeachService.start",
    "cua_teach_pause": "TeachService.pause",
    "cua_teach_resume": "TeachService.resume",
    "cua_teach_stop": "TeachService.stop",
    "cua_teach_cancel": "TeachService.cancel",
    "cua_teach_import_video": "TeachService.import_video",
    "cua_teach_get_frames": "TeachService.get_frames",
    "cua_teach_annotate": "TeachService.annotate",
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
    "cua_window_select": {"description": "选择并授权一个桌面窗口（原生入口，与 DSH rivulet_cua_window 语义一致）。",
                          "parameters": {"type": "object", "properties": {"hwnd": {"type": "integer"}},
                                         "required": ["hwnd"], "additionalProperties": False}},
    "cua_observe": {"description": "观察已授权窗口；默认 semantic，显式请求才获取 region/full 图像。",
                    "parameters": {"type": "object", "properties": {
                        "mode": {"type": "string", "enum": ["semantic", "region", "full"]},
                        "include_image": {"type": "boolean"}, "screenshot": {"type": "boolean"},
                        "visual_localization": {"type": "boolean"}, "region": {"type": "object"},
                        "semantic_target": {"type": "object"}}, "additionalProperties": False}},
    "cua_find": {"description": "按语义目标查找当前窗口元素，返回是否唯一。",
                 "parameters": {"type": "object", "properties": {"semantic_target": {"type": "object"}},
                                "required": ["semantic_target"], "additionalProperties": False}},
    "cua_action": {"description": "以当前 token 派发一次已验证动作，返回 route/reason/mode/capability/lifecycle。",
                   "parameters": {"type": "object", "properties": {
                       "action": {"type": "string"}, "observation_token": {"type": "string"},
                       "element_id": {"type": "string"}, "semantic_target": {"type": "object"},
                       "expectation": {"type": "object"}, "include_image": {"type": "boolean"},
                       "verifier": {"type": "string"}}, "required": ["action"], "additionalProperties": True}},
    "cua_batch": {"description": "执行 1–5 个独立 grounded 且可核验的语义动作。",
                  "parameters": {"type": "object", "properties": {"steps": {"type": "array", "maxItems": 5}},
                                 "required": ["steps"], "additionalProperties": False}},
    "cua_verify": {"description": "用可信后置条件核验状态并解决 UNKNOWN 回执。",
                   "parameters": {"type": "object", "properties": {
                       "expectation": {"type": "object"}, "previous_action_id": {"type": "string"},
                       "verifier": {"type": "string"}}, "required": ["expectation"], "additionalProperties": False}},
    "cua_wait": {"description": "显式采集同范围视觉基线并等待变化。",
                 "parameters": {"type": "object", "properties": {
                     "timeout_s": {"type": "number"}, "threshold": {"type": "number"},
                     "region": {"type": "object"}}, "additionalProperties": False}},
    "cua_pause": {"description": "暂停桌面 lease，停止后续派发。", "parameters": _OBJ},
    "cua_resume": {"description": "重新确认窗口身份与授权后恢复。", "parameters": _OBJ},
    "cua_cancel": {"description": "取消当前任务并停止后续派发。", "parameters": _OBJ},
    "cua_route": {"description": "查看当前能力、路由与 reason code，不派发输入。", "parameters": _OBJ},
    "cua_browser": {"description": "显式授权单一浏览器实例/tab/origin 并执行 DOM 目标/观察/派发/核验。",
                    "parameters": _OBJ},
    "cua_teach_start": {"description": "开始授权窗口的示范录制。", "parameters": _OBJ},
    "cua_teach_pause": {"description": "暂停录制。", "parameters": _OBJ},
    "cua_teach_resume": {"description": "继续录制。", "parameters": _OBJ},
    "cua_teach_stop": {"description": "结束并保存示范清单。", "parameters": _OBJ},
    "cua_teach_cancel": {"description": "取消录制并清理临时数据。", "parameters": _OBJ},
    "cua_teach_import_video": {"description": "导入用户选择的本地示范视频。", "parameters": _OBJ},
    "cua_teach_get_frames": {"description": "按时间顺序获取关键帧组。", "parameters": _OBJ},
    "cua_teach_annotate": {"description": "人工标注视频推断步骤。", "parameters": _OBJ},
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
                 state_dir: Optional[Any] = None):
        self.scope = HostScope(host="native", conversation_id=str(conversation_id or ""),
                               run_id=str(run_id or task_id or ""))
        self.model_capabilities = dict(model_capabilities or {})
        self._cancel_check = cancel or (lambda: False)
        self.paused = threading.Event()
        self.service = service or self._build_service(consent=consent, lease=lease,
                                                     state_dir=state_dir)

    @staticmethod
    def _build_service(*, consent, lease, state_dir) -> SharedCuaService:
        from rivulet.integrations.hybrid.authorization import controlled_state_dir
        from rivulet.vision.background import BackgroundDesktop
        root = state_dir or controlled_state_dir()
        provider = BackgroundDesktop(persistent_helper=True)
        authorization = HostAuthorization(
            HostScope(host="native"), state_dir=root,
            consent=consent or request_desktop_consent,
            lease=lease or DesktopLease(root / "native_lease.json"),
        )
        return SharedCuaService(provider=provider, authorization=authorization,
                                lease=lease or DesktopLease(root / "native_lease.json"),
                                consent=consent or request_desktop_consent,
                                state_dir=root)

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
        )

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
            if tool_name == "cua_window_select":
                return self._receipt(core.select(self.scope, params.get("hwnd")))
            if tool_name == "cua_observe":
                return self._receipt(core.observe(self.scope, ObservationRequest(
                    mode=params.get("mode", "semantic"),
                    include_image=params.get("include_image") is True,
                    screenshot=params.get("screenshot") is True,
                    visual_localization=params.get("visual_localization") is True,
                    region=params.get("region")), target=params.get("semantic_target")))
            if tool_name == "cua_find":
                return self._receipt(core.find(self.scope, params.get("semantic_target") or {}))
            if tool_name == "cua_action":
                return self._receipt(core.action(self.scope, params))
            if tool_name == "cua_batch":
                return self._receipt(core.batch(self.scope, params.get("steps") or []))
            if tool_name == "cua_verify":
                return self._receipt(core.verify(
                    self.scope, params.get("expectation") or {},
                    params.get("previous_action_id") or "",
                    params.get("verifier") or "internal_observation"))
            if tool_name == "cua_wait":
                return self._receipt(core.wait(
                    self.scope, timeout_s=params.get("timeout_s", 5.0),
                    threshold=params.get("threshold", 0.01), region=params.get("region")))
            if tool_name == "cua_pause":
                return core.pause()
            if tool_name == "cua_resume":
                return core.resume(self.scope)
            if tool_name == "cua_cancel":
                return core.cancel(reason=params.get("reason") or "user_cancel")
            if tool_name == "cua_route":
                return core.route_info(target=params.get("semantic_target") or params.get("target"),
                                       scope=self.scope)
            if tool_name == "cua_browser":
                return self._browser(params)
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

    def _browser(self, params: dict) -> dict:
        adapter = self.service.browser
        op = str(params.get("action") or "observe")
        if not adapter.available:
            return adapter.unsupported()
        if op == "authorize":
            return adapter.authorize_instance(
                self.scope, instance_id=str(params.get("instance_id") or ""),
                tab_id=str(params.get("tab_id") or ""),
                origin=str(params.get("origin") or ""),
                url=str(params.get("url") or ""),
                cdp_endpoint=str(params.get("cdp_endpoint") or ""),
                allowed_origins=tuple(params.get("allowed_origins") or ()))
        if op == "target":
            return {"target": adapter.target(self.scope, str(params.get("selector") or "")).to_dict()}
        if op == "observe":
            return {"observation": adapter.observe(self.scope, ObservationRequest(
                include_image=params.get("include_image") is True))}
        if op == "dispatch":
            return {"result": adapter.dispatch(self.scope, str(params.get("action") or "click"),
                                               params.get("target") or params.get("selector") or "",
                                               params.get("params") or {})}
        if op == "verify":
            return {"result": adapter.verify(self.scope, params.get("expectation") or {})}
        tool_map = {"navigate": "navigate", "click": "click", "fill": "fill", "scroll": "scroll"}
        if op in tool_map:
            selector = str(params.get("selector") or params.get("url") or "")
            return {"result": adapter.dispatch(self.scope, tool_map[op], selector, params),
                    "route": "dom", "backend": "shared_cua_core"}
        return {"status": "NOT_EXECUTED", "code": "INVALID_PARAMETERS",
                "error": f"Unsupported browser op: {op}"}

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
                self.service.cancel(reason="skill_cancel")
                return {"status": "CANCELLED"}
            return self.service.executor.run(
                skill_id, scope=self.scope, parameters=params.get("parameters"),
                revision=params.get("revision"), router=self.service.router,
                observe=lambda: self.service.observe(self.scope),
                executor=lambda action, p, step=None: self.service.action(self.scope, {
                    **p, "action": action, "expectation": (step or {}).get("expectation")}),
                cancel=self._cancel_check,
                pause=self.paused.is_set if op == "resume" else (lambda: False))
        return {"status": "NOT_EXECUTED", "code": "INVALID_PARAMETERS",
                "error": f"Unsupported skill operation: {op}"}


def register_native_cua_tools(registry: Any, adapter: NativeAdapter) -> list[str]:
    """Register DSH-equivalent CUA tools in the native ToolRegistry."""
    for name, spec in NATIVE_TOOL_DEFS.items():
        registry.register(name, spec["description"], spec["parameters"],
                          lambda args, n=name: __import__("json").dumps(
                              adapter.execute(n, args), ensure_ascii=False))
    return list(NATIVE_TOOL_DEFS)
