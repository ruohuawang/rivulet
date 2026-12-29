"""受控 Tool Adapter：把生产动作映射为 EffectSpec 并经 EffectRuntime 执行。

- logic command_id 与 payload_hash 分离；frame_id 仅作前置条件/参数（B02）；
- 底层返回值经 ToolResult 显式转换，ok=False/异常/不确定不落盘 COMMITTED（B01）；
- 取消令牌贯穿审批等待、prepare 与执行准入点（B03）；
- 桌面输入使用任务范围授权，派发前重新核验桌面状态。
"""
from __future__ import annotations

import threading
import uuid
from dataclasses import replace
from typing import Callable, Optional, TYPE_CHECKING

from rivulet.effects.approval import ApprovalBroker
from rivulet.effects.cancel import CancelToken, EffectCancelled
from rivulet.effects.contracts import DENIED, PREPARED, EffectSpec
from rivulet.effects.executor import EffectRuntime
from rivulet.effects.results import REJECTED, ToolResult, tool_result_from
from rivulet.kernel.permissions import (
    ALLOW, PermissionPolicy, PermissionRequest,
)
if TYPE_CHECKING:
    # G1.1-R：仅类型检查期导入，避免 import rivulet.effects.guard 单模块时
    # 触发 rivulet.stream.__init__ → runtime → guard 的循环导入。
    from rivulet.stream.actions import ActionCommand


def _gui_actions() -> frozenset[str]:
    """延迟读取 GUI 动作集合（结构上避免包初始化期循环依赖）。"""
    from rivulet.stream.executor import GUI_ACTIONS
    return frozenset(GUI_ACTIONS)

_READONLY_ACTIONS = {
    "wait": "compute",
    "screenshot": "screenshot",
    "observe": "screenshot",
}

def effect_spec_for_command(cmd: ActionCommand, frame_id: int = 0) -> EffectSpec:
    """把 Stream DSL 动作映射为明确 EffectSpec；未知动作交由 EffectRuntime 默认拒绝。"""
    name = cmd.name
    if name in _READONLY_ACTIONS:
        return EffectSpec(
            action=_READONLY_ACTIONS[name], target=f"stream:{name}",
            read_only=True, approval_required=False, verification_required=False,
            resource_keys=[],
        )
    if name in _gui_actions():
        return EffectSpec(
            action="gui_input",
            target=f"frame:{frame_id}:{name}:{cmd.raw}",
            read_only=False, approval_required=True, verification_required=False,
            resource_keys=["screen", "keyboard"],
        )
    return EffectSpec(
        action=name, target=f"frame:{frame_id}:{cmd.raw}",
        approval_required=True, verification_required=False,
    )


class GuardedExecutor:
    """Execute actions through EffectRuntime and task-scoped desktop consent."""

    def __init__(self, inner, effects: EffectRuntime,
                 permissions: Optional[PermissionPolicy] = None,
                 approval: Optional[ApprovalBroker] = None,
                 *, cancel_check: Optional[Callable[[], bool]] = None):
        self.inner = inner
        self.effects = effects
        self.permissions = permissions or effects.permissions
        self.approval = approval or ApprovalBroker()
        self._cancel_check = cancel_check
        self._idx_lock = threading.Lock()
        # C08：逻辑动作序号按 (task_id, step) 确定性分配，进程重启重投递同一任务时
        # 复用同一逻辑身份（command_id），新动作才分配新序号。
        self._idx_seq: dict = {}
        from rivulet.effects.desktop_authority import VisualDesktopAuthority
        self.desktop_authority = VisualDesktopAuthority()
        self.cua_preferences = lambda: {}
        self._automatic_desktop_grants = set()

    def _next_index(self, task_id: str, step: int) -> int:
        key = (task_id, int(step))
        with self._idx_lock:
            n = self._idx_seq.get(key, 0) + 1
            self._idx_seq[key] = n
            return n

    def _denied(self, cmd: ActionCommand, reason: str, *, state: str = DENIED) -> dict:
        return {"ok": False, "action": cmd.raw, "name": cmd.name,
                "detail": reason, "gui": False, "denied": True,
                "effect_state": state}

    def execute(self, cmd: ActionCommand, mapper, *, task_id: str = "",
                step: int = 0, frame_id: int = 0,
                effect_index: Optional[int] = None,
                cancel_token: Optional[CancelToken] = None,
                frame_check: Optional[Callable[[int, ActionCommand], tuple]] = None,
                run_id: str = "", task_goal: str = "") -> dict:
        if cmd.name == "open_url":
            from rivulet.stream.browser_launch import validated_browser_url
            if not validated_browser_url(cmd.args.get("url"), task_goal):
                return self._denied(cmd, "网址与当前任务目标不匹配，或不是允许的公开网址")
        spec = effect_spec_for_command(cmd, frame_id)
        # frame_id 作为参数/前置条件参与 payload_hash，不进入逻辑身份（B02）
        payload = {"raw": cmd.raw, "args": dict(cmd.args), "frame_id": int(frame_id)}
        ph = self.effects._payload_hash(spec, payload)
        idx = effect_index if effect_index is not None else self._next_index(task_id, step)
        cid = self.effects._stable_command_id(task_id, f"step{step}", idx, "effect")
        req = PermissionRequest(
            action=spec.action, target=spec.target, task_id=task_id,
            command_id=cid, payload_hash=ph,
            risk="高风险桌面输入" if spec.action == "gui_input" else "",
        )
        approval_id = ""
        desktop_grant = desktop_evidence = None
        dec = self.permissions.check(req)
        if spec.action == "gui_input" and self.desktop_authority is None:
            return self._denied(cmd, "桌面任务授权服务不可用")
        if spec.action == "gui_input" and self.desktop_authority is not None:
            from rivulet.vision.emergency_hotkey import is_paused
            if is_paused():
                return self._denied(cmd, "用户已启用 CUA 紧急停止，请按 Ctrl+Alt+Shift+F12 解除")
            authority = self.desktop_authority
            effective_run = str(run_id or task_id)
            if authority.is_task_revoked(task_id, effective_run):
                return self._denied(cmd, "当前桌面任务授权已撤销")
            from rivulet.vision.desktop_actions import _SENSITIVE_RE, _command_text
            if _SENSITIVE_RE.search(_command_text(cmd)):
                return self._denied(cmd, "动作包含敏感操作信息")
            # Both visual and desktop authorities consult the same live settings.
            if hasattr(authority, "check_key"):
                authority.key_preferences = lambda: self.cua_preferences()
                if cmd.name == "key":
                    _, key_error = authority.check_key(cmd)
                    if key_error:
                        return {"ok": False, "action": cmd.raw, "name": cmd.name,
                                "detail": key_error, "gui": False, "denied": False,
                                "recoverable": True, "dispatched": False}
            diagnostics = []
            desktop_evidence = authority.inspect_session(
                cmd, mapper, task_id, effective_run, diagnostics=diagnostics)
            if desktop_evidence and task_goal and cmd.name in {"type", "key"}:
                from rivulet.stream.browser_launch import browser_focus_error
                mismatch = browser_focus_error(cmd, task_goal, desktop_evidence.snapshot)
                if mismatch:
                    return {"ok": False, "action": cmd.raw, "name": cmd.name,
                            "detail": mismatch, "gui": False, "denied": False,
                            "recoverable": True, "dispatched": False}
            desktop_grant = authority.task_grant(task_id, effective_run)
            if (desktop_grant is not None and desktop_grant.id in self._automatic_desktop_grants
                    and not self.cua_preferences().get("auto_approve", False)):
                authority.revoke(desktop_grant.id)
                self._automatic_desktop_grants.discard(desktop_grant.id)
                return self._denied(cmd, "自动授权已关闭，当前任务授权已撤销")
            if desktop_grant is None:
                task_evidence = authority.task_evidence(task_id, effective_run)
                if task_evidence is None:
                    return self._denied(cmd, "缺少任务身份，无法建立桌面任务授权")
                req = replace(req, task_scope=authority.public_scope(task_evidence))
                automatic = self.cua_preferences().get("auto_approve", False) is True
                choice = "allow_task" if automatic else self._request_approval(req, cancel_token)
                if not automatic and choice == "allow_task" and frame_check is not None:
                    valid, _ = frame_check(frame_id, cmd)
                    if not valid:
                        # The human approved the earlier screen. Do not carry
                        # that decision onto a changed screen by auto-retrying.
                        result = self._denied(cmd, "stale_frame")
                        result["approval_stale"] = True
                        return result
                if choice == "allow_task":
                    desktop_grant = authority.authorize(task_evidence, cid)
                    if desktop_grant is None:
                        return self._denied(cmd, "无法建立桌面任务授权")
                    if automatic:
                        self._automatic_desktop_grants.add(desktop_grant.id)
                else:
                    authority.deny_task(task_id, effective_run)
                    return self._denied(cmd, "审批拒绝或超时")
                fresh = authority.inspect_session(cmd, mapper, task_id, effective_run)
                if (fresh is None or desktop_evidence is None
                        or fresh.snapshot != desktop_evidence.snapshot):
                    result = self._denied(cmd, "桌面状态已变化，请重新观察")
                    result["stale"] = True
                    return result
                desktop_evidence = fresh
            if desktop_evidence is None:
                # Failed action checks must never reopen the task approval dialog.
                reason = diagnostics[0] if diagnostics else "当前动作无法核验"
                return self._denied(cmd, reason)
            # The Windows text adapter uses Ctrl+V for non-ASCII input. Apply
            # the same user policy before copying anything to the clipboard.
            if cmd.name == "type" and not str(cmd.args.get("text", "")).isascii() and hasattr(authority, "check_key"):
                from rivulet.stream.actions import ActionCommand
                _, reason = authority.check_key(ActionCommand("key", {"keys": "ctrl+v"}, "key ctrl+v"))
                if reason:
                    return {"ok": False, "action": cmd.raw, "name": cmd.name,
                            "detail": "当前非 ASCII 输入需要 Ctrl+V。" + reason,
                            "gui": False, "denied": False, "recoverable": True,
                            "dispatched": False}
            approval_id = self.permissions.approve(req, once=True, ttl_s=60)
        elif dec.effect != ALLOW:
            if not spec.approval_required:
                return self._denied(cmd, dec.reason)
            choice = self._request_approval(req, cancel_token)
            if choice == "allow_task":
                # 非 GUI 动作不建模任务级授权：按一次性授权执行（与 allow_once 同级）
                choice = "allow_once"
            if choice != "allow_once":
                reason = getattr(self.approval, "last_reason", "") or "审批拒绝或超时"
                return self._denied(cmd, reason)
            approval_id = self.permissions.approve(req, once=True, ttl_s=60)
        # 审批/prepare 前复核取消
        if ((cancel_token is not None and cancel_token.cancelled)
                or (self._cancel_check is not None and self._cancel_check())):
            return self._denied(cmd, "执行前已取消", state="CANCELLED")
        try:
            rec = self.effects.prepare(
                task_id, spec, payload=payload, command_id=cid,
                approval_id=approval_id, logical_step_id=f"step{step}",
                effect_index=idx,
            )
        except EffectCancelled:
            return self._denied(cmd, "执行前已取消", state="CANCELLED")
        except Exception as e:
            return self._denied(cmd, str(e))
        if rec.state != PREPARED:
            # 同逻辑 ID 已提交/已执行：幂等返回，不再触发外部动作
            return {"ok": rec.state == "COMMITTED",
                    "action": cmd.raw, "name": cmd.name,
                    "detail": f"幂等命中 {rec.state}", "gui": False,
                    "effect_state": rec.state, "command_id": cid}
        box: dict = {}

        def _call():
            # C08：锁内（EffectRuntime 已持有资源锁/完成审批与授权消费）重新核验
            # 截图/窗口有效性；界面已变化则拒绝执行旧坐标，交由运行时重新观察。
            if frame_check is not None and cmd.name in _gui_actions():
                ok, reason = frame_check(frame_id, cmd)
                if not ok:
                    box["stale"] = True
                    box["stale_reason"] = reason or "stale_frame"
                    return ToolResult(REJECTED, box["stale_reason"], {"stale": True})
            if desktop_grant is not None:
                from rivulet.vision.emergency_hotkey import is_paused
                if is_paused():
                    box["stale_reason"] = "用户已启用 CUA 紧急停止"
                    return ToolResult(REJECTED, box["stale_reason"], {"grant_denied": True})
                if not self.desktop_authority.verify(
                        desktop_grant, desktop_evidence, cmd, mapper):
                    box["stale_reason"] = "桌面授权已撤销、过期或目标已变化"
                    return ToolResult(REJECTED, box["stale_reason"], {"grant_denied": True})
            box["res"] = self.inner.execute(cmd, mapper)
            if desktop_grant is not None and desktop_evidence is not None:
                self.desktop_authority.record_dispatch(
                    desktop_evidence, cmd, isinstance(box["res"], dict) and bool(box["res"].get("ok")))
            # C04：生产 adapter 强制返回 ToolResult（未知类型默认 UNKNOWN）
            return tool_result_from(box["res"])

        rec = self.effects.execute(rec, _call, verify=None, owner=cid,
                                   cancel_token=cancel_token)
        base = dict(box.get("res") or self._denied(
            cmd, box.get("stale_reason") or f"执行结果未知({rec.state})"))
        base["effect_state"] = rec.state
        base["command_id"] = cid
        if desktop_grant is not None:
            base["grant_id"] = desktop_grant.id
        if box.get("grant_denied"):
            base["grant_denied"] = True
            base["ok"] = False
            base["stale"] = True
        if box.get("stale"):
            base["stale"] = True
            base["ok"] = False
        # 以持久化状态为准：失败/拒绝/UNKNOWN 一律 ok=False（B01）
        if rec.state != "COMMITTED":
            base["ok"] = False
        if rec.state == DENIED:
            base["denied"] = True
        return base

    def _request_approval(self, req: PermissionRequest,
                           cancel_token: Optional[CancelToken]) -> str:
        """既有单次审批路径（allow_once / allow_task / deny）。"""
        req_id = uuid.uuid4().hex
        import time
        from rivulet.raw_history import timing
        started = time.monotonic()
        timing("等待用户审批", action=req.action)
        try:
            return self.approval.request(
                PermissionRequest(**{**req.__dict__, "request_id": req_id}),
                cancel_token=cancel_token)
        finally:
            timing("审批等待结束", started, action=req.action)
