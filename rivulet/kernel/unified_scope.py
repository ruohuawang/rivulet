"""浏览器会话授权服务。

设计红线（与 G1.1 / R / R2 一脉相承）：

1. ``source`` 只作**执行后端标识**，绝不成为拒绝任务授权的依据；判定依据只能是
   ``TaskScope``、已核验的 ``TrustedContext`` 与动作风险类别。
2. ``build_scope`` 不接受模型自述可信属性；必须 ``trusted_context.verified`` 为真
   且具备应用/窗口身份；浏览器还必须有受控会话与精确 origin。
3. ``authorize`` 仅接受 ``"allow_task"``；任何授权写入失败/异常一律返回 ``None``
   （禁止异常后假成功）；复用 ``TaskGrantService.create_grant`` 完成内存注册与
   持久化审计，审计只含结构化字段，绝不记录密码/敏感输入。
4. ``verify_before_dispatch`` 是撤销与派发之间的**线性化点**：与 ``revoke`` 共用
   同一把锁，撤销完成后不可能再放行任何动作。
5. 授权仅存活于当前进程内存：任务结束/撤销/过期/重启一律失效，不重启恢复。
"""
from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional

from rivulet.kernel.task_grants import (
    DEFAULT_GRANT_TTL_S, EFFECT_ALLOW, EFFECT_ASK, EFFECT_DENY,
    GRANT_STATUS_ACTIVE, MAX_GRANT_TTL_S, RISK_FREE, RISK_LOW,
    SIDE_EFFECT_FREE_KINDS, Action, ActionContext, AuthorizationDecision,
    GrantScope, TaskGrant, TaskGrantService, TrustedContext,
    normalize_origin,
)

__all__ = [
    "TaskScope",
    "ERR_SCOPE_MISMATCH", "ERR_CONTEXT_UNKNOWN", "ERR_SENSITIVE_ACTION",
    "ERR_REVOKED", "ERR_TARGET_CHANGED", "ERR_EXECUTION_UNKNOWN",
    "ERR_EXPIRED", "ERR_REPEATED_DENIAL", "ERR_GRANT_COMMIT_FAILED",
    "UnifiedGrantService",
]

ERR_SCOPE_MISMATCH = "SCOPE_MISMATCH"
ERR_CONTEXT_UNKNOWN = "CONTEXT_UNKNOWN"
ERR_SENSITIVE_ACTION = "SENSITIVE_ACTION"
ERR_REVOKED = "REVOKED"
ERR_TARGET_CHANGED = "TARGET_CHANGED"
ERR_EXECUTION_UNKNOWN = "EXECUTION_UNKNOWN"
ERR_EXPIRED = "EXPIRED"
ERR_REPEATED_DENIAL = "REPEATED_DENIAL"
ERR_GRANT_COMMIT_FAILED = "GRANT_COMMIT_FAILED"

_BACKENDS = frozenset({"browser"})
_BROWSER_BACKENDS = _BACKENDS
_ALLOW_TASK = "allow_task"

# 永不纳入任务级授权的动作（敏感/不可逆/通配）
_SENSITIVE_ACTIONS = frozenset({
    "password", "payment", "submit", "upload", "download", "file_chooser",
    "popup", "new_tab", "sensitive", "drag", "gui_input", "delete",
    "system_settings", "command", "exec", "shell", "confirm_payment",
    "account_change", "send_message", "form_submit", "*", "all",
})
_SENSITIVE_MARKERS = ("password", "passwd", "cvv", "cvc", "otp", "captcha", "payment")


@dataclass(frozen=True)
class TaskScope:
    """统一任务授权范围（契约 §2）。"""

    task_id: str
    run_id: str
    backend: str                 # "browser"
    app_identity: str = ""
    window_identity: str = ""
    allowed_apps: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()
    allowed_actions: tuple[str, ...] = ()
    allowed_resources: tuple[str, ...] = ()
    goal: str = ""
    expires_at: float = 0.0
    revision: int = 1
    session_id: str = ""


def _text(value: Any) -> str:
    try:
        return str(value or "").strip()
    except Exception:
        return ""


def _normalize_action(action: Any) -> str:
    return _text(getattr(action, "kind", action) if action is not None else "").lower()


def _ctx_window(ctx: Any, backend: str) -> str:
    window = _text(getattr(ctx, "window_identity", ""))
    if window:
        return window
    if backend in _BROWSER_BACKENDS:
        # 受控浏览器会话身份可作为窗口身份（仅用于 browser）
        session = _text(getattr(ctx, "session_id", ""))
        if session:
            return session
    return ""


def _ctx_session(ctx: Any) -> str:
    return _text(getattr(ctx, "session_id", ""))


def _ctx_origin(ctx: Any) -> str:
    raw = _text(getattr(ctx, "origin", "")) or _text(getattr(ctx, "url", ""))
    if not raw:
        return ""
    try:
        return normalize_origin(raw)
    except ValueError:
        return ""


def _is_url_like(raw: str) -> bool:
    return "://" in raw or raw.lower().startswith(("http:", "https:"))


def _norm_resource(raw: str, *, origin_only: bool) -> Optional[str]:
    text = _text(raw)
    if not text or len(text) > 2048:
        return None
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in text):
        return None
    if origin_only or _is_url_like(text):
        try:
            return normalize_origin(text)
        except ValueError:
            return None
    return text


def _target_error(scope: TaskScope, action: str, ctx: Any, target: str,
                  *, actual_origin: str) -> tuple[str, str] | None:
    """核验身份 / 会话 / origin / 资源范围 / 动作类别；命中返回 (错误码, 说明)。"""
    if scope.backend in _BROWSER_BACKENDS:
        if not scope.session_id:
            return (ERR_CONTEXT_UNKNOWN, "浏览器任务缺少受控会话绑定")
        ctx_session = _ctx_session(ctx)
        if ctx_session and ctx_session != scope.session_id:
            return (ERR_SCOPE_MISMATCH, "受控浏览器会话已改变")
        if not actual_origin:
            return (ERR_CONTEXT_UNKNOWN, "浏览器任务缺少可信精确 origin")
        allowed_origins = _origin_set(scope)
        if allowed_origins and actual_origin not in allowed_origins:
            return (ERR_TARGET_CHANGED, "实际 origin 超出授权范围（跨域或跳转）")
    app = _text(getattr(ctx, "app_identity", ""))
    window = _ctx_window(ctx, scope.backend)
    if app != scope.app_identity or window != scope.window_identity:
        return (ERR_TARGET_CHANGED, "应用或窗口身份与目标授权不一致")
    if scope.allowed_apps and app not in scope.allowed_apps:
        return (ERR_TARGET_CHANGED, "目标应用不在授权应用列表内")

    target_text = _text(target)
    if target_text and _is_url_like(target_text):
        try:
            target_origin = normalize_origin(target_text)
        except ValueError:
            return (ERR_TARGET_CHANGED, "目标 URL 非法")
        if actual_origin and target_origin != actual_origin:
            return (ERR_TARGET_CHANGED, "目标 origin 与可信上下文不一致")
        allowed_origins = _origin_set(scope)
        if allowed_origins and target_origin not in allowed_origins:
            return (ERR_SCOPE_MISMATCH, "目标 origin 不在授权资源范围内")
    elif target_text:
        resources = scope.allowed_resources
        non_origins = [r for r in resources if not _is_url_like(r)]
        if resources and non_origins and target_text not in resources:
            return (ERR_SCOPE_MISMATCH, "目标资源不在授权资源范围内")

    if action not in scope.allowed_actions:
        return (ERR_SCOPE_MISMATCH, "动作类型不在授权范围内")
    return None


def _origin_set(scope: TaskScope) -> frozenset[str]:
    origins: set[str] = set()
    for raw in (*scope.allowed_origins, *scope.allowed_resources):
        try:
            origins.add(normalize_origin(raw))
        except ValueError:
            continue
    return frozenset(origins)


def _scope_digest(scope: TaskScope) -> str:
    """拒绝记忆的 scope 摘要：只含结构化范围，不含目标自由文本。"""
    payload = {
        "task_id": scope.task_id,
        "run_id": scope.run_id,
        "backend": scope.backend,
        "app_identity": scope.app_identity,
        "window_identity": scope.window_identity,
        "allowed_apps": sorted(scope.allowed_apps),
        "allowed_origins": sorted(scope.allowed_origins),
        "allowed_actions": sorted(scope.allowed_actions),
        "allowed_resources": sorted(scope.allowed_resources),
        "revision": int(scope.revision),
        "session_id": scope.session_id,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


class _StrictAuditStore:
    """包裹 delegate.store：授权写入失败必须向上抛出，禁止假成功。

    同时把结构化审计元数据（风险类别、可信目标、决策、会话、后端、revision）
    一并写入 ``scope`` JSON，供 ``TaskGrantService._persist`` 持久化。
    """

    def __init__(self, inner: Any, records: list[dict], meta: Mapping[str, Any]):
        self.inner = inner
        self.records = records
        self.meta = meta
        self.failed = False

    def save_task_grant(self, **kwargs: Any) -> None:
        if self.inner is not None:
            try:
                self.inner.save_task_grant(**kwargs)
            except Exception:
                self.failed = True
                raise
        self.records.append({
            "event": "grant_created",
            "grant_id": _text(kwargs.get("grant_id")),
            "task_id": _text(kwargs.get("task_id")),
            "run_id": _text(kwargs.get("run_id")),
            "user_approval_id": _text(kwargs.get("user_approval_id")),
            "session_id": _text(self.meta.get("session_id")),
            "risk_category": _text(self.meta.get("risk_category")),
            "trusted_target": _text(self.meta.get("trusted_target")),
            "decision": _text(self.meta.get("decision")),
            "backend": _text(self.meta.get("backend")),
            "revision": self.meta.get("revision", 1),
            "status": _text(kwargs.get("status")),
            "expires_at": _text(kwargs.get("expires_at")),
        })

    def list_task_grants(self, **kwargs: Any) -> list[dict]:
        if self.inner is None:
            return []
        return list(self.inner.list_task_grants(**kwargs))


class UnifiedGrantService:
    """统一授权服务：一个锁保护授权注册、审计、撤销与派发前核验。"""

    def __init__(self, delegate: Optional[TaskGrantService] = None):
        self.delegate = delegate if delegate is not None else TaskGrantService()
        self._lock = threading.RLock()
        self._active: dict[tuple[str, str], TaskScope] = {}
        self._revoked: set[tuple[str, str, int]] = set()
        self._grant_ids: dict[tuple[str, str, int], str] = {}
        self._denials: dict[tuple[str, str], dict[tuple[str, str], dict]] = {}
        self._audit_records: list[dict] = []

    def _now(self) -> float:
        try:
            return float(self.delegate.now())
        except Exception:
            return time.time()

    # ── 范围构造 ───────────────────────────────────────────────
    def build_scope(self, *, task_id: str, run_id: str, backend: str,
                    trusted_context: TrustedContext,
                    actions: Iterable[str],
                    allowed_apps: Iterable[str] = (),
                    allowed_origins: Iterable[str] = (),
                    allowed_resources: Iterable[str] = (),
                    goal: str = "", ttl_s: float = DEFAULT_GRANT_TTL_S,
                    session_id: str = "", revision: int = 1) -> Optional[TaskScope]:
        """仅基于**可信上下文**构造范围；不接受任何模型自述可信属性。"""
        task_id, run_id = _text(task_id), _text(run_id)
        backend = _text(backend).lower()
        if not task_id or not run_id or backend not in _BACKENDS:
            return None
        if trusted_context is None or not bool(getattr(trusted_context, "verified", False)):
            return None
        app = _text(getattr(trusted_context, "app_identity", ""))
        window = _ctx_window(trusted_context, backend)
        if not app or not window:
            return None
        try:
            ttl = float(ttl_s)
            rev = int(revision)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(ttl) or ttl <= 0 or rev < 1:
            return None
        ttl = min(ttl, MAX_GRANT_TTL_S)

        origin_only = backend in _BROWSER_BACKENDS
        norm_origins: list[str] = []
        for raw in allowed_origins:
            norm = _norm_resource(raw, origin_only=True)
            if norm is None:
                return None
            if norm not in norm_origins:
                norm_origins.append(norm)
        norm_resources: list[str] = []
        for raw in allowed_resources:
            norm = _norm_resource(raw, origin_only=origin_only)
            if norm is None:
                return None
            if norm not in norm_resources:
                norm_resources.append(norm)

        norm_apps = tuple(dict.fromkeys(_text(a) for a in allowed_apps if _text(a)))
        if norm_apps and app not in norm_apps:
            return None

        sid = _text(session_id) or _ctx_session(trusted_context)
        if origin_only:
            # 浏览器必须有受控会话与精确 origin；缺省 origin 只能取可信上下文当前 origin
            if not sid:
                return None
            actual = _ctx_origin(trusted_context)
            if not actual:
                return None
            origins = tuple(norm_origins or (actual,))
            if actual not in _origin_set(TaskScope(
                    task_id, run_id, backend, app, window,
                    allowed_origins=origins, allowed_resources=tuple(norm_resources))):
                return None
            if not norm_resources:
                norm_resources = list(origins)
        else:
            return None

        acts = tuple(dict.fromkeys(
            _normalize_action(a) for a in actions
            if _normalize_action(a) and _normalize_action(a) not in _SENSITIVE_ACTIONS))
        if not acts:
            return None

        return TaskScope(
            task_id=task_id, run_id=run_id, backend=backend,
            app_identity=app, window_identity=window,
            allowed_apps=norm_apps, allowed_origins=origins,
            allowed_actions=acts, allowed_resources=tuple(norm_resources),
            goal=_text(goal), expires_at=self._now() + ttl,
            revision=rev, session_id=sid,
        )

    # ── 风险与敏感动作 ─────────────────────────────────────────
    @staticmethod
    def _is_sensitive(action: str, explicit: bool, ctx: Any) -> bool:
        if explicit or bool(getattr(ctx, "sensitive", False)):
            return True
        lowered = _normalize_action(action)
        if lowered in _SENSITIVE_ACTIONS:
            return True
        return any(marker in lowered for marker in _SENSITIVE_MARKERS)

    @staticmethod
    def _risk_category(scope: TaskScope) -> str:
        if scope.allowed_actions and all(a in SIDE_EFFECT_FREE_KINDS for a in scope.allowed_actions):
            return RISK_FREE
        return RISK_LOW

    @staticmethod
    def _trusted_target(scope: TaskScope) -> str:
        targets = tuple(dict.fromkeys((*scope.allowed_origins, *scope.allowed_resources)))
        return ", ".join(targets) or scope.app_identity

    def _context_error(self, scope: TaskScope, ctx: Any) -> str:
        if ctx is None or not bool(getattr(ctx, "verified", False)):
            return "缺少已核验的可信上下文"
        if not _text(getattr(ctx, "app_identity", "")) or not _ctx_window(ctx, scope.backend):
            return "可信上下文缺少应用或窗口身份"
        if scope.backend in _BROWSER_BACKENDS:
            if not _text(scope.session_id) or not _ctx_session(ctx):
                return "浏览器动作缺少受控会话身份"
            if not _ctx_origin(ctx):
                return "浏览器动作缺少可信精确 origin"
        return ""

    def _active_grant_id(self, scope: TaskScope) -> str:
        return self._grant_ids.get((scope.task_id, scope.run_id, scope.revision), "")

    def _grant_is_active(self, grant_id: str) -> bool:
        grant = self.delegate.get(grant_id)
        if grant is None or grant.status != GRANT_STATUS_ACTIVE:
            return False
        if getattr(grant, "revoked_at", None) is not None:
            return False
        if str(getattr(grant, "policy_version", "")) != str(self.delegate.policy_version):
            return False
        try:
            if not (self._now() < float(grant.expires_at)):
                return False
        except (TypeError, ValueError):
            return False
        return True

    # ── 判定 ───────────────────────────────────────────────────
    def evaluate(self, scope: TaskScope, action: str, trusted_context: TrustedContext,
                 *, target: str = "", sensitive: bool = False,
                 action_id: str = "") -> AuthorizationDecision:
        """按 TaskScope / 可信上下文 / 风险类别判定；不因 ``source`` 拒绝。"""
        action = _normalize_action(action)
        with self._lock:
            if (not isinstance(scope, TaskScope) or not scope.task_id or not scope.run_id
                    or scope.backend not in _BACKENDS or scope.revision < 1):
                return AuthorizationDecision(
                    EFFECT_DENY, f"{ERR_SCOPE_MISMATCH}: 任务授权范围无效", "", action_id)

            ctx_err = self._context_error(scope, trusted_context)
            if ctx_err:
                return AuthorizationDecision(
                    EFFECT_DENY, f"{ERR_CONTEXT_UNKNOWN}: {ctx_err}", "", action_id)

            if self._is_sensitive(action, sensitive, trusted_context):
                return AuthorizationDecision(
                    EFFECT_DENY,
                    f"{ERR_SENSITIVE_ACTION}: 敏感动作不纳入任务级授权，需独立单次确认",
                    "", action_id)

            if not (scope.expires_at > self._now()):
                return AuthorizationDecision(
                    EFFECT_DENY, f"{ERR_EXPIRED}: 任务授权已过期", "", action_id)

            key = (scope.task_id, scope.run_id)
            active = self._active.get(key)
            if (scope.task_id, scope.run_id, scope.revision) in self._revoked:
                return AuthorizationDecision(
                    EFFECT_DENY, f"{ERR_REVOKED}: 任务授权已撤销", "", action_id)
            denied = self.denial_reason(scope, action)
            if denied:
                return AuthorizationDecision(
                    EFFECT_DENY, f"{ERR_REPEATED_DENIAL}: {denied}", "", action_id)
            if active is None:
                # 尚未授权：应走用户审批，而非误报撤销/拒绝
                return AuthorizationDecision(
                    EFFECT_ASK, "需用户显式确认 allow_task 后方可派发", "", action_id)
            if active != scope:
                return AuthorizationDecision(
                    EFFECT_DENY,
                    f"{ERR_SCOPE_MISMATCH}: 授权 revision/范围不匹配"
                    f"（当前 {active.revision}，传入 {scope.revision}）",
                    "", action_id)

            bounds = _target_error(scope, action, trusted_context, target,
                                   actual_origin=_ctx_origin(trusted_context))
            if bounds is not None:
                return AuthorizationDecision(
                    EFFECT_DENY, f"{bounds[0]}: {bounds[1]}", "", action_id)

            grant_id = self._active_grant_id(scope)
            if not grant_id or not self._grant_is_active(grant_id):
                return AuthorizationDecision(
                    EFFECT_ASK, "需用户显式确认 allow_task 后方可派发", "", action_id)
            return AuthorizationDecision(
                EFFECT_ALLOW, "统一任务授权已生效且范围匹配", grant_id, action_id)

    # ── 授权写入 ───────────────────────────────────────────────
    def authorize(self, scope: TaskScope, explicit_user_decision: str,
                  *, user_approval_id: str = "") -> Optional[TaskGrant]:
        """仅接受 ``allow_task``；写失败/异常一律返回 None（禁止假成功）。"""
        if _text(explicit_user_decision) != _ALLOW_TASK:
            return None
        with self._lock:
            if (not isinstance(scope, TaskScope) or not scope.task_id or not scope.run_id
                    or scope.backend not in _BACKENDS or scope.revision < 1):
                return None
            if not (scope.expires_at > self._now()):
                return None
            key = (scope.task_id, scope.run_id)
            current = self._active.get(key)
            if (scope.task_id, scope.run_id, scope.revision) in self._revoked:
                return None
            if current is not None and current.revision != scope.revision:
                return None
            if current is not None and current != scope:
                return None

            risk = self._risk_category(scope)
            trusted_target = self._trusted_target(scope)
            audit_meta = {
                "session_id": scope.session_id,
                "risk_category": risk,
                "trusted_target": trusted_target,
                "decision": _ALLOW_TASK,
                "backend": scope.backend,
                "revision": scope.revision,
            }
            grant_scope = GrantScope(
                app_identity=scope.app_identity,
                window_identity=scope.window_identity,
                actions=frozenset(scope.allowed_actions),
                resources=tuple(dict.fromkeys((*scope.allowed_origins, *scope.allowed_resources))),
                goal_category=scope.goal or scope.backend,
                backend=scope.backend,
                revision=scope.revision,
                _audit=audit_meta,
            )
            context = ActionContext(
                task_id=scope.task_id, run_id=scope.run_id,
                action_id="allow_task", action="task_scope",
                target=trusted_target,
                trusted_app=scope.app_identity,
                trusted_window=scope.window_identity,
                goal_category=scope.goal or scope.backend,
                session_id=scope.session_id,
                grant_service=self.delegate,
            )
            action = Action(kind="task_scope", target=trusted_target,
                            detail="统一任务级授权")
            ttl_s = max(0.0, scope.expires_at - self._now())

            orig_store = getattr(self.delegate, "store", None)
            strict_store = _StrictAuditStore(orig_store, self._audit_records, audit_meta)
            try:
                setattr(self.delegate, "store", strict_store)
                grant = self.delegate.create_grant(
                    context, action, user_approval_id=_text(user_approval_id),
                    ttl_s=ttl_s, scope=grant_scope, session_id=scope.session_id,
                    backend=scope.backend, revision=scope.revision)
            except Exception:
                return None
            finally:
                try:
                    setattr(self.delegate, "store", orig_store)
                except Exception:
                    pass

            if grant is None or not getattr(grant, "grant_id", ""):
                return None
            if strict_store.failed:
                try:
                    self.delegate.revoke(grant.grant_id, reason=ERR_GRANT_COMMIT_FAILED)
                except Exception:
                    pass
                return None
            if (grant.task_id != scope.task_id or grant.run_id != scope.run_id
                    or getattr(grant.scope, "backend", "") != scope.backend
                    or getattr(grant, "revision", 1) != scope.revision):
                return None

            # 同一 revision 重新授权时，先撤销旧 grant，保证仅一个 active grant
            old_id = self._active_grant_id(scope)
            if old_id and old_id != grant.grant_id:
                try:
                    self.delegate.revoke(old_id, reason="同一 revision 重新授权")
                except Exception:
                    pass
            self._active[key] = scope
            self._grant_ids[(scope.task_id, scope.run_id, scope.revision)] = grant.grant_id
            self._denials.pop(key, None)
            return grant

    # ── 撤销 / 活动范围 ────────────────────────────────────────
    def revoke(self, task_id: str, run_id: str, revision: int,
               reason: str = "") -> bool:
        """撤销匹配 revision 的活动授权；revision 不匹配返回 False 且不撤销。"""
        task_id, run_id = _text(task_id), _text(run_id)
        try:
            rev = int(revision)
        except (TypeError, ValueError):
            return False
        with self._lock:
            key = (task_id, run_id)
            scope = self._active.get(key)
            if scope is None or scope.revision != rev:
                return False
            self._active.pop(key, None)
            self._revoked.add((task_id, run_id, rev))
            grant_id = self._grant_ids.pop((task_id, run_id, rev), "")
            if grant_id:
                try:
                    self.delegate.revoke(grant_id, reason=reason)
                except Exception:
                    pass
            # 清理 delegate 中同任务/run/revision 的其他活动 grant
            try:
                for grant in self.delegate.list_grants(task_id=task_id, run_id=run_id,
                                                       active_only=True):
                    if (getattr(grant, "revision", 1) == rev
                            or getattr(grant.scope, "revision", 1) == rev):
                        self.delegate.revoke(grant.grant_id, reason=reason)
            except Exception:
                pass
            self._audit_records.append({
                "event": ERR_REVOKED,
                "grant_id": grant_id,
                "task_id": task_id,
                "run_id": run_id,
                "revision": rev,
                "backend": scope.backend,
                "decision": "revoke",
            })
            return True

    def active_scope(self, task_id: str, run_id: str) -> Optional[TaskScope]:
        with self._lock:
            key = (_text(task_id), _text(run_id))
            scope = self._active.get(key)
            if scope is None:
                return None
            if not (scope.expires_at > self._now()):
                self._active.pop(key, None)
                self._revoked.add((scope.task_id, scope.run_id, scope.revision))
                grant_id = self._grant_ids.pop(
                    (scope.task_id, scope.run_id, scope.revision), "")
                if grant_id:
                    try:
                        self.delegate.revoke(grant_id, reason=ERR_EXPIRED)
                    except Exception:
                        pass
                return None
            return scope

    # ── 派发前线性化点 ─────────────────────────────────────────
    def verify_before_dispatch(self, grant_id: str, scope: TaskScope,
                               trusted_context: TrustedContext, action: str,
                               *, target: str = "", sensitive: bool = False,
                               action_id: str = "") -> tuple[bool, str]:
        """与 ``revoke`` 共享锁：撤销完成后不可能再返回 True。"""
        try:
            return self._verify_locked(grant_id, scope, trusted_context, action,
                                       target=target, sensitive=sensitive,
                                       action_id=action_id)
        except Exception as exc:
            return (False, f"{ERR_EXECUTION_UNKNOWN}: 派发前核验异常（{type(exc).__name__}）")

    def _verify_locked(self, grant_id: str, scope: TaskScope,
                       trusted_context: TrustedContext, action: str,
                       *, target: str, sensitive: bool,
                       action_id: str) -> tuple[bool, str]:
        with self._lock:
            gid = _text(grant_id)
            if not gid:
                return (False, f"{ERR_REVOKED}: 缺少任务授权标识")
            if not (scope.expires_at > self._now()):
                return (False, f"{ERR_EXPIRED}: 任务授权已过期")
            if not self._grant_is_active(gid):
                grant = self.delegate.get(gid)
                if grant is not None and not (self._now() < float(grant.expires_at)):
                    return (False, f"{ERR_EXPIRED}: 任务授权已过期")
                return (False, f"{ERR_REVOKED}: 任务授权已撤销/不存在")
            grant = self.delegate.get(gid)
            if (grant is None or grant.task_id != scope.task_id
                    or grant.run_id != scope.run_id
                    or getattr(grant, "revision", 1) != scope.revision
                    or getattr(grant.scope, "backend", "") != scope.backend):
                return (False, f"{ERR_SCOPE_MISMATCH}: 授权与当前任务/run/revision 不匹配")
            if scope.backend in _BROWSER_BACKENDS:
                ctx_session = _ctx_session(trusted_context)
                if (not scope.session_id or not _text(grant.session_id)
                        or grant.session_id != scope.session_id
                        or (ctx_session and ctx_session != scope.session_id)):
                    return (False, f"{ERR_CONTEXT_UNKNOWN}: 受控浏览器会话不匹配")

            decision = self.evaluate(scope, action, trusted_context,
                                     target=target, sensitive=sensitive,
                                     action_id=action_id)
            if not decision.allowed or decision.grant_id != gid:
                return (False, decision.reason or f"{ERR_EXECUTION_UNKNOWN}: 派发前核验失败")
            return (True, "统一任务授权派发前核验通过")

    # ── 拒绝记忆（scope 摘要 + action）─────────────────────────
    def record_denial(self, scope: TaskScope, action: str, reason: str) -> None:
        if not isinstance(scope, TaskScope):
            return
        key = (scope.task_id, scope.run_id)
        sig = (_scope_digest(scope), _normalize_action(action))
        with self._lock:
            self._denials.setdefault(key, {})[sig] = {
                "reason": _text(reason) or "用户拒绝",
                "at": self._now(),
            }

    def denial_reason(self, scope: TaskScope, action: str) -> str:
        if not isinstance(scope, TaskScope):
            return ""
        sig = (_scope_digest(scope), _normalize_action(action))
        with self._lock:
            info = self._denials.get((scope.task_id, scope.run_id), {}).get(sig)
        if not info:
            return ""
        return f"同类动作此前已被拒绝（{info.get('reason') or '用户拒绝'}），不再重复申请审批"

    def to_dialog_scope(self, scope: TaskScope) -> dict:
        """输出 ApprovalDialog 所需的结构化展示范围（不含敏感输入）。"""
        remaining = max(0.0, float(scope.expires_at) - self._now())
        minutes = min(30, max(1, int(math.ceil(remaining / 60.0))
                              if remaining > 0 else int(DEFAULT_GRANT_TTL_S / 60)))
        resources = list(dict.fromkeys((*scope.allowed_origins, *scope.allowed_resources)))
        return {
            "app_identity": scope.app_identity,
            "window_identity": scope.window_identity,
            "actions": sorted(scope.allowed_actions),
            "resources": resources,
            "goal_category": scope.goal or scope.backend,
            "ttl_minutes": minutes,
            "backend": scope.backend,
            "revision": int(scope.revision),
        }

    def audit_records(self) -> list[dict]:
        with self._lock:
            return [dict(row) for row in self._audit_records]
