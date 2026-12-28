"""权限策略（V2.1 A03）：纯查询 check / 原子保留 reserve / 原子消费 consume。

契约：
- ``check(request)`` 纯查询，重复调用永不改变授权状态；
- ``reserve(request)`` 原子保留一次性授权（并发竞争仅一个成功）；
- ``consume(reservation)`` 在获取资源锁之后、外部调用之前原子消费；
- ``approve(...)`` 生成绑定 task_id / command_id / payload_hash / 有效期的授权；
- ``revoke(approval_id)`` 按授权 ID 撤销（兼容旧的按 action+target 撤销）。

撤销、取消、过期检查发生在 reserve/consume，均在外部调用之前，保证审批后、
执行前撤销时底层调用为 0。兼容入口 ``decide`` 委托给纯查询 ``check``。
"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Set, Union

ALLOW = "allow"
DENY = "deny"
APPROVAL_REQUIRED = "approval_required"

# 需要明确审批的高风险/外部操作（纯计算与工作区内读取除外）
APPROVAL_ACTIONS = frozenset({
    "write", "delete", "send", "upload", "shell", "gui_input", "shortcut", "artifact_read",
    "artifact_egress", "browser_action",
})
# 无外部副作用的分类
SAFE_ACTIONS = frozenset({"compute", "noop", "screenshot"})
ALL_KNOWN_ACTIONS = APPROVAL_ACTIONS | SAFE_ACTIONS | frozenset({"read", "observe"})


@dataclass
class Decision:
    effect: str
    reason: str = ""
    approval_id: str = ""


@dataclass(frozen=True)
class PermissionRequest:
    action: str
    target: str = ""
    task_id: str = ""
    command_id: str = ""
    payload_hash: str = ""
    resource_version: str = ""
    risk: str = ""
    approval_id: str = ""
    request_id: str = ""
    data_scope: str = ""
    task_scope: dict | None = None

    @property
    def summary(self) -> str:
        return f"{self.action} · {self.target}"


@dataclass(frozen=True)
class Reservation:
    approval_id: str
    action: str
    target: str
    task_id: str
    command_id: str
    payload_hash: str
    token: str = ""
    auto: bool = False  # 无需一次性授权（工作区内读 / 纯计算）


@dataclass
class Grant:
    action: str
    target: str
    once: bool = True
    expires_at: Optional[float] = None
    uses: int = 0
    approved: bool = True
    approval_id: str = ""
    task_id: str = ""
    command_id: str = ""
    payload_hash: str = ""
    resource_version: str = ""
    reserved_by: Optional[str] = None
    consumed: bool = False


def _as_request(action_or_request: Union[str, PermissionRequest], target: str = "",
                **kw) -> PermissionRequest:
    if isinstance(action_or_request, PermissionRequest):
        req = action_or_request
        overrides = {k: v for k, v in kw.items() if v}
        if target:
            overrides["target"] = target
        return PermissionRequest(**{**req.__dict__, **overrides}) if overrides else req
    return PermissionRequest(action=str(action_or_request), target=str(target or ""), **kw)


class PermissionPolicy:
    def __init__(self, workspace: str | Path):
        self.workspace = Path(workspace).resolve()
        self._ws = self.workspace
        self._lock = threading.RLock()
        self._grants: dict = {}          # key -> Grant
        self._by_approval: dict = {}     # approval_id -> key
        # E02：记录所有曾发出的 approval_id，即使一次性授权已被消费，
        # 仍可通过权限 UI/API 按 approval_id 撤销并通知外发门禁。
        self._issued_approvals: Set[str] = set()
        self._revoked_keys: Set[str] = set()
        self._revoked_approvals: Set[str] = set()
        self._observe_consent: Optional[dict] = None
        self._seq = 0
        self._revoke_listeners: list = []

    def _in_workspace(self, path: str) -> bool:
        try:
            p = Path(path).resolve()
            return p == self._ws or self._ws in p.parents
        except Exception:
            return False

    def _normalize_target(self, action: str, target: str) -> str:
        if action in ("read", "write", "delete", "artifact_read") and target:
            try:
                return str(Path(target).resolve())
            except Exception:
                return str(target)
        return str(target or "")

    def _key(self, action: str, target: str) -> str:
        return f"{action}:{self._normalize_target(action, target)}"

    # ── 纯查询（无副作用）─────────────────────────────────────────
    def check(self, action_or_request: Union[str, PermissionRequest], target: str = "",
              *, risk: str = "", task_id: str = "", command_id: str = "",
              payload_hash: str = "", resource_version: str = "", approval_id: str = "") -> Decision:
        """纯查询授权状态；重复调用不改变任何授权（R03）。"""
        req = _as_request(action_or_request, target, risk=risk, task_id=task_id,
                          command_id=command_id, payload_hash=payload_hash,
                          resource_version=resource_version, approval_id=approval_id)
        with self._lock:
            if req.approval_id and req.approval_id in self._revoked_approvals:
                return Decision(DENY, "授权已撤销", req.approval_id)
            key = self._key(req.action, req.target)
            if key in self._revoked_keys and not req.approval_id:
                return Decision(DENY, "授权已撤销")
            g = self._grants.get(key)
            if g is not None and g.approved and not g.consumed:
                if req.approval_id and g.approval_id != req.approval_id:
                    return Decision(APPROVAL_REQUIRED, "授权身份不匹配")
                if g.approval_id and g.approval_id in self._revoked_approvals:
                    return Decision(DENY, "授权已撤销")
                if g.expires_at is not None and time.time() > g.expires_at:
                    return Decision(APPROVAL_REQUIRED, "授权已过期", g.approval_id)
                if req.task_id and g.task_id and g.task_id != req.task_id:
                    return Decision(APPROVAL_REQUIRED, "授权任务不匹配", g.approval_id)
                if req.command_id and g.command_id and g.command_id != req.command_id:
                    return Decision(APPROVAL_REQUIRED, "授权命令不匹配", g.approval_id)
                if req.payload_hash and g.payload_hash and g.payload_hash != req.payload_hash:
                    return Decision(APPROVAL_REQUIRED, "授权参数不匹配", g.approval_id)
                if req.resource_version and g.resource_version and g.resource_version != req.resource_version:
                    return Decision(APPROVAL_REQUIRED, "资源版本不匹配", g.approval_id)
                return Decision(ALLOW, "已授权", g.approval_id)
            if req.action == "read" and req.target and self._in_workspace(req.target):
                return Decision(ALLOW, "工作区内读取")
            if req.action == "observe":
                c = self._observe_consent
                if c and (not c.get("app") or c["app"] == req.target) and (
                        c.get("until") is None or time.time() < c["until"]):
                    return Decision(ALLOW, "主动观察已授权")
                return Decision(APPROVAL_REQUIRED, "主动观察需单独授权")
            if req.action in SAFE_ACTIONS:
                return Decision(ALLOW, "只读/计算")
            if req.action in APPROVAL_ACTIONS:
                return Decision(APPROVAL_REQUIRED, f"{req.action} 需审批")
            return Decision(DENY, f"未知操作: {req.action}")

    def decide(self, action: str, target: str = "", *, risk: str = "") -> Decision:
        """兼容入口：委托纯查询 check，不再消耗一次性授权。"""
        return self.check(action, target, risk=risk)

    def hard_deny(self, action_or_request: Union[str, PermissionRequest], target: str = "",
                  *, approval_id: str = "") -> Optional[Decision]:
        """只报告原策略的**硬拒绝**（未知操作 / 已撤销的授权 id）；其余返回 None。

        与 ``check`` 的区别：``check`` 对「需审批」返回 APPROVAL_REQUIRED，
        ``hard_deny`` 只在策略明确拒绝时返回 Decision(DENY, ...)。
        任务级授权（TaskGrant）必须先看这里：**硬拒绝优先于一切**，
        任何 grant 都不得覆盖它、也不得把动作降级。
        """
        req = _as_request(action_or_request, target, approval_id=approval_id)
        with self._lock:
            if req.approval_id and req.approval_id in self._revoked_approvals:
                return Decision(DENY, "授权已撤销", req.approval_id)
            if req.action not in ALL_KNOWN_ACTIONS:
                return Decision(DENY, f"未知操作: {req.action}")
        return None

    # ── 原子保留 / 消费 ────────────────────────────────────────────
    def reserve(self, action_or_request: Union[str, PermissionRequest],
                target: str = "", **kw) -> Optional[Reservation]:
        """原子保留一次性授权；无授权或已被其他执行者保留返回 None。"""
        req = _as_request(action_or_request, target, **kw)
        with self._lock:
            dec = self.check(req)
            if dec.effect != ALLOW:
                return None
            key = self._key(req.action, req.target)
            g = self._grants.get(key)
            if g is not None and g.approved and not g.consumed:
                if g.reserved_by is not None:
                    return None
                token = uuid.uuid4().hex
                g.reserved_by = token
                return Reservation(
                    approval_id=g.approval_id, action=req.action,
                    target=self._normalize_target(req.action, req.target),
                    task_id=req.task_id, command_id=req.command_id,
                    payload_hash=req.payload_hash, token=token,
                )
            return Reservation(
                approval_id="", action=req.action,
                target=self._normalize_target(req.action, req.target),
                task_id=req.task_id, command_id=req.command_id,
                payload_hash=req.payload_hash, auto=True,
            )

    def release_reservation(self, reservation: Reservation) -> bool:
        """撤销未消费的保留（取消 / 超时），避免一次性授权被永久占用。"""
        if reservation is None or reservation.auto:
            return False
        with self._lock:
            key = self._key(reservation.action, reservation.target)
            g = self._grants.get(key)
            if g is not None and g.approval_id == reservation.approval_id and g.reserved_by == reservation.token:
                g.reserved_by = None
                return True
            return False

    def consume(self, reservation: Reservation) -> bool:
        """原子消费保留；并发竞争仅一个执行者成功返回 True。"""
        if reservation is None:
            return False
        with self._lock:
            if reservation.auto:
                return True
            key = self._key(reservation.action, reservation.target)
            g = self._grants.get(key)
            if (g is None or g.approval_id != reservation.approval_id
                    or g.reserved_by != reservation.token or g.consumed):
                return False
            if key in self._revoked_keys or g.approval_id in self._revoked_approvals:
                return False
            if g.expires_at is not None and time.time() > g.expires_at:
                return False
            g.uses += 1
            g.reserved_by = None
            if g.once:
                g.consumed = True
                self._grants.pop(key, None)
                self._by_approval.pop(g.approval_id, None)
            return True

    # ── 授权写入 / 撤销 ────────────────────────────────────────────
    def approve(self, action_or_request: Union[str, PermissionRequest], target: str = "", *,
                once: bool = True, ttl_s: Optional[float] = None, app: str = "",
                duration_s: Optional[float] = None, task_id: str = "",
                command_id: str = "", payload_hash: str = "",
                resource_version: str = "") -> str:
        req = _as_request(action_or_request, target)
        action, target = req.action, req.target
        task_id = task_id or req.task_id
        command_id = command_id or req.command_id
        payload_hash = payload_hash or req.payload_hash
        resource_version = resource_version or req.resource_version
        with self._lock:
            self._seq += 1
            aid = f"appr-{self._seq}"
            key = self._key(action, target)
            self._issued_approvals.add(aid)
            self._revoked_keys.discard(key)
            self._revoked_approvals.discard(aid)
            if action == "observe":
                self._observe_consent = {
                    "approval_id": aid,
                    "app": app or None,
                    "until": time.time() + duration_s if duration_s else None,
                }
            else:
                self._grants[key] = Grant(
                    action, self._normalize_target(action, target), once=once,
                    expires_at=time.time() + ttl_s if ttl_s else None,
                    approval_id=aid, task_id=task_id, command_id=command_id,
                    payload_hash=payload_hash, resource_version=resource_version,
                )
                self._by_approval[aid] = key
            return aid

    def on_revoke(self, callback) -> "callable":
        """登记撤销监听器（E02：权限 UI / API / Guard 共用同一撤销入口）。"""
        with self._lock:
            self._revoke_listeners.append(callback)

        def _unsub():
            with self._lock:
                if callback in self._revoke_listeners:
                    self._revoke_listeners.remove(callback)
        return _unsub

    def _notify_revoke(self, kind: str, value: str) -> None:
        # 在 policy 锁外通知监听器，避免与监听器内部锁形成锁顺序反转
        with self._lock:
            cbs = list(self._revoke_listeners)
        for cb in cbs:
            try:
                cb(kind, value)
            except Exception:
                pass

    def is_revoked(self, approval_id: str = "", action: str = "",
                  target: str = "") -> bool:
        """查询某 approval_id 或 action+target 是否已被撤销（E02 原子准入核对）。"""
        with self._lock:
            if approval_id and approval_id in self._revoked_approvals:
                return True
            if action and self._key(action, target) in self._revoked_keys:
                return True
        return False

    def revoke(self, approval_id_or_action: str, target: str = "") -> None:
        """按 approval_id 撤销；兼容旧的 revoke(action, target)。通知全部订阅者。"""
        revoked_ids = []
        with self._lock:
            aid = approval_id_or_action
            # E02：已消费的一次性授权仍可通过 approval_id 撤销（加入撤销集并通知监听）
            if aid in self._issued_approvals and aid not in self._by_approval:
                self._revoked_approvals.add(aid)
                revoked_ids = [aid]
            elif aid in self._by_approval:
                key = self._by_approval.pop(aid)
                self._grants.pop(key, None)
                self._revoked_approvals.add(aid)
                revoked_ids = [aid]
            else:
                key = self._key(aid, target)
                g = self._grants.pop(key, None)
                if g is not None and g.approval_id:
                    self._by_approval.pop(g.approval_id, None)
                    self._revoked_approvals.add(g.approval_id)
                    revoked_ids.append(g.approval_id)
                self._revoked_keys.add(key)
                if aid == "observe":
                    self._observe_consent = None
        for rid in revoked_ids:
            self._notify_revoke("approval_id", rid)
        self._notify_revoke("action", f"{aid}\x00{target}")

    def clear_history(self) -> None:
        """清除历史授权记录（隐私入口）：同时视为撤销所有当前活跃授权。"""
        with self._lock:
            active_aids = [g.approval_id for g in self._grants.values() if g.approval_id]
            self._revoked_approvals.update(a for a in active_aids if a)
            self._grants.clear()
            self._by_approval.clear()
            self._observe_consent = None
        for aid in active_aids:
            self._notify_revoke("approval_id", aid)
        self._notify_revoke("clear", "")
