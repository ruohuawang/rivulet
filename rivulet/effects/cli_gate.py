"""CLI 原子工具统一门禁（A01 / R15 / B01–B03）：文件、shell、读取经 EffectRuntime 执行。"""
from __future__ import annotations

import json
import uuid
from typing import Callable, Optional

from rivulet.effects.approval import ApprovalBroker
from rivulet.effects.cancel import CancelToken, EffectCancelled
from rivulet.effects.contracts import COMMITTED, EffectSpec
from rivulet.effects.executor import EffectDenied, EffectRuntime
from rivulet.effects.results import (
    FAILED as RESULT_FAILED, SUCCESS, UNKNOWN as RESULT_UNKNOWN, ToolResult,
)
from rivulet.kernel.permissions import ALLOW, PermissionRequest


def _interpret_cli_result(value) -> object:
    """检查 CLI 工具返回契约并强制包装为 ToolResult（B01 + C04）。

    JSON 字符串含 error/ok=False 视为明确失败；其余返回值显式标记 SUCCESS；
    无法识别的返回值按 UNKNOWN 处理，绝不当成成功。
    """
    if isinstance(value, ToolResult):
        return value
    if isinstance(value, str):
        try:
            d = json.loads(value)
        except Exception:
            return ToolResult(SUCCESS, "", value)
        if isinstance(d, dict):
            if d.get("error"):
                return ToolResult(RESULT_FAILED, str(d["error"])[:200], value)
            if d.get("ok") is False:
                return ToolResult(RESULT_FAILED, "CLI 工具返回 ok=False", value)
            return ToolResult(SUCCESS, "", value)
        return ToolResult(SUCCESS, "", value)
    if isinstance(value, dict):
        if value.get("error"):
            return ToolResult(RESULT_FAILED, str(value["error"])[:200], value)
        if value.get("ok") is False:
            return ToolResult(RESULT_FAILED, "CLI 工具返回 ok=False", value)
        if value.get("ok") is True:
            return ToolResult(SUCCESS, "", value)
        return ToolResult(RESULT_UNKNOWN, "未知结果结构（缺少 ok 字段）", value)
    if value is None:
        return ToolResult(RESULT_UNKNOWN, "CLI 工具无返回值", None)
    return ToolResult(SUCCESS, "", value)


class CLIEffectGate:
    def __init__(self, effects: EffectRuntime, *, approval: Optional[ApprovalBroker] = None,
                 task_id: Optional[str] = None):
        self.effects = effects
        self.permissions = effects.permissions
        self.approval = approval or ApprovalBroker()
        self.task_id = task_id or f"cli-{uuid.uuid4().hex[:8]}"
        self.run_id = uuid.uuid4().hex[:8]
        self._step = 0

    def run(self, action: str, target: str, fn: Callable[[], object], *,
            payload: Optional[dict] = None, verify: Optional[Callable[[], bool]] = None,
            resource_keys=(), approval_required: bool = True,
            cancel_token: Optional[CancelToken] = None) -> object:
        self._step += 1
        spec = EffectSpec(
            action=action, target=target,
            approval_required=approval_required,
            verification_required=verify is not None,
            resource_keys=list(resource_keys),
        )
        payload = dict(payload or {})
        ph = self.effects._payload_hash(spec, payload)
        # 逻辑身份与 payload_hash 分离；局部 _step + 唯一 task_id 隔离会话（B02）
        cid = self.effects._stable_command_id(
            self.task_id, f"{self.run_id}:cli-{self._step}", 0, action)
        req = PermissionRequest(action=action, target=target, task_id=self.task_id,
                                command_id=cid, payload_hash=ph)
        approval_id = ""
        dec = self.permissions.check(req)
        if dec.effect != ALLOW:
            if not approval_required:
                raise EffectDenied(dec.reason or "权限未通过")
            choice = self.approval.request(req, cancel_token=cancel_token)
            if choice != "allow_once":
                reason = getattr(self.approval, "last_reason", "") or "审批拒绝或超时"
                raise EffectDenied(reason)
            approval_id = self.permissions.approve(req, once=True, ttl_s=60)
        if cancel_token is not None and cancel_token.cancelled:
            raise EffectCancelled("CLI 工具执行前已取消")
        rec = self.effects.prepare(self.task_id, spec, payload=payload,
                                   command_id=cid, approval_id=approval_id)
        if rec.state != "PREPARED":
            raise EffectDenied(f"命令已登记或已执行: {rec.state}")
        box: dict = {}

        def _call():
            box["value"] = _interpret_cli_result(fn())
            return box["value"]

        rec = self.effects.execute(rec, _call, verify=verify, owner=cid,
                                   cancel_token=cancel_token)
        if rec.state != COMMITTED:
            raise EffectDenied(f"外部效应状态未提交: {rec.state}")
        val = box.get("value")
        # C04：门禁内部统一 ToolResult；对外保持原工具返回契约
        if isinstance(val, ToolResult):
            return val.data
        return val
