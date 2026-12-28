"""任务级授权（G1.1 C）：TaskGrant / GrantScope / AuthorizationDecision / evaluate_action。

安全模型（硬性约束，缺一不可）：

1. 判定顺序固定：**原硬拒绝 → 可信上下文校验 → 风险分类 → 有效 grant 匹配 → 单次审批**。
   原硬拒绝优先于一切；grant 永远不能覆盖硬拒绝，也不得把高风险动作降级为低风险。
2. **纯桌面截图、坐标、窗口标题、模型自述的 URL、页面文字都不是权限证据**。
   只有可信浏览器 / 无障碍接口提供的「窗口身份、实际 URL、控件语义」才可作为
   站点级授权的依据；缺少可信接口时，任务级授权只覆盖**无副作用动作**
   （滚动 / 指针移动），绝不把「整个浏览器进程内的所有点击与输入」自动放行。
3. 授权绑定 task_id + run_id + 应用身份 + 窗口身份 + 资源范围 + 有限时长；
   进程重启、run 结束/取消、权限撤销、策略版本改变、窗口切换一律失效。
4. 高风险动作（密码、验证码、敏感提交、上传/下载、购买、账户变更、文件删除、
   系统设置、命令执行）**永不被 grant 覆盖**，一律走独立审批或原策略禁止。
5. 拒绝必须可诊断：同一任务内同一被拒绝范围**不再重复弹窗**（0 次自动重试），
   但允许真正不同的安全替代方案；扩大范围必须由用户主动授权。

本模块不触碰 UI、不新增浏览器扩展、不暴露远程调试、不访问用户浏览器私密数据。
"""
from __future__ import annotations

import math
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Optional
from urllib.parse import urlsplit

from rivulet.kernel.permissions import PermissionPolicy

__all__ = [
    "POLICY_VERSION",
    "EFFECT_ALLOW", "EFFECT_ASK", "EFFECT_DENY",
    "GRANT_STATUS_ACTIVE", "GRANT_STATUS_EXPIRED", "GRANT_STATUS_REVOKED",
    "GRANT_STATUS_CONSUMED", "GRANT_STATUS_SUPERSEDED",
    "RISK_OBSERVE", "RISK_FREE", "RISK_LOW", "RISK_MEDIUM", "RISK_HIGH",
    "SIDE_EFFECT_FREE_KINDS", "STATEFUL_KINDS", "NEVER_GRANTABLE_KINDS",
    "DEFAULT_GRANT_TTL_S", "MAX_GRANT_TTL_S",
    "Action", "ActionContext", "AuthorizationDecision", "GrantScope",
    "TaskGrant", "TaskGrantService", "TrustedContext",
    "classify_action", "evaluate_action", "normalize_origin", "origin_matches",
    "probe_foreground_window", "set_foreground_probe",
]

# 策略版本：变更后所有既有 grant 立即失效（scope 语义变化必须升版本）
POLICY_VERSION = "g11-c-grants/1"

# ── 决策 effect（契约 §3：allow | ask | deny）───────────────────────────
EFFECT_ALLOW = "allow"
EFFECT_ASK = "ask"
EFFECT_DENY = "deny"

# ── grant 状态 ─────────────────────────────────────────────────────────
GRANT_STATUS_ACTIVE = "active"
GRANT_STATUS_EXPIRED = "expired"
GRANT_STATUS_REVOKED = "revoked"
GRANT_STATUS_CONSUMED = "consumed"
GRANT_STATUS_SUPERSEDED = "superseded"

# ── 风险分类 ───────────────────────────────────────────────────────────
RISK_OBSERVE = "observe"   # 观察/等待：沿用原策略
RISK_FREE = "free"         # 无副作用（滚动 / 指针移动）
RISK_LOW = "low"           # 已验证目标内的安全动作
RISK_MEDIUM = "medium"     # 无法确认安全 / 上下文不一致
RISK_HIGH = "high"         # 敏感或不可逆：grant 永不覆盖

# 无副作用动作：不会改变远端或本机状态，可在任务级授权内复用
SIDE_EFFECT_FREE_KINDS = frozenset({"scroll", "move"})
# 有状态动作：必须有可信控件语义才可能被 grant 覆盖
STATEFUL_KINDS = frozenset({"click", "type", "key"})
# 永不被 grant 覆盖（拖拽可能拖放文件 / 触发上传）
NEVER_GRANTABLE_KINDS = frozenset({"drag"})

# 默认 10 分钟；用户明确要求延长时上限 30 分钟，且始终限时
DEFAULT_GRANT_TTL_S = 600.0
MAX_GRANT_TTL_S = 1800.0

_MAX_URL_LEN = 2048
_CONTROL_CHARS = frozenset(chr(c) for c in range(0x20)) | {"\x7f"}
_ENCODED_CONTROL_RE = re.compile(r"%(?:0[0-9A-Fa-f]|1[0-9A-Fa-f]|7[Ff])")
# 规范化后主机名只允许字母/数字/连字符/点（IPv6 字面量另行处理）
_HOST_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*$")


# ── URL 规范化 ─────────────────────────────────────────────────────────
def normalize_origin(raw: str) -> str:
    """把 URL 规范化为 origin 字符串 ``scheme://host:port``。

    只接受 http/https；拒绝控制字符（含百分号编码）、userinfo、反斜杠、
    空主机与非法端口；主机名做 IDNA 规范化（A-label，小写）。
    子域名、跨站跳转与不同端口都会得到**不同**的 origin，故不自动继承。

    失败抛 :class:`ValueError`（调用方必须把异常当作「不可信」处理）。
    """
    if not isinstance(raw, str):
        raise ValueError("URL 必须是字符串")
    text = raw.strip()
    if not text:
        raise ValueError("URL 为空")
    if len(text) > _MAX_URL_LEN:
        raise ValueError("URL 过长")
    for ch in text:
        if ch in _CONTROL_CHARS:
            raise ValueError("URL 含控制字符")
    if "\\" in text:
        raise ValueError("URL 含反斜杠")
    if _ENCODED_CONTROL_RE.search(text):
        raise ValueError("URL 含编码控制字符")
    try:
        parts = urlsplit(text)
    except ValueError as exc:  # pragma: no cover - urlsplit 极少抛错
        raise ValueError(f"URL 解析失败: {exc}") from exc
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"不支持的 scheme: {scheme or '(空)'}")
    if "@" in parts.netloc:
        raise ValueError("URL 含 userinfo")
    try:
        host = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"URL 主机/端口非法: {exc}") from exc
    if not host:
        raise ValueError("URL 缺少主机名")
    if any(ch.isspace() for ch in host):
        raise ValueError("主机名含空白字符")
    if ":" in host:
        # IPv6 字面量：保持方括号形式
        host_norm = f"[{host.lower()}]"
    else:
        try:
            host_norm = host.encode("idna").decode("ascii").lower()
        except Exception as exc:
            raise ValueError(f"主机名 IDNA 规范化失败: {exc}") from exc
    if not _HOST_RE.match(host_norm):
        raise ValueError(f"主机名字符非法: {host_norm}")
    if len(host_norm) > 253:
        raise ValueError("主机名过长")
    if port is None:
        port = 443 if scheme == "https" else 80
    if not (0 < int(port) < 65536):
        raise ValueError(f"端口非法: {port}")
    return f"{scheme}://{host_norm}:{int(port)}"


def origin_matches(scope_resource: str, candidate: str) -> bool:
    """授权资源范围与候选 URL 是否**精确**同源。

    子域名、跨站跳转、不同端口一律不匹配（默认不自动继承）。
    任一侧无法规范化时返回 False（不降级为「宽松匹配」）。
    """
    if not scope_resource or not candidate:
        return False
    try:
        a = normalize_origin(scope_resource)
        b = normalize_origin(candidate)
    except ValueError:
        return False
    return a == b


# ── 数据结构 ───────────────────────────────────────────────────────────
@dataclass(frozen=True, init=False)
class GrantScope:
    """任务级授权的范围（契约 §3）。

    - ``app_identity`` / ``window_identity``：进程与窗口的可信身份；
    - ``actions``：被授权的操作集合（动作类型）；
    - ``resources``：可验证的域名/资源范围（已规范化的 origin）；
      为空表示**不覆盖任何有状态动作**，仅覆盖无副作用动作；
    - ``goal_category``：任务目标类别。

    G1.1-R3 向后兼容追加 ``backend`` / ``revision``（不作为 dataclass fields，
    以保持 G1.1 契约的字段列表不变）；``_audit`` 仅承载结构化审计元数据，
    绝不承载密码或用户输入文本。
    """

    app_identity: str = ""
    window_identity: str = ""
    actions: frozenset[str] = frozenset()
    resources: tuple[str, ...] = ()
    goal_category: str = ""

    backend = ""
    revision = 1
    _audit = None

    def __init__(self, app_identity: str = "", window_identity: str = "",
                 actions: Iterable[str] = frozenset(),
                 resources: Iterable[str] = (),
                 goal_category: str = "", *, backend: str = "",
                 revision: int = 1, _audit: Optional[Mapping[str, Any]] = None):
        object.__setattr__(self, "app_identity", str(app_identity or ""))
        object.__setattr__(self, "window_identity", str(window_identity or ""))
        object.__setattr__(self, "actions", frozenset(str(a) for a in (actions or ())))
        object.__setattr__(self, "resources", tuple(str(r) for r in (resources or ())))
        object.__setattr__(self, "goal_category", str(goal_category or ""))
        object.__setattr__(self, "backend", str(backend or ""))
        try:
            object.__setattr__(self, "revision", int(revision))
        except (TypeError, ValueError):
            object.__setattr__(self, "revision", 1)
        object.__setattr__(self, "_audit", dict(_audit) if _audit else None)

    _BASE_DICT_KEYS = frozenset({
        "app_identity", "window_identity", "actions", "resources", "goal_category",
        "backend", "revision",
    })

    def to_dict(self) -> dict:
        data = {
            "app_identity": self.app_identity,
            "window_identity": self.window_identity,
            "actions": sorted(self.actions),
            "resources": list(self.resources),
            "goal_category": self.goal_category,
            "backend": self.backend,
            "revision": self.revision,
        }
        if self._audit:
            data.update(self._audit)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "GrantScope":
        try:
            revision = int(data.get("revision") or 1)
        except (TypeError, ValueError):
            revision = 1
        extras = {k: v for k, v in data.items() if k not in cls._BASE_DICT_KEYS}
        return cls(
            app_identity=str(data.get("app_identity") or ""),
            window_identity=str(data.get("window_identity") or ""),
            actions=frozenset(str(a) for a in (data.get("actions") or ())),
            resources=tuple(str(r) for r in (data.get("resources") or ())),
            goal_category=str(data.get("goal_category") or ""),
            backend=str(data.get("backend") or ""),
            revision=revision,
            _audit=extras or None,
        )


@dataclass(frozen=True)
class TaskGrant:
    """一次任务级授权（契约 §3）。

    ``user_approval_id`` 是用户批准它的那一次单次审批 id：权限被撤销时该授权
    立即失效（联动 revoke）。
    """

    grant_id: str
    task_id: str
    run_id: str
    scope: GrantScope
    created_at: float
    expires_at: float
    revoked_at: Optional[float]
    policy_version: str
    status: str
    user_approval_id: str = ""
    session_id: str = ""
    backend: str = ""
    revision: int = 1

    @property
    def active(self) -> bool:
        return self.status == GRANT_STATUS_ACTIVE

    def to_dict(self) -> dict:
        return {
            "grant_id": self.grant_id,
            "task_id": self.task_id,
            "run_id": self.run_id,
            "scope": self.scope.to_dict(),
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "revoked_at": self.revoked_at,
            "policy_version": self.policy_version,
            "status": self.status,
            "user_approval_id": self.user_approval_id,
            "session_id": self.session_id,
            "backend": self.backend,
            "revision": self.revision,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TaskGrant":
        scope = data.get("scope")
        if isinstance(scope, GrantScope):
            scope_obj = scope
        elif isinstance(scope, Mapping):
            scope_obj = GrantScope.from_dict(scope)
        else:
            scope_obj = GrantScope()
        revoked_at = data.get("revoked_at")
        try:
            revision = int(data.get("revision") or 1)
        except (TypeError, ValueError):
            revision = 1
        return cls(
            grant_id=str(data.get("grant_id") or ""),
            task_id=str(data.get("task_id") or ""),
            run_id=str(data.get("run_id") or ""),
            scope=scope_obj,
            created_at=float(data.get("created_at") or 0.0),
            expires_at=float(data.get("expires_at") or 0.0),
            revoked_at=float(revoked_at) if revoked_at not in (None, "") else None,
            policy_version=str(data.get("policy_version") or POLICY_VERSION),
            status=str(data.get("status") or GRANT_STATUS_ACTIVE),
            user_approval_id=str(data.get("user_approval_id") or ""),
            session_id=str(data.get("session_id") or ""),
            backend=str(data.get("backend") or ""),
            revision=revision,
        )


@dataclass(frozen=True)
class AuthorizationDecision:
    """授权判定结果（契约 §3）。"""

    effect: str
    reason: str = ""
    grant_id: str = ""
    action_id: str = ""

    @property
    def allowed(self) -> bool:
        return self.effect == EFFECT_ALLOW


@dataclass(frozen=True)
class Action:
    """被判定的一次具体动作。

    ``kind`` 是动作类型（click/scroll/type/key/move/drag）；``target`` 是目标描述；
    ``detail`` 是人类可读摘要（用于审批绑定与拒绝诊断）；``payload`` 是动作参数
    （例如地址栏输入的 URL 原文）。**坐标不是权限证据**，仅作诊断信息。
    """

    kind: str = ""
    target: str = ""
    detail: str = ""
    risk: str = ""
    payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TrustedContext:
    """可信上下文（由可信浏览器 / 无障碍接口提供）。

    只有 ``verified=True`` 的来源才允许被当作权限证据；``url`` 必须是接口
    读到的**实际**地址，而不是模型声称的地址。
    """

    app_identity: str = ""
    window_identity: str = ""
    url: str = ""
    control_identity: str = ""
    sensitive: bool = False
    verified: bool = False


@dataclass(frozen=True)
class ActionContext:
    """一次判定的上下文（契约 §3）。

    ``trusted_app`` / ``trusted_window`` 是可信的应用与窗口身份；
    ``trusted_url`` 只有在可信接口提供时才有值；``foreground_window`` 是判定时刻
    的前台窗口，用于发现「观察与执行之间切换了窗口」。
    """

    task_id: str = ""
    run_id: str = ""
    action_id: str = ""
    action: str = ""
    target: str = ""
    trusted_app: str = ""
    trusted_window: str = ""
    trusted_url: str = ""
    foreground_window: str = ""
    goal_category: str = ""
    policy_version: str = POLICY_VERSION
    semantic_verified: bool = False
    control_identity: str = ""
    sensitive: bool = False
    origin: str = ""
    grant_service: Optional[Any] = None
    session_id: str = ""


# ── 前台窗口探测（只读；非 Windows 或失败时返回空）────────────────────
def _default_foreground_probe() -> tuple[str, str]:
    if os.name != "nt":
        return ("", "")
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.GetForegroundWindow.restype = wintypes.HWND
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            return ("", "")
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        app = ""
        try:
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.QueryFullProcessImageNameW.argtypes = [
                wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                ctypes.POINTER(wintypes.DWORD)]
            handle = kernel32.OpenProcess(0x1000, False, pid.value)
            if handle:
                try:
                    buf = ctypes.create_unicode_buffer(1024)
                    size = wintypes.DWORD(len(buf))
                    if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                        app = os.path.basename(buf.value or "")
                finally:
                    kernel32.CloseHandle(handle)
        except Exception:
            app = ""
        return (f"hwnd:{hwnd}", app)
    except Exception:
        return ("", "")


_foreground_probe: Callable[[], tuple[str, str]] = _default_foreground_probe


def set_foreground_probe(fn: Callable[[], tuple[str, str]]) -> None:
    """替换前台窗口探测（测试 / 平台适配用）。"""
    global _foreground_probe
    _foreground_probe = fn


def probe_foreground_window() -> tuple[str, str]:
    """返回 ``(window_identity, app_identity)``；失败返回 ``("", "")``。

    仅用于**发现窗口切换**，不用于推断域名或控件语义。
    """
    try:
        return _foreground_probe()
    except Exception:
        return ("", "")


# ── 风险分类 ───────────────────────────────────────────────────────────
def classify_action(context: ActionContext, action: Action) -> tuple[str, str]:
    """把动作归入风险档位，返回 ``(risk, reason)``。

    判定依据只允许来自**可信接口**或动作自身的**结构性**信息（动作类型）；
    绝不使用 OCR、窗口标题、模型自述 URL、坐标或页面文字推断安全。
    """
    kind = (action.kind or "").strip().lower()
    if not kind:
        return (RISK_MEDIUM, "动作类型未知，无法确认安全")
    if kind in NEVER_GRANTABLE_KINDS:
        return (RISK_HIGH, "拖拽可能拖放文件或触发上传，不纳入任务级授权")
    if context.sensitive:
        return (RISK_HIGH, "敏感控件（密码 / 验证码 / 支付 / 账户）不纳入任务级授权")
    if kind in SIDE_EFFECT_FREE_KINDS:
        return (RISK_FREE, "无副作用动作（滚动 / 指针移动）")
    if kind in STATEFUL_KINDS:
        if not context.semantic_verified:
            return (RISK_MEDIUM, "缺少可信控件语义，无法确认该点击/输入安全")
        if not context.control_identity:
            return (RISK_MEDIUM, "缺少可验证的控件身份")
        if not context.origin:
            return (RISK_MEDIUM, "缺少可验证的目标资源范围（域名）")
        return (RISK_LOW, "已验证目标内的安全动作")
    return (RISK_MEDIUM, f"未登记的动作类型: {kind}")


def _risk_class(risk: str) -> str:
    """拒绝签名的风险类别：只有「无副作用」与「有状态/高风险」是本质区别。

    有状态动作（含已验证的低风险动作）共享同一签名——改写动作名或变换坐标
    不得绕过拒绝；只有换成无副作用动作（滚动）才是真正不同的安全替代方案。
    """
    if risk == RISK_HIGH:
        return "high"
    if risk in (RISK_MEDIUM, RISK_LOW):
        return "stateful"
    return "free"


def _iso(ts: Optional[float]) -> str:
    if ts is None:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()
    except Exception:
        return ""


def _with_status(grant: TaskGrant, status: str,
                 revoked_at: Optional[float] = None) -> TaskGrant:
    return TaskGrant(
        grant_id=grant.grant_id, task_id=grant.task_id, run_id=grant.run_id,
        scope=grant.scope, created_at=grant.created_at, expires_at=grant.expires_at,
        revoked_at=revoked_at if revoked_at is not None else grant.revoked_at,
        policy_version=grant.policy_version, status=status,
        user_approval_id=grant.user_approval_id,
        session_id=grant.session_id,
        backend=getattr(grant, "backend", ""),
        revision=getattr(grant, "revision", 1),
    )


# ── 服务 ───────────────────────────────────────────────────────────────
class TaskGrantService:
    """任务级授权的注册表与判定服务。

    - 内存注册表是**唯一可执行**授权来源；持久化仅用于审计，
      进程重启**不恢复**任何可执行授权；
    - 授权绑定 task_id + run_id + 窗口身份 + 范围 + 时限；
    - 撤销、过期、策略版本变化、run 结束/取消都会让授权立即失效。
    """

    def __init__(self, *, store: Optional[Any] = None,
                 policy: Optional[PermissionPolicy] = None,
                 policy_version: str = POLICY_VERSION,
                 clock: Optional[Callable[[], float]] = None,
                 default_ttl_s: float = DEFAULT_GRANT_TTL_S,
                 max_ttl_s: float = MAX_GRANT_TTL_S):
        self.store = store
        self.policy = policy
        self.policy_version = str(policy_version or POLICY_VERSION)
        self.default_ttl_s = max(1.0, float(default_ttl_s))
        self.max_ttl_s = max(self.default_ttl_s, float(max_ttl_s))
        self._clock = clock or time.time
        self._lock = threading.RLock()
        self._grants: dict[str, TaskGrant] = {}
        self._denials: dict[str, dict[str, dict]] = {}   # task_id -> signature -> info
        self._used_actions: dict[str, set[str]] = {}     # grant_id -> action_ids
        self._action_bindings: dict[str, dict[str, dict]] = {}  # grant_id -> action_id -> binding

    # ── 时钟 / 版本 ─────────────────────────────────────────────
    def now(self) -> float:
        return float(self._clock())

    def set_policy_version(self, version: str) -> int:
        """变更策略版本：所有既有授权立即失效（superseded）。"""
        version = str(version or "")
        with self._lock:
            if version == self.policy_version:
                return 0
            self.policy_version = version
            changed = []
            for gid, grant in list(self._grants.items()):
                if grant.status == GRANT_STATUS_ACTIVE:
                    self._grants[gid] = _with_status(grant, GRANT_STATUS_SUPERSEDED)
                    changed.append(self._grants[gid])
        for grant in changed:
            self._persist(grant)
        return len(changed)

    # ── 授权生命周期 ───────────────────────────────────────────
    def scope_for(self, context: ActionContext, action: Action) -> GrantScope:
        """根据可信证据推导授权范围（保守）。

        无可信语义时只覆盖无副作用动作——绝不因为「用户点了允许」就把
        有状态动作纳入自动放行范围。
        """
        kind = (action.kind or "").strip().lower()
        actions: set[str] = set()
        resources: tuple[str, ...] = ()
        if kind in NEVER_GRANTABLE_KINDS or context.sensitive:
            actions = set()
        elif kind in SIDE_EFFECT_FREE_KINDS:
            actions = set(SIDE_EFFECT_FREE_KINDS)
        elif kind in STATEFUL_KINDS:
            if context.semantic_verified and context.control_identity and context.origin:
                actions = {kind}
                resources = (context.origin,)
            else:
                actions = set(SIDE_EFFECT_FREE_KINDS)
        return GrantScope(
            app_identity=context.trusted_app,
            window_identity=context.trusted_window,
            actions=frozenset(actions),
            resources=resources,
            goal_category=context.goal_category,
        )

    def create_grant(self, context: ActionContext, action: Action, *,
                     user_approval_id: str = "", ttl_s: Optional[float] = None,
                     scope: Optional[GrantScope] = None,
                     session_id: str = "", backend: str = "",
                     revision: int = 1) -> TaskGrant:
        """按当前上下文创建一次任务级授权（默认当前 run，最长 10 分钟）。"""
        now = self.now()
        ttl = self.default_ttl_s if ttl_s is None else float(ttl_s)
        # 非正数 / NaN / Inf 不得静默回退默认 TTL（NaN 会导致永不过期判定绕过）
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("任务授权 TTL 必须为正的有限秒数")
        if ttl > self.max_ttl_s:
            ttl = self.max_ttl_s
        if scope is None:
            scope = self.scope_for(context, action)
        gid = "grant-" + uuid.uuid4().hex[:16]
        grant = TaskGrant(
            grant_id=gid,
            task_id=context.task_id,
            run_id=context.run_id,
            scope=scope,
            created_at=now,
            expires_at=now + ttl,
            revoked_at=None,
            policy_version=self.policy_version,
            status=GRANT_STATUS_ACTIVE,
            user_approval_id=str(user_approval_id or ""),
            session_id=str(session_id or context.session_id or ""),
            backend=str(backend or getattr(scope, "backend", "") or ""),
            revision=int(revision or getattr(scope, "revision", 1) or 1),
        )
        with self._lock:
            self._grants[gid] = grant
            self._used_actions.setdefault(gid, set())
            self._action_bindings.setdefault(gid, {})
        self._persist(grant)
        return grant

    def get(self, grant_id: str) -> Optional[TaskGrant]:
        with self._lock:
            return self._grants.get(grant_id)

    def list_grants(self, *, task_id: str = "", run_id: str = "",
                    active_only: bool = False) -> list[TaskGrant]:
        with self._lock:
            out = []
            for grant in self._grants.values():
                if task_id and grant.task_id != task_id:
                    continue
                if run_id and grant.run_id != run_id:
                    continue
                if active_only and not self._is_active_locked(grant):
                    continue
                out.append(grant)
            return out

    def revoke(self, grant_id: str, reason: str = "") -> bool:
        """撤销授权：撤销后禁止新的动作匹配；已在途的动作如实记录。"""
        with self._lock:
            grant = self._grants.get(grant_id)
            if grant is None:
                return False
            if grant.status == GRANT_STATUS_REVOKED:
                return False
            self._grants[grant_id] = _with_status(
                grant, GRANT_STATUS_REVOKED, revoked_at=self.now())
            updated = self._grants[grant_id]
        self._persist(updated)
        return True

    def revoke_for_task(self, task_id: str) -> int:
        return self._revoke_matching(lambda g: g.task_id == task_id)

    def revoke_for_run(self, run_id: str) -> int:
        return self._revoke_matching(lambda g: g.run_id == run_id)

    def _revoke_matching(self, pred) -> int:
        changed = []
        with self._lock:
            for gid, grant in list(self._grants.items()):
                if grant.status == GRANT_STATUS_ACTIVE and pred(grant):
                    self._grants[gid] = _with_status(
                        grant, GRANT_STATUS_REVOKED, revoked_at=self.now())
                    changed.append(self._grants[gid])
        for grant in changed:
            self._persist(grant)
        return len(changed)

    def expire(self) -> int:
        """把过期授权落为 expired。"""
        changed = []
        with self._lock:
            for gid, grant in list(self._grants.items()):
                if grant.status == GRANT_STATUS_ACTIVE and not (self.now() < grant.expires_at):
                    self._grants[gid] = _with_status(grant, GRANT_STATUS_EXPIRED)
                    changed.append(self._grants[gid])
        for grant in changed:
            self._persist(grant)
        return len(changed)

    # ── 拒绝记忆（同一任务内不再重复弹窗）────────────────────────
    @staticmethod
    def denial_signature(context: ActionContext, action: Action) -> str:
        """拒绝签名：**与坐标无关**，同一窗口内同类有状态动作共享签名。

        变换坐标或改写动作名不得绕过拒绝；只有真正不同的风险类别
        （例如改为滚动）才被视为不同方案。
        """
        risk, _ = classify_action(context, action)
        kind = (action.kind or "").strip().lower()
        cls = _risk_class(risk)
        if cls == "stateful" and context.control_identity:
            cls = f"stateful:{context.control_identity}"
        return "|".join([
            context.task_id or "-",
            context.trusted_app or "-",
            context.trusted_window or "-",
            cls,
            kind if cls == "free" else "",
        ])

    def record_denial(self, context: ActionContext, action: Action,
                      reason: str = "") -> str:
        sig = self.denial_signature(context, action)
        with self._lock:
            bucket = self._denials.setdefault(context.task_id or "-", {})
            bucket[sig] = {"reason": reason or "审批拒绝", "at": self.now()}
        return sig

    def denial_reason(self, context: ActionContext, action: Action) -> str:
        sig = self.denial_signature(context, action)
        with self._lock:
            bucket = self._denials.get(context.task_id or "-", {})
            info = bucket.get(sig)
        if not info:
            return ""
        return f"同类动作此前已被拒绝（{info.get('reason') or '审批拒绝'}），不再重复申请"

    def clear_denials(self, task_id: str = "") -> int:
        with self._lock:
            if task_id:
                return len(self._denials.pop(task_id, {}))
            total = sum(len(v) for v in self._denials.values())
            self._denials.clear()
            return total

    # ── 判定 ───────────────────────────────────────────────────
    def _is_active_locked(self, grant: TaskGrant) -> bool:
        if grant.status != GRANT_STATUS_ACTIVE:
            return False
        if grant.policy_version != self.policy_version:
            return False
        if grant.revoked_at is not None:
            return False
        if not (self.now() < grant.expires_at):
            return False
        if self.policy is not None and grant.user_approval_id:
            if self.policy.is_revoked(approval_id=grant.user_approval_id):
                return False
        return True

    def find_match(self, context: ActionContext, action: Action,
                   risk: str = "") -> Optional[TaskGrant]:
        """查找匹配当前动作的有效授权（范围 / 任务 / run / 窗口 / 资源 / 时限）。"""
        if not risk:
            risk, _ = classify_action(context, action)
        # 敏感控件永不被任何任务授权覆盖（即使动作类型/资源命中）
        if context.sensitive or risk == RISK_HIGH:
            return None
        kind = (action.kind or "").strip().lower()
        with self._lock:
            for grant in self._grants.values():
                if not self._is_active_locked(grant):
                    continue
                if grant.task_id != context.task_id:
                    continue
                if grant.run_id != context.run_id:
                    continue
                if grant.session_id and context.session_id != grant.session_id:
                    continue
                scope = grant.scope
                if scope.app_identity and scope.app_identity != context.trusted_app:
                    continue
                if scope.window_identity:
                    if scope.window_identity != context.trusted_window:
                        continue
                    if (context.foreground_window
                            and context.foreground_window != scope.window_identity):
                        continue
                if kind not in scope.actions:
                    continue
                if scope.resources:
                    if not context.origin:
                        continue
                    if not any(origin_matches(r, context.origin) for r in scope.resources):
                        continue
                elif risk not in (RISK_FREE, RISK_OBSERVE):
                    # 无资源范围 ⇒ 只允许无副作用动作
                    continue
                if scope.goal_category and context.goal_category:
                    if scope.goal_category != context.goal_category:
                        continue
                return grant
        return None

    def verify_before_dispatch(self, grant_id: str, context: ActionContext,
                               action: Action, *, enforce_scope: bool = True
                               ) -> tuple[bool, str]:
        """dispatch 前再次核验：任务/run、窗口、目标身份、范围、有效期、撤销状态。

        用于关闭「观察与执行之间切换窗口 / 目标改变」的 TOCTOU 窗口。

        ``enforce_scope=False`` 用于**刚刚由用户批准创建授权的那一次动作**：
        该动作的授权来自用户的显式确认（与 allow_once 同级），但仍必须复核
        授权是否被撤销/过期、任务/run 是否匹配、窗口与目标是否改变；
        仅跳过「动作类型/资源范围必须落在授权范围内」这一条
        （因为无可信语义时授权范围**故意**不含有状态动作）。
        """
        with self._lock:
            grant = self._grants.get(grant_id)
            if grant is None:
                return (False, "任务授权不存在或已失效")
            if not self._is_active_locked(grant):
                return (False, "任务授权已失效（撤销 / 过期 / 策略版本变更）")
            if grant.task_id != context.task_id or grant.run_id != context.run_id:
                return (False, "任务授权与当前任务/运行不匹配")
            if grant.session_id and context.session_id != grant.session_id:
                return (False, "任务授权与当前受控浏览器会话不匹配")
            if enforce_scope and (context.sensitive
                                  or classify_action(context, action)[0] == RISK_HIGH):
                return (False, "敏感动作不纳入任务级授权，需独立确认")
            scope = grant.scope
            if scope.window_identity:
                if (context.foreground_window
                        and context.foreground_window != scope.window_identity):
                    return (False, "前台窗口已切换，任务授权不再适用")
                if context.trusted_window and context.trusted_window != scope.window_identity:
                    return (False, "目标窗口已改变，任务授权不再适用")
            if (scope.app_identity and context.trusted_app
                    and scope.app_identity != context.trusted_app):
                return (False, "目标应用已改变，任务授权不再适用")
            if not enforce_scope:
                return (True, "")
            kind = (action.kind or "").strip().lower()
            if kind not in scope.actions:
                return (False, "动作类型不在任务授权范围内")
            if scope.resources:
                if not context.origin or not any(
                        origin_matches(r, context.origin) for r in scope.resources):
                    return (False, "目标资源超出任务授权范围")
            risk, _ = classify_action(context, action)
            if not scope.resources and risk not in (RISK_FREE, RISK_OBSERVE):
                return (False, "任务授权未覆盖有状态动作")
            return (True, "")

    def mark_action_used(self, grant_id: str, action_id: str) -> bool:
        """记录授权下的动作 id；同一 action_id 不重复放行（防重放）。"""
        if not grant_id or not action_id:
            return True
        with self._lock:
            used = self._used_actions.setdefault(grant_id, set())
            if action_id in used:
                return False
            used.add(action_id)
            return True

    def action_was_used(self, grant_id: str, action_id: str) -> bool:
        with self._lock:
            return action_id in self._used_actions.get(grant_id, set())

    # ── 动作级绑定（G1.1-R：元素身份 / 动作 / origin / session）────────
    def bind_action(self, grant_id: str, action_id: str, *, kind: str,
                    element_identity: str, origin: str,
                    session_id: str = "") -> bool:
        """在 dispatch 前记录本次动作的可信证据绑定；已绑定的 action_id 不可改写。"""
        if not grant_id or not action_id:
            return False
        with self._lock:
            bucket = self._action_bindings.setdefault(grant_id, {})
            if action_id in bucket:
                return bucket[action_id] == {
                    "kind": kind,
                    "element_identity": element_identity,
                    "origin": origin,
                    "session_id": session_id,
                }
            bucket[action_id] = {
                "kind": kind,
                "element_identity": element_identity,
                "origin": origin,
                "session_id": session_id,
            }
            return True

    def verify_action_binding(self, grant_id: str, action_id: str, *, kind: str,
                              element_identity: str, origin: str,
                              session_id: str = "") -> tuple[bool, str]:
        """核验 dispatch 时刻的可信证据与绑定时一致（关闭 TOCTOU 窗口）。"""
        with self._lock:
            binding = self._action_bindings.get(grant_id, {}).get(action_id)
        if binding is None:
            return (False, "动作缺少可信绑定证据")
        if binding["session_id"] and session_id != binding["session_id"]:
            return (False, "受控浏览器会话已改变")
        if binding["kind"] != kind:
            return (False, "动作类型与绑定不一致")
        if binding["origin"] != origin:
            return (False, "实际 origin 已改变（跨域或重定向）")
        if binding["element_identity"] != element_identity:
            return (False, "目标控件身份已改变")
        return (True, "")

    # ── 持久化（审计用；重启不恢复可执行授权）────────────────────
    def _persist(self, grant: TaskGrant) -> None:
        store = self.store
        if store is None:
            return
        try:
            store.save_task_grant(
                grant_id=grant.grant_id,
                task_id=grant.task_id,
                run_id=grant.run_id,
                user_approval_id=grant.user_approval_id,
                scope=grant.scope.to_dict(),
                created_at=_iso(grant.created_at),
                expires_at=_iso(grant.expires_at),
                revoked_at=_iso(grant.revoked_at) if grant.revoked_at else "",
                policy_version=grant.policy_version,
                status=grant.status,
            )
        except Exception:
            # 持久化失败不影响已生效的内存授权语义（审计缺失如实忽略）
            pass

    def audit_records(self, *, task_id: str = "", run_id: str = "",
                      status: str = "") -> list[dict]:
        """读取持久化审计记录（只读；不产生任何可执行授权）。"""
        store = self.store
        if store is None:
            return []
        try:
            rows = list(store.list_task_grants(
                task_id=task_id, run_id=run_id, status=status))
        except Exception:
            return []
        for row in rows:
            if "status" in row:
                row["status"] = str(row["status"]).lower()
        return rows

    # ── 统一判定 ────────────────────────────────────────────────
    def evaluate(self, context: ActionContext, action: Action) -> AuthorizationDecision:
        """判定顺序：**原硬拒绝 → 可信上下文校验 → 风险分类 → 有效 grant 匹配 → 单次审批**。"""
        # 1) 原硬拒绝优先：grant 不得覆盖
        if self.policy is not None:
            if self.policy.is_revoked(action=context.action, target=context.target):
                # 原策略已撤销该目标：保留原策略要求的确认路径（不降级为放行）
                return AuthorizationDecision(
                    EFFECT_ASK, "原策略已撤销该目标的授权，需重新确认",
                    "", context.action_id)
            hard = self.policy.hard_deny(context.action, context.target)
            if hard is not None:
                return AuthorizationDecision(
                    EFFECT_DENY, f"原策略硬拒绝：{hard.reason}", "", context.action_id)

        # 2) 可信上下文校验：窗口身份必须一致
        if (context.trusted_window and context.foreground_window
                and context.trusted_window != context.foreground_window):
            return AuthorizationDecision(
                EFFECT_ASK, "前台窗口已切换，需重新确认目标窗口", "", context.action_id)

        # 3) 风险分类
        risk, reason = classify_action(context, action)

        # 4) 有效 grant 匹配
        grant = self.find_match(context, action, risk)
        if grant is not None:
            return AuthorizationDecision(
                EFFECT_ALLOW, f"任务级授权命中（{grant.grant_id}）：{reason}",
                grant.grant_id, context.action_id)

        # 4.5) 拒绝记忆：同一任务内同一被拒范围不再重复弹窗
        denied = self.denial_reason(context, action)
        if denied:
            return AuthorizationDecision(EFFECT_DENY, denied, "", context.action_id)

        # 5) 单次审批
        if risk == RISK_HIGH:
            return AuthorizationDecision(
                EFFECT_ASK, f"高风险动作需单独审批：{reason}", "", context.action_id)
        if self._has_active_grant(context):
            # 已有任务级授权但范围不覆盖当前目标：需要用户主动扩大授权
            return AuthorizationDecision(
                EFFECT_ASK,
                f"当前目标超出既有任务授权范围，需用户主动扩大授权后继续：{reason}",
                "", context.action_id)
        if risk == RISK_OBSERVE:
            return AuthorizationDecision(
                EFFECT_ASK, "沿用原策略的观察/等待授权", "", context.action_id)
        return AuthorizationDecision(
            EFFECT_ASK, f"需单次审批：{reason}", "", context.action_id)

    def _has_active_grant(self, context: ActionContext) -> bool:
        """同一任务下是否仍有活跃授权（用于区分「首次申请」与「需要扩大范围」）。"""
        with self._lock:
            for grant in self._grants.values():
                if grant.task_id != context.task_id:
                    continue
                if self._is_active_locked(grant):
                    return True
        return False


_DEFAULT_SERVICE: Optional[TaskGrantService] = None
_DEFAULT_LOCK = threading.Lock()


def default_service() -> TaskGrantService:
    """模块级默认服务（进程内单例；无授权时行为与改造前一致）。"""
    global _DEFAULT_SERVICE
    with _DEFAULT_LOCK:
        if _DEFAULT_SERVICE is None:
            _DEFAULT_SERVICE = TaskGrantService()
        return _DEFAULT_SERVICE


def evaluate_action(context: ActionContext, action: Action) -> AuthorizationDecision:
    """统一授权判定入口（契约 §3）。

    判定顺序：**原硬拒绝 → 可信上下文校验 → 风险分类 → 有效 grant 匹配 → 单次审批**。
    """
    service = context.grant_service or default_service()
    return service.evaluate(context, action)
