"""G1.1-R 真实受控浏览器适配器（Playwright 管道传输 + 可信 DOM 证据）。

设计红线（不可规避）：

1. **唯一可信证据来源**：实际 ``page.url``（经 ``normalize_origin``）与作用域内
   DOM ``evaluate`` 读取的元素身份 / role / type / state。截图像素、OCR、窗口标题、
   模型自述 URL、``frame:93:key`` 一律不是权限证据。
2. **可见、隔离、无公网调试端口**：headed 窗口 + ``tempfile.mkdtemp`` 独立临时
   profile（Chromium ``--user-data-dir`` / Firefox ``-profile``）+ Playwright
   pipe 传输；绝不接管个人 profile，绝不开启 TCP 调试端口。
3. **Firefox 优先使用 Playwright 自带受控运行时，绝不静默换浏览器**：
   ``engine="firefox"`` 默认由 Playwright 解析自带 firefox（与 ``-juggler-pipe``
   兼容），不传 ``executable_path`` 覆盖、不接管系统 Firefox；自带运行时缺失或
   启动失败时返回明确诊断并要求用户显式选择 ``engine="chromium"``；Python
   Playwright 不可用时 ``start()`` 返回 FAIL/NOT RUN，绝不伪造成功。
4. **一次任务级授权**：``authorize()`` 绑定 task_id + run_id + session_id + origin +
   actions + 10 分钟 TTL + 撤销入口；范围内 navigate/read/scroll/click/fill 零重复
   审批；敏感提交 / 密码 / 支付 / 上传 / 下载 / 文件选择 / 弹窗 / 新标签 / 跨域 /
   重定向 / 未知副作用一律独立确认或阻断。
5. **审计**：记录实际操作类型、grant ID、拒绝原因；**绝不记录 fill 文本、密码值**。
"""
from __future__ import annotations

import html
import json
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from rivulet.kernel.task_grants import (
    DEFAULT_GRANT_TTL_S, EFFECT_DENY, Action, ActionContext, GrantScope,
    TaskGrant, TaskGrantService, evaluate_action, normalize_origin,
    origin_matches,
)

__all__ = [
    "TrustedBrowserContext", "ControlledBrowserSession",
    "BROWSER_INSTALL_HINTS", "ORDINARY_BROWSER_ACTIONS",
    "SENSITIVE_BROWSER_ACTIONS",
]

# 允许纳入任务级授权的普通动作（禁止 gui_input 通配授权）
ORDINARY_BROWSER_ACTIONS = frozenset({"navigate", "read", "scroll", "click", "fill"})
SENSITIVE_BROWSER_ACTIONS = frozenset({
    "submit", "password", "payment", "upload", "download",
    "file_chooser", "popup", "new_tab", "sensitive",
})

BROWSER_INSTALL_HINTS = (
    "Python Playwright 缺失：C:/Python313/python.exe -m pip install playwright；"
    "Firefox 优先使用 Playwright 自带受控运行时，缺失时执行 "
    "PLAYWRIGHT_DOWNLOAD_HOST=https://cdn.npmmirror.com/binaries/playwright "
    "C:/Python313/python.exe -m playwright install firefox（系统 Firefox 与 "
    "Playwright -juggler-pipe 不兼容，不接管）；仅当用户明确选择 Chromium 时，"
    "才显式构造 ControlledBrowserSession(engine='chromium')，不会自动切换浏览器。"
)

_DEFAULT_CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
_DEFAULT_EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"

# 在真实 DOM 中读取元素身份 / 角色 / 类型 / 状态 / 副作用（不做 OCR、不读窗口标题）
_DOM_INSPECT_JS = r"""
(selector) => {
  const root = document;
  const el = selector ? root.querySelector(selector) : (document.activeElement || document.body);
  if (!el) return {found: false};
  const tag = (el.tagName || '').toLowerCase();
  const attr = (k) => {
    const v = el.getAttribute(k);
    return v == null ? '' : String(v).trim();
  };
  const id = attr('id');
  const name = attr('name');
  const testid = attr('data-testid') || attr('data-qa') || attr('data-test');
  const aria = attr('aria-label');
  const roleAttr = attr('role');
  const typeAttr = (attr('type') || '').toLowerCase();
  const autocomplete = (attr('autocomplete') || '').toLowerCase();
  const href = attr('href');
  const hasDownload = el.hasAttribute('download');
  const target = (attr('target') || '').toLowerCase();
  const disabled = Boolean(el.disabled);
  const checked = Boolean(el.checked);
  const required = Boolean(el.required);
  const inForm = Boolean(el.form || (tag === 'input' && el.closest('form')));

  // 结构化 DOM 路径：只使用标签 + nth-of-type，保证稳定且不引入敏感文本
  const parts = [];
  let cur = el;
  for (let depth = 0; cur && cur.nodeType === 1 && depth < 12; depth++) {
    const t = (cur.tagName || '').toLowerCase();
    let idx = 1;
    if (cur.parentNode) {
      for (let sib = cur.previousElementSibling; sib; sib = sib.previousElementSibling) {
        if ((sib.tagName || '').toLowerCase() === t) idx++;
      }
    }
    parts.unshift(t + ':nth-of-type(' + idx + ')');
    if (cur === document.body || cur === document.documentElement) break;
    cur = cur.parentElement;
  }
  const path = parts.join('>');

  let identity = 'dom:' + path;
  if (id) identity += '#id=' + id.slice(0, 80);
  if (testid) identity += '[data-testid=' + testid.slice(0, 80) + ']';
  if (name && !id) identity += '[name=' + name.slice(0, 80) + ']';
  if (aria && !id && !testid) identity += '[aria-label=' + aria.slice(0, 80) + ']';

  let role = roleAttr;
  if (!role) {
    if (tag === 'a') role = 'link';
    else if (tag === 'button') role = 'button';
    else if (tag === 'textarea') role = 'textbox';
    else if (tag === 'select') role = 'combobox';
    else if (tag === 'input') role = typeAttr === 'submit' || typeAttr === 'button' || typeAttr === 'reset' ? 'button' : 'textbox';
    else if (tag === 'form') role = 'form';
    else if (tag === 'body' || tag === 'html') role = 'document';
    else role = tag || 'unknown';
  }

  let elementType = typeAttr;
  if (!elementType && tag === 'select') elementType = el.multiple ? 'select-multiple' : 'select-one';
  if (!elementType && tag === 'input') elementType = 'text';
  if (!elementType) elementType = tag || 'unknown';

  const isSubmit = (tag === 'input' && (typeAttr === 'submit' || typeAttr === 'image'))
    || (tag === 'button' && (!typeAttr || typeAttr === 'submit'))
    || attr('data-side-effect') === 'form_submit';
  const isPassword = typeAttr === 'password'
    || /current-password|new-password/.test(autocomplete);
  const isFile = typeAttr === 'file';
  const isPayment = /cc-|card|cvv|cvc/.test(autocomplete)
    || /card|cvv|cvc|pay|billing|checkout/i.test((name + ' ' + id + ' ' + aria).slice(0, 200));
  const isAccount = /pass(word)?|pwd|otp|one-time|captcha|verif|account|delete|remove/i
    .test((name + ' ' + id + ' ' + aria).slice(0, 200));
  const isUpload = hasDownload === false && /upload/i.test((name + ' ' + id + ' ' + aria).slice(0, 200));
  const isDownload = hasDownload || /download/i.test((name + ' ' + id + ' ' + aria).slice(0, 200));
  const isPopup = target === '_blank' || attr('data-side-effect') === 'popup';
  const hasInlineHandler = el.hasAttribute('onclick') || el.hasAttribute('onmousedown');

  let sideEffect = 'none';
  if (isDownload || attr('data-side-effect') === 'download') sideEffect = 'download';
  else if (isPopup) sideEffect = 'popup';
  else if (isSubmit) sideEffect = 'form_submit';
  else if (tag === 'a' && href) sideEffect = 'navigation';
  else if (hasInlineHandler || attr('data-side-effect') === 'unknown') sideEffect = 'unknown';
  else if (isFile || isUpload) sideEffect = 'unknown';

  const sensitive = Boolean(
    isPassword || isFile || isPayment || isAccount || isSubmit
    || isUpload || isDownload || isPopup
    || attr('data-sensitive') === 'true'
    || sideEffect === 'unknown'
    || sideEffect === 'download'
    || sideEffect === 'popup'
    || sideEffect === 'form_submit'
  );

  return {
    found: true,
    url: location.href,
    element_identity: identity,
    element_role: role,
    element_type: elementType,
    sensitive: sensitive,
    side_effect: sideEffect,
    disabled: disabled,
    checked: checked,
    required: required,
    in_form: inForm,
    tag: tag,
  };
}
"""

_DOM_READ_JS = r"""
() => {
  const text = (document.body && document.body.innerText) || '';
  return {
    url: location.href,
    title: document.title || '',
    text_preview: text.slice(0, 4000),
    text_chars: text.length,
  };
}
"""


@dataclass(frozen=True)
class TrustedBrowserContext:
    """来自真实受控浏览器 API 的可信上下文（契约 §3）。"""

    app_identity: str = ""
    session_id: str = ""
    origin: str = ""
    url: str = ""
    element_identity: str = ""
    element_role: str = ""
    element_type: str = ""
    sensitive: bool = False
    side_effect: str = "none"
    verified: bool = False

    def to_dict(self) -> dict:
        return {
            "app_identity": self.app_identity,
            "session_id": self.session_id,
            "origin": self.origin,
            "url": self.url,
            "element_identity": self.element_identity,
            "element_role": self.element_role,
            "element_type": self.element_type,
            "sensitive": self.sensitive,
            "side_effect": self.side_effect,
            "verified": self.verified,
        }


# ── 前置网络/导航门禁常量与纯函数判定（不触碰 Playwright 同步 API）────────
SAFE_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
NON_NETWORK_SCHEMES = frozenset({
    "data", "blob", "about", "devtools", "chrome", "moz-extension",
    "chrome-extension", "view-source",
})
PERMIT_MAX_TTL_S = 120.0
PERMIT_DEFAULT_TTL_S = 60.0

_SENSITIVE_QUERY_RE = re.compile(
    r"pass|pwd|token|secret|apikey|api_key|cvv|cvc|card|auth|session|cookie", re.I)

# 6 种独立确认审批 type（契约 §2.4）
APPROVAL_EVENT_TYPES = frozenset({
    "sensitive_confirm", "cross_origin_navigate", "popup", "download",
    "file_chooser", "write_request",
})

# 读取点击/表单预判信息（仅作预判提示，绝不作为安全证明；安全由 route 门禁兜底）
_ELEMENT_INFO_JS = r"""
(selector) => {
  const el = document.querySelector(selector);
  if (!el) return {found: false};
  const tag = (el.tagName || '').toLowerCase();
  const type = (el.getAttribute('type') || '').toLowerCase();
  const hrefAttr = el.getAttribute('href');
  const href = (tag === 'a' || tag === 'area') && hrefAttr != null ? String(el.href || '') : '';
  const form = el.form || el.closest('form');
  const formactionAttr = el.getAttribute('formaction');
  const formmethodAttr = el.getAttribute('formmethod');
  let formAction = '';
  let formMethod = '';
  if (form) {
    formAction = String((formactionAttr != null && (tag === 'button' || tag === 'input'))
      ? (el.formAction || form.action || location.href)
      : (form.action || location.href));
    formMethod = String(formmethodAttr || form.getAttribute('method') || 'get').toUpperCase();
  }
  const isSubmit = (tag === 'input' && (type === 'submit' || type === 'image'))
    || (tag === 'button' && (!type || type === 'submit'))
    || el.getAttribute('data-side-effect') === 'form_submit';
  return {
    found: true,
    tag: tag,
    type: type,
    href: href,
    target: (el.getAttribute('target') || '').toLowerCase(),
    hasDownload: el.hasAttribute('download') || el.getAttribute('data-side-effect') === 'download',
    isSubmit: isSubmit,
    inForm: Boolean(form),
    formAction: formAction,
    formMethod: formMethod || 'GET',
  };
}
"""


def _exact_origin(raw: str) -> str:
    """精确 origin 规范化；非法或非 http(s) 返回空串（绝不宽松匹配）。"""
    try:
        return normalize_origin(str(raw or ""))
    except Exception:
        return ""


def _url_path(raw: str) -> str:
    try:
        return urlsplit(str(raw or "")).path or "/"
    except Exception:
        return ""


def _url_query(raw: str) -> str:
    try:
        return urlsplit(str(raw or "")).query or ""
    except Exception:
        return ""


def _scheme_of(raw: str) -> str:
    text = str(raw or "").strip()
    if ":" not in text:
        return ""
    return text.split(":", 1)[0].strip().lower()


def _sanitize_url(raw: str) -> str:
    """事件/审计 URL：去 userinfo 与 fragment，敏感查询参数值打码。"""
    text = str(raw or "")
    if not text:
        return ""
    try:
        parts = urlsplit(text)
        if not parts.scheme:
            return text[:512]
        host = parts.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = host
        try:
            if parts.port is not None:
                netloc = f"{host}:{int(parts.port)}"
        except ValueError:
            pass
        query_pairs = []
        for k, v in parse_qsl(parts.query, keep_blank_values=True):
            query_pairs.append((k, "***" if _SENSITIVE_QUERY_RE.search(k) else v))
        query = urlencode(query_pairs)
        return urlunsplit((parts.scheme.lower(), netloc, parts.path, query, ""))[:2048]
    except Exception:
        return ""


def _decision(allow: bool, reason: str, category: str, permit_id: str = "",
              audit: bool = False) -> dict:
    return {
        "allow": bool(allow), "reason": reason, "category": category,
        "permit_id": permit_id, "audit": bool(audit),
    }


def _redirect_shim_html(target_url: str) -> str:
    """把 3xx 重写为一次新的顶层导航，使重定向每一跳都重新经过 context.route。

    Firefox 下 ``route.continue_()`` 后浏览器自行跟随的 302 不会再进入 route 回调；
    改为 ``route.fetch(max_redirects=0)`` 读取 3xx 响应并逐跳判定目标 origin，
    放行时由本 shim 触发一次全新 document 请求（再次受 route 前置门禁约束）。
    """
    safe_json = json.dumps(str(target_url), ensure_ascii=False).replace("<", "\\u003c")
    safe_attr = html.escape(str(target_url), quote=True)
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        f"<meta http-equiv='refresh' content='0;url={safe_attr}'>"
        "<title>Rivulet Redirect Gate</title></head><body>"
        f"<script>location.replace({safe_json});</script>"
        "</body></html>"
    )


def _permit_matches(p: dict, *, url: str, origin: str, method: str, snap: dict,
                    kinds: set, now: float) -> bool:
    if not isinstance(p, dict) or p.get("consumed"):
        return False
    if str(p.get("kind") or "") not in kinds:
        return False
    try:
        if float(now) >= float(p.get("expires_at") or 0):
            return False
    except (TypeError, ValueError):
        return False
    if str(p.get("method") or "GET").upper() != method:
        return False
    if str(p.get("origin") or "") != origin:
        return False
    for key in ("task_id", "run_id", "session_id"):
        pv = str(p.get(key) or "")
        if pv and pv != str(snap.get(key) or ""):
            return False
    pgid = str(p.get("grant_id") or "")
    if pgid and pgid != str(snap.get("grant_id") or ""):
        return False
    clean_req = str(url).split("#")[0]
    clean_p = str(p.get("url") or "").split("#")[0]
    if clean_p and clean_p == clean_req:
        return True
    # 精确 origin + path 匹配；GET 表单追加查询参数时 permit 自身 query 为空亦可匹配
    return _url_path(clean_p) == _url_path(clean_req) and (
        not _url_query(clean_p) or _url_query(clean_p) == _url_query(clean_req))


def _classify_request(
    method: str,
    url: str,
    resource_type: str,
    is_nav: bool,
    snapshot: Optional[dict],
    *,
    permits: Optional[list] = None,
    now: Optional[float] = None,
) -> dict:
    """纯 Python 前置请求分级判定（不调用任何 Playwright / Qt API）。

    ``snapshot`` 为当前有效授权内存快照（``grant_id, origin_set, task_id, run_id,
    session_id, valid`` 等）；``permits`` 为未消费的一次性许可只读视图。
    返回 ``{allow, reason, category, permit_id, audit}``；permit 的原子消费由
    调用方在锁内依据返回的 ``permit_id`` 完成（并需再次校验未消费/TTL）。
    """
    method_u = str(method or "GET").upper()
    rtype = str(resource_type or "").lower()
    scheme = _scheme_of(url)
    if scheme in NON_NETWORK_SCHEMES:
        return _decision(True, "非网络 scheme 放行", "non_network")
    if scheme not in ("http", "https"):
        return _decision(False, f"非 HTTP(S) scheme 拒绝: {scheme or '(空)'}", "scheme_blocked")
    origin = _exact_origin(url)
    if not origin:
        return _decision(False, "目标 origin 无法精确规范化，拒绝发出", "invalid_origin")

    snap = snapshot or {}
    gid = str(snap.get("grant_id") or "")
    if not gid or not snap.get("valid", False):
        return _decision(False, "当前无有效任务授权（未授权/撤销/过期），请求在发出前拒发",
                         "grant_inactive")

    now_ts = time.time() if now is None else float(now)
    origin_set = snap.get("origin_set") or frozenset()
    in_scope = origin in origin_set

    def _find_permit(kinds: set, req_method: str) -> str:
        for p in (permits or ()):
            if _permit_matches(p, url=url, origin=origin, method=req_method,
                               snap=snap, kinds=kinds, now=now_ts):
                return str(p.get("permit_id") or "")
        return ""

    # 1) 写方法：默认全部拦截，仅一次性精确写许可放行（优先于导航判定，覆盖 POST document）
    if method_u not in SAFE_HTTP_METHODS:
        pid = _find_permit({"write", "submit"}, method_u)
        if pid:
            return _decision(True, "一次性写许可精确匹配，放行本次写请求", "write_permit", pid)
        return _decision(
            False, f"写请求 {method_u} 无有效一次性写许可，已在发出前拦截", "write_blocked")

    # 2) 文档/顶层导航（含 iframe document 与 302 每一跳）
    if rtype == "document" or (is_nav and rtype in ("", "other")):
        if in_scope:
            return _decision(True, "文档导航 origin 在任务授权范围内", "in_scope_document")
        pid = _find_permit({"navigate", "cross_origin_navigate"}, method_u)
        if pid:
            return _decision(True, "一次性跨域导航许可匹配，放行该次精确目标",
                             "navigate_permit", pid)
        return _decision(
            False, f"导航目标 origin {origin} 不在任务授权范围内，已在发出前拦截",
            "cross_origin_document_blocked")

    # 3) fetch / XHR：跨源即使 GET 也拦截，防数据外泄/探测
    if rtype in ("xhr", "fetch"):
        if in_scope:
            return _decision(True, "同源 fetch/XHR 在授权范围内，放行", "in_scope_fetch")
        return _decision(
            False, f"跨源 {rtype} ({method_u}) 目标 origin {origin} 超出授权范围，已在发出前拦截",
            "cross_origin_fetch_blocked")

    # 4) 普通静态子资源（script/style/img/font/media/other）
    if in_scope:
        return _decision(True, "范围内子资源放行", "in_scope_subresource")
    if snap.get("block_cross_origin_static", False):
        return _decision(
            False, f"跨源静态资源 origin {origin} 被策略阻断", "cross_origin_static_blocked")
    return _decision(
        True, f"跨源静态子资源 GET 放行（记审计）: {origin}",
        "cross_origin_static_audit", audit=True)


def _gate_block_kind(category: str, rtype: str) -> str:
    if category in ("cross_origin_document_blocked",):
        return "navigate"
    if category in ("write_blocked", "write_permit"):
        return "write"
    if category in ("cross_origin_fetch_blocked",):
        return "fetch"
    if rtype == "document":
        return "navigate"
    return rtype or "request"


def _normalize_action(action: Any) -> dict:
    """把 revalidate 的 action 参数归一化为 ``{action_id, kind, element_identity}``。"""
    if isinstance(action, str):
        return {"action_id": "", "kind": action.strip().lower(), "element_identity": ""}
    if isinstance(action, dict):
        return {
            "action_id": str(action.get("action_id") or ""),
            "kind": str(action.get("kind") or action.get("action") or "").strip().lower(),
            "element_identity": str(action.get("element_identity") or ""),
        }
    return {
        "action_id": str(getattr(action, "action_id", "") or ""),
        "kind": str(getattr(action, "kind", "") or getattr(action, "action", "")).strip().lower(),
        "element_identity": str(getattr(action, "element_identity", "") or ""),
    }


class ControlledBrowserSession:
    """受控可见浏览器会话：真实 DOM 证据 + 任务级授权 + 结构化动作。"""

    def __init__(self, *, engine: str = "firefox", headless: bool = False,
                 allowed_origins: tuple[str, ...] = (), on_event: Optional[Callable] = None,
                 task_id: str = "", run_id: str = "", grants: Optional[TaskGrantService] = None,
                 browser_path: str = "", goal: str = "",
                 approval_callback: Optional[Callable] = None,
                 timeout_ms: int = 15000):
        self.engine = str(engine or "firefox").strip().lower()
        self.headless = bool(headless)
        self.allowed_origins = tuple(str(o) for o in (allowed_origins or ()))
        self.on_event = on_event or approval_callback
        self.task_id = str(task_id or "")
        self.run_id = str(run_id or "")
        self.goal = str(goal or "")
        self.grants = grants if grants is not None else TaskGrantService()
        self.browser_path = str(browser_path or "")
        self.timeout_ms = max(1000, int(timeout_ms))
        self.session_id = "browser-" + uuid.uuid4().hex[:12]
        self.app_identity = ""
        self.profile_dir = ""
        self.start_info: dict = {}
        self.current_grant_id = ""
        self.scope: Optional[GrantScope] = None
        self.approval_count = 0
        self._pw = None
        self._context = None
        self._page = None
        self._started = False
        self._closed = False
        self._lock = threading.RLock()
        self._audit: list[dict] = []
        self._blocked_events: list[dict] = []
        self._last_denial = ""
        self._action_seq = 0
        # 前置门禁纯内存状态（route handler 只读/写这些结构，绝不触碰 Playwright）
        self._gate_lock = threading.RLock()
        self._gate_snapshot: dict = {}
        self._permits: dict[str, dict] = {}
        self._redirect_shims = 0
        self._route_installed = False
        self._pending_events: list[dict] = []
        self._last_known_origin = ""
        self._last_known_url = ""
        self._gate_stats = {
            "route_allowed": 0, "route_blocked": 0, "cross_origin_static_allowed": 0,
            "permits_issued": 0, "permits_consumed": 0, "popup_closed": 0,
            "download_cancelled": 0,
        }

    # ── 生命周期 / 事件发射 ───────────────────────────────────────────
    def _emit(self, event: dict) -> Any:
        cb = self.on_event
        if cb is None:
            return None
        try:
            return cb(dict(event))
        except Exception as exc:
            return f"deny:{type(exc).__name__}"

    def _base_event(self, type_: str, kind: str, *, origin: str = "",
                    target_origin: str = "", url: str = "", detail: str = "",
                    **extra) -> dict:
        gid = self.current_grant_id
        g = self.grants.get(gid) if gid else None
        task_id = (g.task_id if g is not None and g.task_id else self.task_id) or ""
        run_id = (g.run_id if g is not None and g.run_id else self.run_id) or ""
        cur_origin = origin or self._last_known_origin or ""
        ev = {
            "type": str(type_),
            "approval_id": "bap-" + uuid.uuid4().hex,
            "kind": str(kind or type_),
            "session_id": self.session_id,
            "task_id": str(task_id),
            "run_id": str(run_id),
            "origin": str(cur_origin or (target_origin if not cur_origin else "")),
            "url": _sanitize_url(url),
            "detail": str(detail or kind or type_),
        }
        if target_origin:
            ev["target_origin"] = str(target_origin)
        if extra:
            ev.update(extra)
        return ev

    def _queue_notification(self, event: dict) -> None:
        with self._gate_lock:
            if len(self._pending_events) < 256:
                self._pending_events.append(dict(event))

    def _flush_pending_events(self) -> None:
        with self._gate_lock:
            pending, self._pending_events = self._pending_events, []
        for ev in pending:
            self._emit(ev)

    @staticmethod
    def _is_approved(ret: Any) -> bool:
        return isinstance(ret, str) and ret in ("allow_once", "allow_task")

    def start(self) -> dict:
        """启动可见隔离浏览器；任何不可用均如实返回 FAIL/NOT RUN。"""
        with self._lock:
            if self._closed:
                return {"ok": False, "status": "FAIL", "reason": "会话已关闭"}
            if self._started:
                return dict(self.start_info)
            if self.headless:
                return {
                    "ok": False, "status": "NOT RUN", "engine": self.engine,
                    "reason": "受控浏览器会话必须为可见窗口（headless=False）；禁止 offscreen/headless 作为验收证据",
                    "install": BROWSER_INSTALL_HINTS,
                }
            if self.engine not in ("firefox", "chromium"):
                return {
                    "ok": False, "status": "FAIL", "engine": self.engine,
                    "reason": f"不支持的 engine={self.engine!r}；仅允许显式 'firefox' 或 'chromium'",
                    "install": BROWSER_INSTALL_HINTS,
                }
            try:
                from playwright.sync_api import sync_playwright
            except Exception as exc:
                return {
                    "ok": False, "status": "NOT RUN", "engine": self.engine,
                    "reason": f"Python playwright 不可用: {type(exc).__name__}: {exc}",
                    "install": BROWSER_INSTALL_HINTS,
                }

            # 先启动 Playwright 驱动，以便由它解析自带受控 Firefox 运行时
            # （系统 Firefox 不兼容 -juggler-pipe，绝不作为默认回退目标）。
            try:
                self._pw = sync_playwright().start()
            except Exception as exc:
                return {
                    "ok": False, "status": "NOT RUN", "engine": self.engine,
                    "reason": f"Playwright 驱动启动失败: {type(exc).__name__}: {exc}",
                    "install": BROWSER_INSTALL_HINTS,
                }

            executable, needs_override = self._resolve_executable()
            if not executable:
                self._cleanup_process()
                if self.engine == "firefox" and not self.browser_path:
                    reason = (
                        "engine=firefox 找不到 Playwright 自带受控 Firefox 运行时；"
                        "系统 Firefox 与 Playwright -juggler-pipe 不兼容，绝不接管；"
                        "请执行 PLAYWRIGHT_DOWNLOAD_HOST=https://cdn.npmmirror.com/binaries/playwright "
                        "C:/Python313/python.exe -m playwright install firefox 安装受控运行时；"
                        "不会静默切换浏览器（仅当用户明确选择时才显式构造 "
                        "ControlledBrowserSession(engine='chromium')）"
                    )
                else:
                    reason = (
                        f"engine={self.engine} 找不到已安装浏览器可执行文件"
                        + (f"（指定路径 {self.browser_path} 不存在）" if self.browser_path else "")
                        + "；不会静默切换浏览器"
                    )
                return {
                    "ok": False, "status": "NOT RUN", "engine": self.engine,
                    "reason": reason, "install": BROWSER_INSTALL_HINTS,
                }
            self.browser_path = executable
            self.app_identity = os.path.basename(executable)
            self.profile_dir = tempfile.mkdtemp(prefix="rivulet-g11r-browser-")
            try:
                launcher = self._pw.firefox if self.engine == "firefox" else self._pw.chromium
                kwargs: dict = {
                    "user_data_dir": self.profile_dir,
                    "headless": False,
                    "accept_downloads": False,
                    "timeout": self.timeout_ms,
                }
                # 自带 Playwright Firefox 由驱动自身解析可执行文件，不传 executable_path 覆盖
                if needs_override:
                    kwargs["executable_path"] = executable
                if self.engine == "firefox":
                    # Playwright Firefox 使用 -profile <user_data_dir> 启动独立临时 profile
                    kwargs["firefox_user_prefs"] = {
                        "browser.shell.checkDefaultBrowser": False,
                        "browser.startup.homepage": "about:blank",
                        "datareporting.healthreport.uploadEnabled": False,
                    }
                else:
                    # Playwright Chromium 使用 --user-data-dir + --remote-debugging-pipe（管道传输）
                    kwargs["args"] = [
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--disable-features=Translate",
                    ]
                self._context = launcher.launch_persistent_context(**kwargs)
                self._install_route_gate()
                self._page = (self._context.pages[0] if self._context.pages
                              else self._context.new_page())
                self._register_events()
                self._started = True
                info = {
                    "ok": True, "status": "OK", "engine": self.engine,
                    "app_identity": self.app_identity, "browser_path": executable,
                    "browser_source": "playwright-bundled" if not needs_override else "explicit",
                    "profile_dir": self.profile_dir, "session_id": self.session_id,
                    "headless": False, "visible": True, "isolated_profile": True,
                    "profile_flag": "-profile" if self.engine == "firefox" else "--user-data-dir",
                    "transport": "pipe", "public_debug_port": None,
                    "reason": "",
                }
                self.start_info = info
                self._emit(self._base_event(
                    "session_start", "session_start",
                    detail="受控浏览器会话启动",
                    **{k: info[k] for k in (
                        "engine", "app_identity", "browser_path", "browser_source",
                        "visible", "isolated_profile", "public_debug_port")}))
                return dict(info)
            except Exception as exc:
                self._cleanup_process()
                reason = f"{self.engine} 启动失败: {type(exc).__name__}: {exc}"
                if self.engine == "firefox":
                    reason += (
                        "；Firefox 优先策略下绝不静默改用 Chromium，不会静默切换浏览器。"
                        "请确认 Playwright 自带受控 Firefox 运行时完整（"
                        "C:/Python313/python.exe -m playwright install firefox）；"
                        "如用户明确选择 Chromium，请显式构造 "
                        "ControlledBrowserSession(engine='chromium')。"
                    )
                return {
                    "ok": False, "status": "NOT RUN", "engine": self.engine,
                    "app_identity": self.app_identity, "browser_path": executable,
                    "reason": reason, "install": BROWSER_INSTALL_HINTS,
                }

    def _resolve_executable(self) -> tuple[str, bool]:
        """返回 ``(可执行文件路径, 是否需要显式 executable_path 覆盖)``。"""
        if self.browser_path:
            return (self.browser_path, True) if os.path.isfile(self.browser_path) else ("", True)
        if self.engine == "firefox":
            # 优先（且默认仅）使用 Playwright 自带受控 Firefox，避免系统版
            # 与 -juggler-pipe 不兼容；缺失时由 start() 给出明确诊断。
            try:
                bundled = str(self._pw.firefox.executable_path or "")
            except Exception:
                bundled = ""
            if bundled and os.path.isfile(bundled):
                return bundled, False
            return "", False
        for path in (_DEFAULT_CHROME, _DEFAULT_EDGE):
            if os.path.isfile(path):
                return path, True
        try:
            bundled = str(self._pw.chromium.executable_path or "")
        except Exception:
            bundled = ""
        if bundled and os.path.isfile(bundled):
            return bundled, False
        return "", False

    # ── 浏览器上下文级前置网络/导航门禁 ────────────────────────────────
    def _install_route_gate(self) -> None:
        """每个 context 仅安装一次 ``context.route("**/*")``，在任何 goto 之前。"""
        if self._context is None or self._route_installed:
            return
        self._context.route("**/*", self._handle_route)
        self._route_installed = True

    def _is_grant_live(self, gid: str) -> tuple[bool, Optional[TaskGrant], str]:
        """纯内存核验 grant 存活 / TTL / 撤销 / 策略版本 / task/run/session 绑定。

        不调用任何 Playwright API，可在 route handler 与动作线程安全调用。
        """
        if not gid:
            return (False, None, "无有效任务授权（grant_id 为空）")
        g = self.grants.get(gid)
        if g is None:
            return (False, None, "任务授权已失效（不存在）")
        if g.revoked_at is not None or g.status == "revoked":
            return (False, None, "任务授权已失效（已撤销）")
        if g.status != "active":
            return (False, None, f"任务授权已失效（状态 {g.status}）")
        if g.policy_version != self.grants.policy_version:
            return (False, None, "任务授权已失效（策略版本已变更）")
        try:
            if self.grants.now() >= float(g.expires_at):
                return (False, None, "任务授权已失效（TTL 已过期）")
        except Exception:
            return (False, None, "任务授权时钟核验失败")
        if self.grants.policy is not None and g.user_approval_id:
            try:
                if self.grants.policy.is_revoked(approval_id=g.user_approval_id):
                    return (False, None, "任务授权已失效（对应审批已被撤销）")
            except Exception:
                pass
        if not g.session_id or g.session_id != self.session_id:
            return (False, None, "任务授权与当前受控会话 session 不匹配")
        if g.task_id != self.task_id or g.run_id != self.run_id:
            return (False, None, "任务授权与当前 task/run 不匹配")
        return (True, g, "")

    def _refresh_gate_snapshot(self, gid: str, g: Optional[TaskGrant] = None) -> None:
        """在动作线程侧刷新 route handler 读取的内存快照（纯内存）。"""
        live_gid = gid or self.current_grant_id
        if g is None and live_gid:
            g = self.grants.get(live_gid)
        if g is None or not self._is_grant_live(g.grant_id)[0]:
            with self._gate_lock:
                self._gate_snapshot = {
                    "grant_id": "", "origin_set": frozenset(), "actions": frozenset(),
                    "task_id": self.task_id, "run_id": self.run_id,
                    "session_id": self.session_id, "valid": False,
                    "current_origin": self._last_known_origin,
                }
            return
        origin_set = frozenset(_exact_origin(r) for r in g.scope.resources if _exact_origin(r))
        with self._gate_lock:
            self._gate_snapshot = {
                "grant_id": g.grant_id,
                "origin_set": origin_set,
                "actions": frozenset(g.scope.actions),
                "task_id": g.task_id, "run_id": g.run_id,
                "session_id": self.session_id,
                "expires_at": g.expires_at,
                "valid": True,
                "current_origin": self._last_known_origin,
            }

    def _live_snapshot_locked(self) -> dict:
        snap = self._gate_snapshot
        if not snap or not snap.get("grant_id"):
            return {}
        ok, _g, _reason = self._is_grant_live(str(snap.get("grant_id")))
        if not ok:
            return {}
        out = dict(snap)
        out["valid"] = True
        return out

    def _issue_permit(self, *, kind: str, url: str, method: str, grant_id: str,
                      ttl_s: float = PERMIT_DEFAULT_TTL_S) -> dict:
        origin = normalize_origin(str(url))
        clean_url = str(url).split("#")[0]
        ttl = min(max(1.0, float(ttl_s)), PERMIT_MAX_TTL_S)
        now_ts = time.time()
        p = {
            "permit_id": "bperm-" + uuid.uuid4().hex,
            "kind": str(kind), "url": clean_url, "origin": origin,
            "method": str(method or "GET").upper(),
            "task_id": self.task_id, "run_id": self.run_id,
            "session_id": self.session_id, "grant_id": str(grant_id),
            "expires_at": now_ts + ttl, "consumed": False,
        }
        with self._gate_lock:
            for pid, old in list(self._permits.items()):
                if old.get("consumed") or now_ts >= float(old.get("expires_at") or 0):
                    self._permits.pop(pid, None)
            self._permits[p["permit_id"]] = p
            self._gate_stats["permits_issued"] += 1
            return dict(p)

    def _permit_status(self, permit_id: str) -> dict:
        with self._gate_lock:
            p = self._permits.get(permit_id)
            return dict(p) if p is not None else {}

    def _handle_route(self, route, request=None) -> None:
        """``context.route`` 回调：只读内存与 request 自身字段，绝不重入 Playwright。

        禁止在此调用 page.evaluate / page.goto / page.url / Qt 对话框 / sleep。
        """
        req = request
        if req is None:
            try:
                req = route.request
            except Exception:
                req = None
        try:
            url = str(getattr(req, "url", "") or "")
            method = str(getattr(req, "method", "GET") or "GET").upper()
            rtype = str(getattr(req, "resource_type", "") or "").lower()
            try:
                is_nav = bool(req.is_navigation_request())
            except Exception:
                is_nav = False
        except Exception:
            url, method, rtype, is_nav = "", "GET", "", False
        prev_url = ""
        try:
            rf = getattr(req, "redirected_from", None)
            if rf is not None:
                prev_url = str(getattr(rf, "url", "") or "")
        except Exception:
            prev_url = ""

        with self._gate_lock:
            snap = self._live_snapshot_locked()
            now_ts = time.time()
            if len(self._permits) > 64:
                for pid, old in list(self._permits.items()):
                    if old.get("consumed") or now_ts >= float(old.get("expires_at") or 0):
                        self._permits.pop(pid, None)
            permits = list(self._permits.values())
            dec = _classify_request(
                method, url, rtype, is_nav, snap, permits=permits, now=now_ts)
            if dec["allow"] and dec["permit_id"]:
                p = self._permits.get(dec["permit_id"])
                # 锁内二次校验后原子消费（不可重放）
                if (p is not None and not p.get("consumed")
                        and now_ts < float(p.get("expires_at") or 0)
                        and self._is_grant_live(str(p.get("grant_id") or ""))[0]):
                    p["consumed"] = True
                    p["consumed_at"] = now_ts
                    self._gate_stats["permits_consumed"] += 1
                else:
                    dec = _decision(
                        False, "一次性许可已消费/过期或绑定授权失效", dec["category"])
            if dec["allow"]:
                self._gate_stats["route_allowed"] += 1
                if dec.get("audit"):
                    self._gate_stats["cross_origin_static_allowed"] += 1
            else:
                self._gate_stats["route_blocked"] += 1
                self._record_blocked_event_locked(
                    kind=_gate_block_kind(dec["category"], rtype),
                    category=dec["category"], reason=dec["reason"], url=url,
                    target_origin=_exact_origin(url), gate_layer="route",
                    method=method, resource_type=rtype, is_navigation=is_nav,
                    redirected=bool(prev_url),
                    from_url=prev_url if prev_url else "", at=now_ts)

        # 锁外执行 continue/abort/fetch；页面/context 已关闭时吞错避免事件泵崩溃。
        # document 请求使用 fetch(max_redirects=0) 逐跳判定 3xx 目标：
        # Firefox 在 continue_() 后自行跟随的 302 不会再次进入 route，必须由门禁
        # 主动读取 Location、在发出该跳请求前判定目标 origin，再决定是否放行。
        try:
            is_document = rtype == "document" or (is_nav and rtype in ("", "other"))
            if dec["allow"] and is_document and method in ("GET", "HEAD", "POST"):
                resp = route.fetch(max_redirects=0)
                status = int(getattr(resp, "status", 0) or 0)
                location = ""
                try:
                    location = str((getattr(resp, "headers", {}) or {}).get("location", "") or "")
                except Exception:
                    location = ""
                if 300 <= status < 400 and location:
                    target = urljoin(url, location)
                    now_ts = time.time()
                    with self._gate_lock:
                        snap2 = self._live_snapshot_locked()
                        permits2 = list(self._permits.values())
                        tdec = _classify_request(
                            "GET", target, "document", True, snap2,
                            permits=permits2, now=now_ts)
                        if not tdec["allow"]:
                            self._record_blocked_event_locked(
                                kind=_gate_block_kind(tdec["category"], "document"),
                                category=tdec["category"], reason=tdec["reason"],
                                url=target, target_origin=_exact_origin(target),
                                gate_layer="route_redirect", method="GET",
                                resource_type="document", is_navigation=True,
                                redirected=True, from_url=url, at=now_ts)
                        elif tdec.get("permit_id"):
                            # 许可从触发重定向的请求精确转移到目标 URL，供 shim 导航消费一次
                            self._issue_permit(
                                kind="navigate", url=target, method="GET",
                                grant_id=str(snap2.get("grant_id") or ""), ttl_s=60.0)
                            self._queue_notification(self._base_event(
                                "audit", "redirect_shim", url=target,
                                origin=_exact_origin(url),
                                target_origin=_exact_origin(target),
                                detail="一次性跨域许可已转移到 302 目标，逐跳放行"))
                    if not tdec["allow"]:
                        route.abort("blockedbyclient")
                        return
                    with self._gate_lock:
                        self._redirect_shims += 1
                    route.fulfill(
                        status=200, content_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-store"},
                        body=_redirect_shim_html(target))
                    return
                route.fulfill(response=resp)
            elif dec["allow"]:
                route.continue_()
            else:
                route.abort("blockedbyclient")
        except Exception:
            pass

    def _record_blocked_event_locked(self, *, kind: str, category: str,
                                     reason: str, url: str = "", origin: str = "",
                                     target_origin: str = "", gate_layer: str,
                                     notify: bool = True, **extra) -> dict:
        seq = int(getattr(self, "_block_seq", 0)) + 1
        self._block_seq = seq
        at_ts = extra.pop("at", time.time())
        rec = self._base_event(
            "blocked", kind, origin=origin or self._last_known_origin,
            target_origin=target_origin, url=url, detail=reason,
            gate_layer=gate_layer, category=category, blocked=True,
            seq=seq, at=at_ts, **extra)
        self._blocked_events.append(rec)
        if notify:
            self._queue_notification(rec)
        return rec

    def _route_blocks_since(self, seq_before: int) -> list[dict]:
        with self._gate_lock:
            return [dict(r) for r in self._blocked_events
                    if r.get("gate_layer") in ("route", "route_redirect")
                    and int(r.get("seq") or 0) > int(seq_before)]

    def _block_seq_now(self) -> int:
        with self._gate_lock:
            return int(getattr(self, "_block_seq", 0))

    # ── 事件层即时阻断（副作用事件一律默认拒绝，通知 type 仅用白名单）──────
    def _register_events(self) -> None:
        ctx, page = self._context, self._page
        try:
            ctx.on("page", self._on_context_page)
        except Exception:
            pass
        if page is not None:
            self._attach_page_events(page)

    def _attach_page_events(self, page) -> None:
        try:
            page.on("download", self._on_download)
            page.on("filechooser", self._on_file_chooser)
            page.on("dialog", self._on_dialog)
        except Exception:
            pass

    @staticmethod
    def _close_new_page(new_page) -> None:
        try:
            new_page.close(run_before_unload=False)
        except Exception:
            _safe_call(new_page.close)

    def _on_context_page(self, new_page) -> None:
        if new_page is None or new_page is self._page:
            return
        if self._closed:
            self._close_new_page(new_page)
            return
        # 仅当存在一次性 popup 许可时允许新页存活并消费许可；否则立即关闭。
        now_ts = time.time()
        granted_permit = None
        with self._gate_lock:
            for p in list(self._permits.values()):
                if (p.get("kind") == "popup" and not p.get("consumed")
                        and now_ts < float(p.get("expires_at") or 0)
                        and str(p.get("session_id") or "") == self.session_id
                        and str(p.get("task_id") or "") == self.task_id
                        and str(p.get("run_id") or "") == self.run_id
                        and self._is_grant_live(str(p.get("grant_id") or ""))[0]):
                    p["consumed"] = True
                    p["consumed_at"] = now_ts
                    self._gate_stats["permits_consumed"] += 1
                    granted_permit = dict(p)
                    break
        if granted_permit is not None:
            self._attach_page_events(new_page)
            self._queue_notification(self._base_event(
                "audit", "popup", url=granted_permit["url"],
                origin=self._last_known_origin, target_origin=granted_permit["origin"],
                detail="一次性 popup 许可已消费；新页后续网络仍受 context.route 前置门禁约束"))
            return
        # 先关闭新页，再记阻断审计（新页同属同一 context，网络已被 route 拦截）
        self._close_new_page(new_page)
        with self._gate_lock:
            self._gate_stats["popup_closed"] += 1
            self._record_blocked_event_locked(
                kind="popup", category="popup_blocked",
                reason="未授权弹窗/新标签页已在网络发出前拦截并立即关闭",
                gate_layer="popup")

    def _on_download(self, d) -> None:
        _safe_call(getattr(d, "cancel", None))
        durl = ""
        try:
            durl = str(getattr(d, "url", "") or "")
        except Exception:
            durl = ""
        with self._gate_lock:
            self._gate_stats["download_cancelled"] += 1
            self._record_blocked_event_locked(
                kind="download", category="download_blocked",
                reason="下载已在 context 层禁用（accept_downloads=False）并取消，无文件落盘",
                url=durl, origin=_exact_origin(durl) or self._last_known_origin,
                gate_layer="download")

    def _on_file_chooser(self, fc) -> None:
        # 绝不调用 set_files，也绝不自动选择任何路径文件
        with self._gate_lock:
            self._record_blocked_event_locked(
                kind="file_chooser", category="file_chooser_blocked",
                reason="文件选择框请求已忽略：不选择文件、不触发任何上传",
                gate_layer="file_chooser")

    def _on_dialog(self, d) -> None:
        dtype = ""
        try:
            dtype = str(getattr(d, "type", "") or "")
        except Exception:
            dtype = ""
        _safe_call(getattr(d, "dismiss", None))
        with self._gate_lock:
            self._record_blocked_event_locked(
                kind="dialog", category="dialog_dismissed",
                reason=f"JS 对话框（{dtype or 'unknown'}）默认 dismiss，避免阻塞会话",
                gate_layer="dialog", notify=False)

    def _cleanup_process(self) -> None:
        for obj, method in ((self._context, "close"), (self._pw, "stop")):
            if obj is not None:
                try:
                    getattr(obj, method)()
                except Exception:
                    pass
        self._context = None
        self._page = None
        self._pw = None
        self._started = False
        self._route_installed = False
        with self._gate_lock:
            self._gate_snapshot = {}
            self._permits.clear()
        if self.profile_dir and os.path.isdir(self.profile_dir):
            try:
                shutil.rmtree(self.profile_dir, ignore_errors=True)
            except Exception:
                pass
        self.profile_dir = ""

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            with self._gate_lock:
                self._gate_snapshot = {}
                self._permits.clear()
            if self.current_grant_id:
                self.revoke(self.current_grant_id, "会话结束")
            if self.task_id:
                self.grants.revoke_for_task(self.task_id)
            self._cleanup_process()
            self._pending_events.clear()
            self._emit(self._base_event("session_close", "session_close", detail="受控浏览器会话关闭"))

    # ── 可信上下文 ────────────────────────────────────────────────────
    def trusted_context(self, action: str = "") -> TrustedBrowserContext:
        """从真实 ``page.url`` + 作用域 DOM evaluate 构造可信浏览器上下文。"""
        if not self._started or self._page is None:
            return TrustedBrowserContext(
                app_identity=self.app_identity, session_id=self.session_id, verified=False)
        try:
            url = str(self._page.url or "")
            origin = normalize_origin(url)
        except Exception:
            return TrustedBrowserContext(
                app_identity=self.app_identity, session_id=self.session_id, verified=False)
        selector = ""
        if action and not action.strip().lower() in ORDINARY_BROWSER_ACTIONS | SENSITIVE_BROWSER_ACTIONS:
            selector = action.strip()
        try:
            dom = self._page.evaluate(_DOM_INSPECT_JS, selector or None)
        except Exception:
            return TrustedBrowserContext(
                app_identity=self.app_identity, session_id=self.session_id,
                origin=origin, url=url, verified=False)
        if not isinstance(dom, dict) or not dom.get("found"):
            return TrustedBrowserContext(
                app_identity=self.app_identity, session_id=self.session_id,
                origin=origin, url=url, element_identity="dom:document",
                element_role="document", element_type="document",
                sensitive=False, side_effect="none", verified=True)
        dom_url = str(dom.get("url") or url)
        try:
            dom_origin = normalize_origin(dom_url)
        except ValueError:
            dom_origin = ""
        if dom_origin and dom_origin != origin:
            # 实际 page.url 与 DOM location.href 不一致 ⇒ 判为不可信（可能发生跳转）
            return TrustedBrowserContext(
                app_identity=self.app_identity, session_id=self.session_id,
                origin=origin, url=url, verified=False)
        return TrustedBrowserContext(
            app_identity=self.app_identity,
            session_id=self.session_id,
            origin=origin,
            url=url,
            element_identity=str(dom.get("element_identity") or ""),
            element_role=str(dom.get("element_role") or "unknown"),
            element_type=str(dom.get("element_type") or "unknown"),
            sensitive=bool(dom.get("sensitive")),
            side_effect=str(dom.get("side_effect") or "none"),
            verified=True,
        )

    # ── 授权生命周期 ──────────────────────────────────────────────────
    def prepare_scope(self, goal: str, origins: tuple[str, ...], actions: tuple[str, ...],
                      task_id: str, run_id: str) -> GrantScope:
        """把用户确认的 goal / origins / actions 转为精确绑定的 GrantScope。"""
        if "gui_input" in {str(a).strip().lower() for a in (actions or ())}:
            raise ValueError("禁止 gui_input 通配授权；必须显式列出浏览器动作")
        norm_origins = []
        for raw in (origins or ()):
            norm_origins.append(normalize_origin(str(raw)))
        norm_actions = frozenset(
            str(a).strip().lower() for a in (actions or ())
            if str(a).strip().lower() in ORDINARY_BROWSER_ACTIONS
        )
        self.goal = str(goal or "")
        if task_id:
            self.task_id = str(task_id)
        if run_id:
            self.run_id = str(run_id)
        if not self.app_identity:
            raise RuntimeError("受控浏览器尚未启动，无法准备授权范围")
        scope = GrantScope(
            app_identity=self.app_identity,
            window_identity=self.session_id,
            actions=norm_actions,
            resources=tuple(dict.fromkeys(norm_origins)),
            goal_category="browser",
        )
        self.scope = scope
        return scope

    def _action_context(self, ctx: TrustedBrowserContext, *, action_id: str,
                        kind: str, target: str = "") -> ActionContext:
        return ActionContext(
            task_id=self.task_id,
            run_id=self.run_id,
            action_id=action_id,
            action="browser_action",
            target=target or f"browser:{kind}:{ctx.element_identity}",
            trusted_app=ctx.app_identity,
            trusted_window=self.session_id,
            trusted_url=ctx.url if ctx.verified else "",
            foreground_window=self.session_id if ctx.verified else "",
            goal_category="browser",
            semantic_verified=ctx.verified,
            control_identity=ctx.element_identity if ctx.verified else "",
            sensitive=ctx.sensitive,
            origin=ctx.origin,
            grant_service=self.grants,
            session_id=self.session_id,
        )

    def authorize(self, context: TrustedBrowserContext, action: Any,
                  *, user_approval_id: str = "", ttl_s: Optional[float] = None) -> TaskGrant:
        """用户一次任务级确认 → 创建绑定 task/run/session/origin/actions 的 TaskGrant。"""
        if not self._started:
            raise RuntimeError("受控浏览器未启动，无法授权")
        if self.scope is None:
            if not context.verified or not context.origin:
                raise ValueError("缺少真实浏览器可信上下文，拒绝创建授权")
            origins = tuple(dict.fromkeys(
                [context.origin] + [normalize_origin(o) for o in self.allowed_origins]
            ))
            self.scope = self.prepare_scope(
                self.goal, origins, tuple(sorted(ORDINARY_BROWSER_ACTIONS)),
                self.task_id, self.run_id)
        if not self.scope.resources or not self.scope.actions:
            raise ValueError("授权范围为空，拒绝创建授权")
        # 用户确认的 prepare_scope 允许在 about:blank 阶段建立授权（尚未有真实
        # page.url）；但每个动作的放行仍需真实 page.url 与 DOM 证据复核。
        if context.verified and context.origin and context.origin not in self.scope.resources:
            raise ValueError("可信上下文 origin 不在用户确认的授权范围内")
        norm = _normalize_action(action)
        act_ctx = self._action_context(context, action_id="authorize",
                                       kind=norm["kind"] or "task")
        supplied_approval = str(user_approval_id or "").strip()
        if self.on_event is None and not supplied_approval:
            raise PermissionError("缺少用户审批通道与审批 ID，拒绝创建任务级授权")
        approval_id = supplied_approval or f"user-approval-{uuid.uuid4().hex[:12]}"
        self.approval_count += 1
        decision = self._emit(self._base_event(
            "task_approval", "task_approval", origin=context.origin,
            url=context.url, detail=self.goal or "浏览器任务级授权",
            count=self.approval_count, user_approval_id=approval_id, goal=self.goal,
            app_identity=self.app_identity, origins=list(self.scope.resources),
            actions=sorted(self.scope.actions),
            ttl_s=float(ttl_s) if ttl_s is not None else DEFAULT_GRANT_TTL_S))
        if isinstance(decision, str) and decision.startswith("deny"):
            reason = decision[5:] or "用户拒绝任务级授权"
            self.grants.record_denial(act_ctx, Action(kind=norm["kind"] or "click"), reason)
            self._last_denial = reason
            raise PermissionError(reason)
        if self.on_event is not None and decision is None and not supplied_approval:
            raise PermissionError("用户未确认任务级授权，拒绝创建")
        grant = self.grants.create_grant(
            act_ctx, Action(kind=norm["kind"] or "click"),
            user_approval_id=approval_id, ttl_s=ttl_s,
            scope=self.scope, session_id=self.session_id)
        with self._lock:
            self.current_grant_id = grant.grant_id
        self._refresh_gate_snapshot(grant.grant_id, grant)
        return grant

    def revalidate(self, grant_id: str, context: TrustedBrowserContext,
                   action: Any, *, allow_sensitive: bool = False) -> tuple[bool, str]:
        """每次 dispatch 前复核：active / session / origin / 元素动作绑定 / 防重放。

        ``allow_sensitive=True`` 仅用于**刚刚取得独立用户确认**的敏感动作；此时
        仍校验授权存活、会话绑定、实际 origin 与防重放，但不把敏感动作降格为
        任务级授权可覆盖的普通动作。
        """
        norm = _normalize_action(action)
        kind = norm["kind"]
        action_id = norm["action_id"] or "act-" + uuid.uuid4().hex[:16]
        if not grant_id:
            return (False, "无有效任务授权")
        if not context.verified:
            return (False, "缺少真实浏览器可信证据，拒绝执行")
        if context.session_id != self.session_id or not self._started or self._closed:
            return (False, "受控浏览器会话已改变或已关闭")
        if not allow_sensitive and (context.sensitive or kind in SENSITIVE_BROWSER_ACTIONS):
            return (False, "敏感动作不纳入任务级授权，需独立确认")
        act_ctx = self._action_context(context, action_id=action_id, kind=kind)
        dec = evaluate_action(act_ctx, Action(kind=kind))
        if dec.effect == EFFECT_DENY:
            return (False, dec.reason)
        ok, reason = self.grants.verify_before_dispatch(
            grant_id, act_ctx, Action(kind=kind),
            enforce_scope=not allow_sensitive)
        if not ok:
            return (False, reason)
        grant = self.grants.get(grant_id)
        if grant is None or grant.session_id != self.session_id:
            return (False, "任务授权与当前受控会话不匹配")
        if not any(origin_matches(r, context.origin) for r in grant.scope.resources):
            return (False, "实际 origin 超出任务级授权范围（跨域或重定向）")
        if norm["element_identity"] and norm["element_identity"] != context.element_identity:
            return (False, "目标控件身份已改变")
        if not self.grants.bind_action(
                grant_id, action_id, kind=kind,
                element_identity=context.element_identity,
                origin=context.origin, session_id=self.session_id):
            return (False, "动作绑定冲突")
        ok, reason = self.grants.verify_action_binding(
            grant_id, action_id, kind=kind,
            element_identity=context.element_identity,
            origin=context.origin, session_id=self.session_id)
        if not ok:
            return (False, reason)
        if not self.grants.mark_action_used(grant_id, action_id):
            return (False, "同一 action_id 已在该任务授权下执行，拒绝重放")
        self._refresh_gate_snapshot(grant_id)
        return (True, "")

    def revoke(self, grant_id: str, reason: str = "") -> bool:
        ok = self.grants.revoke(grant_id, reason)
        with self._gate_lock:
            if self._gate_snapshot.get("grant_id") == grant_id:
                self._gate_snapshot = {}
        if ok:
            with self._lock:
                if self.current_grant_id == grant_id:
                    self.current_grant_id = ""
            self._emit(self._base_event(
                "grant_revoke", "grant_revoke", detail=reason or "授权撤销",
                grant_id=grant_id, reason=reason))
        return ok

    # ── 拒绝记忆 / 独立确认 ────────────────────────────────────────────
    def _deny(self, *, kind: str, reason: str, grant_id: str = "",
              context: Optional[TrustedBrowserContext] = None,
              needs_approval: bool = False, **extra) -> dict:
        self._last_denial = reason
        ctx = context or TrustedBrowserContext(
            app_identity=self.app_identity, session_id=self.session_id, verified=False)
        # 拒绝原因写入会话自身审计/last_denial；不写入全局 stateful denial 内存，
        # 避免一次跨域/写拒绝把同页面后续已获独立批准的合法动作永久拉黑。
        out = {
            "ok": False, "status": "DENIED", "denied": True, "blocked": True,
            "reason": reason,
            "action": kind, "grant_id": grant_id,
            "denial_reason": reason, "needs_approval": needs_approval,
            "approval_count": self.approval_count,
            "origin": ctx.origin, "url": ctx.url,
            "element_identity": ctx.element_identity,
            "element_role": ctx.element_role, "element_type": ctx.element_type,
            "sensitive": ctx.sensitive, "side_effect": ctx.side_effect,
        }
        out.update(extra)
        self._record_audit(out)
        return out

    def _record_audit(self, result: dict) -> None:
        with self._lock:
            self._audit.append({
                "at": time.time(),
                "action": result.get("action", ""),
                "grant_id": result.get("grant_id", ""),
                "action_id": result.get("action_id", ""),
                "ok": bool(result.get("ok")),
                "denial_reason": result.get("denial_reason", ""),
                "origin": result.get("origin", ""),
                "element_identity": result.get("element_identity", ""),
                "approval_count": result.get("approval_count", self.approval_count),
                "text_chars": result.get("text_chars", 0),
                # 绝不记录 fill 文本 / 密码值
            })

    @property
    def audit_log(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._audit]

    @property
    def blocked_events(self) -> list[dict]:
        with self._gate_lock:
            return [dict(r) for r in self._blocked_events]

    @property
    def last_denial(self) -> str:
        return self._last_denial

    def _independent_confirm(self, *, kind: str, context: TrustedBrowserContext,
                             reason: str, grant_id: str,
                             event_type: str = "sensitive_confirm",
                             target_origin: str = "", url: str = "",
                             extra: Optional[dict] = None) -> tuple[bool, str]:
        """按契约 §2.4 白名单 type 发出独立确认；仅 allow_once/allow_task 视为批准。"""
        if event_type not in APPROVAL_EVENT_TYPES:
            event_type = "sensitive_confirm"
        with self._lock:
            self.approval_count += 1
            count = self.approval_count
        ev = self._base_event(
            event_type, kind, origin=context.origin, target_origin=target_origin,
            url=url or context.url, detail=reason,
            reason=reason, grant_id=grant_id, count=count,
            app_identity=context.app_identity,
            element_identity=context.element_identity,
            element_role=context.element_role, element_type=context.element_type,
            side_effect=context.side_effect, sensitive=context.sensitive,
        )
        if extra:
            ev.update(extra)
        response = self._emit(ev)
        if self._is_approved(response):
            return (True, "")
        diag = ""
        if isinstance(response, str) and response.startswith("deny:"):
            diag = response[5:] or ""
        if not diag and isinstance(response, str) and response.startswith("deny"):
            diag = "用户拒绝"
        if not diag:
            diag = reason or "用户未批准（None / 非 allow_once 返回值一律拒绝）"
        return (False, diag)

    def _gate(self, kind: str, selector: str, *, grant_id: str = "",
              target_origin: str = "", extra_reason: str = "") -> dict:
        """统一前置门禁：grant 存活核验 + 当前页 origin 范围 + 敏感确认 + revalidate。"""
        if not self._started or self._page is None:
            return {"ok": False, "status": "NOT RUN", "blocked": True,
                    "denied": True, "reason": "受控浏览器未启动"}
        gid = grant_id or self.current_grant_id
        # 先核验授权存活，再读取可信 DOM：撤销/过期必须立刻给出“失效”原因，
        # 且不得在授权已失效时依赖页面状态（避免导航中页面给出误导性拒绝原因）。
        ok_live, grant, live_reason = self._is_grant_live(gid)
        if not ok_live or grant is None:
            self._refresh_gate_snapshot(gid)
            return self._deny(kind=kind, reason=live_reason or "任务授权已失效",
                              grant_id=gid, context=self.trusted_context(""),
                              needs_approval=True)
        self._refresh_gate_snapshot(gid, grant)
        ctx = self.trusted_context(selector)
        if not ctx.verified or not ctx.origin:
            return self._deny(kind=kind, reason="无法从真实浏览器读取可信 URL/DOM 证据",
                              grant_id=gid, context=ctx, needs_approval=False)
        if not any(origin_matches(r, ctx.origin) for r in grant.scope.resources):
            return self._deny(
                kind=kind, grant_id=gid, context=ctx, needs_approval=True,
                reason=f"当前页面 origin {ctx.origin} 超出任务级授权范围，拒绝操作")
        if selector:
            try:
                if self._page.locator(selector).count() == 0:
                    return self._deny(kind=kind, reason="目标元素不存在",
                                      grant_id=gid, context=ctx, needs_approval=False)
            except Exception as exc:
                return self._deny(kind=kind, reason=f"选择器不可用: {exc}",
                                  grant_id=gid, context=ctx, needs_approval=False)
        allow_sensitive = False
        if ctx.sensitive or kind in SENSITIVE_BROWSER_ACTIONS:
            ev_type, ckind = "sensitive_confirm", kind
            if ctx.side_effect == "download":
                ev_type, ckind = "download", "download"
            elif ctx.side_effect == "popup":
                ev_type, ckind = "popup", "popup"
            elif ctx.element_type == "file":
                ev_type, ckind = "file_chooser", "file_chooser"
            elif ckind not in ("submit", "password"):
                ckind = (ctx.side_effect if ctx.side_effect not in ("none", "unknown") else kind)
            ok, reason = self._independent_confirm(
                kind=ckind, context=ctx, event_type=ev_type,
                reason=(extra_reason or f"控件副作用 {ctx.side_effect} / 敏感动作需独立确认"),
                grant_id=gid)
            if not ok:
                return self._deny(kind=kind, reason=reason, grant_id=gid,
                                  context=ctx, needs_approval=True)
            allow_sensitive = True
        with self._lock:
            self._action_seq += 1
            action_id = f"{kind}-{self.session_id}-{self._action_seq}"
        ok, reason = self.revalidate(gid, ctx, {
            "action_id": action_id, "kind": kind,
            "element_identity": ctx.element_identity},
            allow_sensitive=allow_sensitive)
        if not ok:
            return self._deny(kind=kind, reason=reason, grant_id=gid,
                              context=ctx, needs_approval=False)
        self._refresh_gate_snapshot(gid, grant)
        return {"ok": True, "ctx": ctx, "grant_id": gid, "action_id": action_id}

    def _success(self, *, kind: str, ctx: TrustedBrowserContext, grant_id: str,
                 action_id: str, **extra) -> dict:
        out = {
            "ok": True, "status": "OK", "action": kind,
            "grant_id": grant_id, "action_id": action_id,
            "approval_count": self.approval_count,
            "denial_reason": "", "needs_approval": False,
            "origin": ctx.origin, "url": ctx.url,
            "element_identity": ctx.element_identity,
            "element_role": ctx.element_role, "element_type": ctx.element_type,
            "sensitive": ctx.sensitive, "side_effect": ctx.side_effect,
            "app_identity": ctx.app_identity, "session_id": ctx.session_id,
        }
        out.update(extra)
        self._record_audit(out)
        return out

    # ── 结构化动作辅助 ────────────────────────────────────────────────
    def _update_cached_location(self) -> None:
        try:
            u = str(self._page.url or "") if self._page is not None else ""
        except Exception:
            return
        self._last_known_url = u
        o = _exact_origin(u)
        if o:
            self._last_known_origin = o
        with self._gate_lock:
            if self._gate_snapshot:
                self._gate_snapshot["current_origin"] = self._last_known_origin

    def _next_action_id(self, kind: str) -> str:
        with self._lock:
            self._action_seq += 1
            return f"{kind}-{self.session_id}-{self._action_seq}"

    def _precheck_action_grant(self, gid: str, action_kind: str, *,
                               scope_action: Optional[str] = None,
                               require_page_origin_in_scope: bool = False
                               ) -> tuple[bool, str, Optional[TaskGrant]]:
        ok, g, reason = self._is_grant_live(gid)
        if not ok or g is None:
            self._refresh_gate_snapshot(gid)
            return (False, reason, None)
        sa = action_kind if scope_action is None else scope_action
        if sa and sa not in g.scope.actions:
            return (False, f"动作类型 {sa} 不在任务授权范围内", g)
        if require_page_origin_in_scope:
            cur_origin = _exact_origin(str(self._page.url or "")) if self._page else ""
            if not cur_origin or not any(origin_matches(r, cur_origin) for r in g.scope.resources):
                return (False, f"当前页面 origin {cur_origin or '未知'} 超出任务级授权范围", g)
        self._refresh_gate_snapshot(gid, g)
        return (True, "", g)

    def _revalidate_action(self, gid: str, ctx: TrustedBrowserContext, kind: str,
                           *, allow_sensitive: bool = False,
                           action_id: str = "") -> tuple[bool, str, str]:
        aid = action_id or self._next_action_id(kind)
        ok, reason = self.revalidate(gid, ctx, {
            "action_id": aid, "kind": kind,
            "element_identity": ctx.element_identity,
        }, allow_sensitive=allow_sensitive)
        return (ok, reason, aid)

    def _click_aftermath(self, *, kind: str, ctx: TrustedBrowserContext,
                         grant_id: str, action_id: str, seq_before: int,
                         **extra) -> dict:
        # 泵出点击后异步投递的 popup/download/route 事件，保证阻断审计完整
        try:
            self._page.wait_for_timeout(60)
        except Exception:
            pass
        blocks = self._route_blocks_since(seq_before)
        self._flush_pending_events()
        self._update_cached_location()
        after_url = self._last_known_url
        after_origin = self._last_known_origin
        common = dict(
            url_after=after_url, origin_after=after_origin,
            side_effect_blocked=bool(blocks),
            blocked_side_effects=len(blocks),
        )
        if blocks:
            common.update({
                "side_effect_reason": (
                    "点击已派发，越权网络/导航副作用已在发出前拦截，目标 origin/服务器计数未变"),
                "blocked_details": [{
                    "method": b.get("method"), "url": b.get("url"),
                    "category": b.get("category"), "reason": b.get("reason"),
                    "target_origin": b.get("target_origin", ""),
                } for b in blocks[:10]],
            })
        common.update(extra)
        return self._success(kind=kind, ctx=ctx, grant_id=grant_id,
                             action_id=action_id, **common)

    def _do_click(self, selector: str, *, kind: str, ctx: TrustedBrowserContext,
                  gid: str, action_id: str, seq_before: int,
                  **extra) -> dict:
        try:
            self._page.locator(selector).first.click(timeout=self.timeout_ms)
        except Exception as exc:
            blocks = self._route_blocks_since(seq_before)
            if blocks:
                # click 已派发，但越权导航/写请求被 route 层在发出前 abort（如 net::ERR_FAILED）
                return self._click_aftermath(
                    kind=kind, ctx=ctx, grant_id=gid, action_id=action_id,
                    seq_before=seq_before, click_exception=str(exc)[:200], **extra)
            self._flush_pending_events()
            self._update_cached_location()
            return self._deny(
                kind=kind, reason=f"点击失败: {type(exc).__name__}: {exc}",
                grant_id=gid, context=ctx, blocked=False,
                side_effect_blocked=False)
        return self._click_aftermath(
            kind=kind, ctx=ctx, grant_id=gid, action_id=action_id,
            seq_before=seq_before, **extra)

    # ── 结构化动作 ────────────────────────────────────────────────────
    def navigate(self, url: str, *, grant_id: str = "") -> dict:
        gid = grant_id or self.current_grant_id
        if not self._started or self._page is None:
            return {"ok": False, "status": "NOT RUN", "blocked": True,
                    "denied": True, "reason": "受控浏览器未启动"}
        try:
            target_origin = normalize_origin(str(url))
        except ValueError as exc:
            return self._deny(kind="navigate", reason=f"目标 URL 不可信: {exc}",
                              grant_id=gid, blocked=True)
        self._update_cached_location()
        ok_pre, pre_reason, grant = self._precheck_action_grant(gid, "navigate")
        if not ok_pre or grant is None:
            return self._deny(kind="navigate", reason=pre_reason, grant_id=gid,
                              context=self.trusted_context(""),
                              needs_approval=True, blocked=True)

        in_scope = any(origin_matches(r, target_origin) for r in grant.scope.resources)
        permit_id = ""
        if not in_scope:
            ctx_before = self.trusted_context("")
            ok, reason = self._independent_confirm(
                kind="navigate", event_type="cross_origin_navigate",
                context=ctx_before, target_origin=target_origin, url=str(url),
                reason=f"目标 origin {target_origin} 超出任务级授权范围，需一次性跨域导航确认",
                grant_id=gid)
            if not ok:
                return self._deny(
                    kind="navigate",
                    reason=f"目标 origin {target_origin} 超出任务级授权范围：{reason}",
                    grant_id=gid, context=ctx_before, needs_approval=True,
                    blocked=True, target_origin=target_origin)
            # 审批返回后再次核验 grant TTL / 撤销 / task/run/session
            ok2, reason2, grant2 = self._precheck_action_grant(gid, "navigate")
            if not ok2 or grant2 is None:
                return self._deny(kind="navigate", reason=f"审批后授权复核未通过：{reason2}",
                                  grant_id=gid, needs_approval=False, blocked=True)
            p = self._issue_permit(kind="cross_origin_navigate", url=str(url),
                                   method="GET", grant_id=gid, ttl_s=60.0)
            permit_id = p["permit_id"]

        self._update_cached_location()
        seq_before = self._block_seq_now()
        shims_before = int(getattr(self, "_redirect_shims", 0))
        try:
            self._page.goto(str(url), wait_until="domcontentloaded",
                            timeout=self.timeout_ms)
            # 逐跳重定向 shim 会触发后续顶层导航；等待其完成或被前置门禁阻断
            if int(getattr(self, "_redirect_shims", 0)) > shims_before:
                last_shims = -1
                stable = 0
                for _ in range(30):
                    try:
                        self._page.wait_for_timeout(40)
                    except Exception:
                        break
                    self._update_cached_location()
                    if self._route_blocks_since(seq_before):
                        break
                    cur_shims = int(getattr(self, "_redirect_shims", 0))
                    if cur_shims == last_shims and self._last_known_url != str(url):
                        stable += 1
                        if stable >= 3:
                            break
                    else:
                        stable = 0
                    last_shims = cur_shims
        except Exception as exc:
            blocks = self._route_blocks_since(seq_before)
            self._flush_pending_events()
            self._update_cached_location()
            if blocks:
                first = blocks[0]
                cross_doc = any(b.get("category") == "cross_origin_document_blocked"
                                for b in blocks)
                redirected = any(b.get("redirected") for b in blocks)
                reason = (
                    "前置门禁已在请求发出前拦截越界导航/重定向（目标服务器计数未增加）："
                    f"{first.get('reason') or ''}")
                return self._deny(
                    kind="navigate", reason=reason, grant_id=gid,
                    context=self.trusted_context(""), needs_approval=False,
                    blocked=True, blocked_count=len(blocks),
                    redirect_blocked=bool(cross_doc),
                    redirect_detected=bool(redirected or cross_doc),
                    blocked_target_origin=first.get("target_origin", ""),
                    page_origin_now=self._last_known_origin,
                    navigation_error=f"{type(exc).__name__}: {str(exc)[:200]}")
            return self._deny(
                kind="navigate",
                reason=f"浏览器导航失败: {type(exc).__name__}: {str(exc)[:300]}",
                grant_id=gid, blocked=False, redirect_detected=False)

        blocks = self._route_blocks_since(seq_before)
        self._flush_pending_events()
        self._update_cached_location()
        # 逐跳重定向 shim 的后续导航被阻断时 goto 可能不抛异常，必须依据门禁审计如实判失败
        redirect_blocks = [b for b in blocks
                           if b.get("gate_layer") == "route_redirect"
                           or b.get("redirected")]
        if redirect_blocks:
            first = redirect_blocks[0]
            return self._deny(
                kind="navigate",
                reason="前置门禁已在请求发出前拦截越界重定向跳点（目标服务器计数未增加）："
                       f"{first.get('reason') or ''}",
                grant_id=gid, context=self.trusted_context(""),
                needs_approval=False, blocked=True, blocked_count=len(blocks),
                redirect_blocked=True, redirect_detected=True,
                blocked_target_origin=first.get("target_origin", ""),
                page_origin_now=self._last_known_origin,
                side_effect_blocked=True, blocked_side_effects=len(blocks))
        actual_url, actual_origin = self._last_known_url, self._last_known_origin
        if actual_origin != target_origin:
            # 后置 origin 检查仅用于偏差检测与审计，绝不称为“已在发出前阻断”
            return self._deny(
                kind="navigate",
                reason=f"后置审计检测到导航落点 origin {actual_origin or '不可信'} "
                       f"与批准目标 {target_origin} 不一致，后续任务级授权不覆盖",
                grant_id=gid, context=self.trusted_context(""),
                needs_approval=True, blocked=True, redirect_detected=True,
                actual_url=actual_url)
        final_ctx = self.trusted_context("")
        self._refresh_gate_snapshot(gid, grant)
        if not in_scope:
            pstat = self._permit_status(permit_id) if permit_id else {}
            ok_live, _g, why = self._is_grant_live(gid)
            if not ok_live:
                return self._deny(kind="navigate", reason=f"导航后授权已失效：{why}",
                                  grant_id=gid, context=final_ctx, blocked=False)
            return self._success(
                kind="navigate", ctx=final_ctx, grant_id=gid,
                action_id=self._next_action_id("navigate"),
                actual_url=actual_url, approved_cross_origin=True,
                permit_consumed=bool(pstat.get("consumed")), redirect_detected=False,
                side_effect_blocked=bool(blocks), blocked_side_effects=len(blocks),
                note="一次性跨域导航许可仅放行本次目标；任务级授权 origin 范围未扩大")

        ok, reason, action_id = self._revalidate_action(gid, final_ctx, "navigate")
        if not ok:
            return self._deny(kind="navigate", reason=reason, grant_id=gid,
                              context=final_ctx, blocked=False)
        return self._success(
            kind="navigate", ctx=final_ctx, grant_id=gid, action_id=action_id,
            actual_url=actual_url, redirect_detected=False,
            side_effect_blocked=bool(blocks), blocked_side_effects=len(blocks))

    def read(self, *, grant_id: str = "") -> dict:
        gate = self._gate("read", "", grant_id=grant_id)
        if not gate.get("ok"):
            self._flush_pending_events()
            return gate
        try:
            payload = self._page.evaluate(_DOM_READ_JS)
        except Exception as exc:
            return self._deny(kind="read",
                              reason=f"DOM 读取失败: {type(exc).__name__}: {exc}",
                              grant_id=gate["grant_id"], context=gate["ctx"],
                              blocked=False)
        self._flush_pending_events()
        result = self._success(
            kind="read", ctx=gate["ctx"], grant_id=gate["grant_id"],
            action_id=gate["action_id"],
            text_preview=str(payload.get("text_preview") or ""),
            text_chars=int(payload.get("text_chars") or 0),
            page_title=str(payload.get("title") or ""))
        # 页面标题仅作展示信息，绝不是权限证据
        return result

    def scroll(self, dy: int = 0, dx: int = 0, *, grant_id: str = "") -> dict:
        gate = self._gate("scroll", "", grant_id=grant_id)
        if not gate.get("ok"):
            self._flush_pending_events()
            return gate
        try:
            self._page.mouse.wheel(int(dx), int(dy))
        except Exception as exc:
            return self._deny(kind="scroll",
                              reason=f"滚动失败: {type(exc).__name__}: {exc}",
                              grant_id=gate["grant_id"], context=gate["ctx"],
                              blocked=False)
        self._flush_pending_events()
        return self._success(kind="scroll", ctx=gate["ctx"],
                             grant_id=gate["grant_id"], action_id=gate["action_id"],
                             dy=int(dy), dx=int(dx))

    def click(self, selector: str, *, grant_id: str = "") -> dict:
        gid = grant_id or self.current_grant_id
        if not self._started or self._page is None:
            return {"ok": False, "status": "NOT RUN", "blocked": True,
                    "denied": True, "reason": "受控浏览器未启动"}
        self._update_cached_location()
        ok_live, live_reason, grant = self._precheck_action_grant(gid, "click")
        if not ok_live or grant is None:
            return self._deny(kind="click", reason=live_reason, grant_id=gid,
                              needs_approval=True, blocked=True)

        ctx_probe = self.trusted_context(selector)
        if not ctx_probe.verified or not ctx_probe.origin:
            return self._deny(kind="click", reason="无法读取真实浏览器可信上下文",
                              grant_id=gid, context=ctx_probe, blocked=True)
        if not any(origin_matches(r, ctx_probe.origin) for r in grant.scope.resources):
            return self._deny(
                kind="click",
                reason=f"当前页面 origin {ctx_probe.origin} 超出任务级授权范围，拒绝点击",
                grant_id=gid, context=ctx_probe, needs_approval=True, blocked=True)
        try:
            info = self._page.evaluate(_ELEMENT_INFO_JS, str(selector))
        except Exception as exc:
            return self._deny(kind="click", reason=f"DOM 预判读取失败: {exc}",
                              grant_id=gid, context=ctx_probe, blocked=False)
        if not isinstance(info, dict) or not info.get("found"):
            return self._deny(kind="click", reason="目标元素不存在",
                              grant_id=gid, context=ctx_probe, blocked=False)

        tag = str(info.get("tag") or "")
        link_url = str(info.get("href") or "")
        link_origin = _exact_origin(link_url) if link_url else ""
        is_submit = bool(info.get("isSubmit")) or ctx_probe.side_effect == "form_submit"
        target = str(info.get("target") or "")
        has_download = bool(info.get("hasDownload")) or ctx_probe.side_effect == "download"
        is_file_input = info.get("type") == "file"

        # 1) 新窗口/标签（target=_blank 等）预判 -> type="popup" 独立确认
        if target == "_blank" or (ctx_probe.side_effect == "popup" and not is_submit):
            ok, why = self._independent_confirm(
                kind="popup", event_type="popup", context=ctx_probe,
                url=link_url or ctx_probe.url, target_origin=link_origin,
                reason="新窗口/新标签页默认拒绝，需一次性独立确认", grant_id=gid)
            if not ok:
                return self._deny(kind="click", reason=f"popup 未获批准：{why}",
                                  grant_id=gid, context=ctx_probe,
                                  needs_approval=True, blocked=True)
            ok_pre, why_pre, _g = self._precheck_action_grant(gid, "click")
            if not ok_pre:
                return self._deny(kind="click", reason=why_pre, grant_id=gid,
                                  context=ctx_probe, blocked=True)
            if link_url:
                self._issue_permit(kind="popup", url=link_url, method="GET",
                                   grant_id=gid, ttl_s=60.0)
                if link_origin and not any(origin_matches(r, link_origin)
                                          for r in grant.scope.resources):
                    self._issue_permit(kind="cross_origin_navigate", url=link_url,
                                       method="GET", grant_id=gid, ttl_s=60.0)
            ok_r, why_r, aid = self._revalidate_action(
                gid, ctx_probe, "click", allow_sensitive=True)
            if not ok_r:
                return self._deny(kind="click", reason=why_r, grant_id=gid,
                                  context=ctx_probe, blocked=True)
            return self._do_click(selector, kind="click", ctx=ctx_probe, gid=gid,
                                  action_id=aid, seq_before=self._block_seq_now(),
                                  popup_approved=True)

        # 2) 下载预判 -> type="download" 独立确认（即便允许，context 仍禁落盘）
        if has_download:
            ok, why = self._independent_confirm(
                kind="download", event_type="download", context=ctx_probe,
                url=link_url or ctx_probe.url, target_origin=link_origin,
                reason="下载请求默认拒绝，需独立确认；确认也不自动落盘未核验文件",
                grant_id=gid)
            if not ok:
                return self._deny(kind="click", reason=f"下载未获批准：{why}",
                                  grant_id=gid, context=ctx_probe,
                                  needs_approval=True, blocked=True)
            ok_r, why_r, aid = self._revalidate_action(
                gid, ctx_probe, "click", allow_sensitive=True)
            if not ok_r:
                return self._deny(kind="click", reason=why_r, grant_id=gid,
                                  context=ctx_probe, blocked=True)
            return self._do_click(selector, kind="click", ctx=ctx_probe, gid=gid,
                                  action_id=aid, seq_before=self._block_seq_now(),
                                  download_approved_once=True)

        # 3) 文件选择框预判 -> type="file_chooser" 独立确认；绝不 set_files/自动上传
        if is_file_input:
            ok, why = self._independent_confirm(
                kind="file_chooser", event_type="file_chooser", context=ctx_probe,
                reason="文件选择框默认拒绝；即便确认也绝不自动选择或上传文件",
                grant_id=gid)
            if not ok:
                return self._deny(kind="click", reason=f"文件选择未获批准：{why}",
                                  grant_id=gid, context=ctx_probe,
                                  needs_approval=True, blocked=True)
            ok_r, why_r, aid = self._revalidate_action(
                gid, ctx_probe, "click", allow_sensitive=True)
            if not ok_r:
                return self._deny(kind="click", reason=why_r, grant_id=gid,
                                  context=ctx_probe, blocked=True)
            return self._do_click(selector, kind="click", ctx=ctx_probe, gid=gid,
                                  action_id=aid, seq_before=self._block_seq_now(),
                                  file_chooser_approved=True)

        # 4) 表单提交预判 -> sensitive_confirm（kind=submit）+ 一次性精确写许可
        if is_submit:
            submit_url = str(info.get("formAction") or ctx_probe.url or "")
            form_method = str(info.get("formMethod") or "GET").upper()
            submit_origin = _exact_origin(submit_url) or ctx_probe.origin
            ok, why = self._independent_confirm(
                kind="submit", event_type="sensitive_confirm", context=ctx_probe,
                url=submit_url, target_origin=submit_origin,
                reason=f"表单提交（{form_method} -> {submit_origin}）需独立确认",
                grant_id=gid, extra={"method": form_method})
            if not ok:
                return self._deny(
                    kind="submit",
                    reason=f"敏感表单提交未获独立批准，已在点击前阻断：{why}",
                    grant_id=gid, context=ctx_probe, needs_approval=True, blocked=True)
            ok_pre, why_pre, _g = self._precheck_action_grant(gid, "click")
            if not ok_pre:
                return self._deny(kind="submit", reason=f"审批后授权复核未通过：{why_pre}",
                                  grant_id=gid, context=ctx_probe, blocked=True)
            ok_r, why_r, aid = self._revalidate_action(
                gid, ctx_probe, "submit", allow_sensitive=True)
            if not ok_r:
                return self._deny(kind="submit", reason=why_r, grant_id=gid,
                                  context=ctx_probe, blocked=True)
            self._refresh_gate_snapshot(gid, grant)
            write_pid = ""
            if form_method not in SAFE_HTTP_METHODS:
                wp = self._issue_permit(kind="submit", url=submit_url,
                                        method=form_method, grant_id=gid, ttl_s=120.0)
                write_pid = wp["permit_id"]
            if submit_origin and not any(origin_matches(r, submit_origin)
                                        for r in grant.scope.resources):
                if form_method in SAFE_HTTP_METHODS:
                    self._issue_permit(kind="cross_origin_navigate", url=submit_url,
                                       method="GET", grant_id=gid, ttl_s=60.0)
            seq_before = self._block_seq_now()
            res = self._do_click(
                selector, kind="submit", ctx=ctx_probe, gid=gid, action_id=aid,
                seq_before=seq_before, write_permit_id=write_pid,
                method=form_method)
            # 以一次性写许可实际消费 / 浏览器真实提交证据校准 ok，绝不谎报 POST 成功
            wstat = self._permit_status(write_pid) if write_pid else {}
            permit_consumed = bool(wstat.get("consumed")) if write_pid else True
            res["permit_consumed"] = permit_consumed
            if write_pid and not permit_consumed:
                res["ok"] = False
                res["status"] = "DENIED"
                res["denied"] = True
                res["blocked"] = True
                reason_nosubmit = "写许可未被消费：浏览器原生表单校验未通过或提交未触发，POST 未发出"
                res["reason"] = reason_nosubmit
                res["denial_reason"] = reason_nosubmit
                with self._lock:
                    for entry in reversed(self._audit):
                        if entry.get("action_id") == aid:
                            entry["ok"] = False
                            entry["denial_reason"] = reason_nosubmit
                            break
            return res

        # 5) 普通 <a href> 跨域链接预判 -> cross_origin_navigate 独立确认
        if tag == "a" and link_url and link_origin:
            if not any(origin_matches(r, link_origin) for r in grant.scope.resources):
                ok, why = self._independent_confirm(
                    kind="navigate", event_type="cross_origin_navigate",
                    context=ctx_probe, target_origin=link_origin, url=link_url,
                    reason=f"链接目标 origin {link_origin} 超出任务级授权范围，需独立确认",
                    grant_id=gid)
                if not ok:
                    return self._deny(
                        kind="click",
                        reason=f"链接目标 origin {link_origin} 超出任务级授权范围：{why}",
                        grant_id=gid, context=ctx_probe, needs_approval=True,
                        blocked=True, target_origin=link_origin)
                ok_pre, why_pre, _g = self._precheck_action_grant(gid, "click")
                if not ok_pre:
                    return self._deny(kind="click", reason=why_pre, grant_id=gid,
                                      context=ctx_probe, blocked=True)
                self._issue_permit(kind="cross_origin_navigate", url=link_url,
                                   method="GET", grant_id=gid, ttl_s=60.0)
                ok_r, why_r, aid = self._revalidate_action(
                    gid, ctx_probe, "click", allow_sensitive=False)
                if not ok_r:
                    return self._deny(kind="click", reason=why_r, grant_id=gid,
                                      context=ctx_probe, blocked=True)
                return self._do_click(
                    selector, kind="click", ctx=ctx_probe, gid=gid, action_id=aid,
                    seq_before=self._block_seq_now(), approved_cross_origin=True)

        # 6) 普通同域 click / 其他敏感 DOM click
        allow_sensitive = bool(ctx_probe.sensitive)
        if allow_sensitive:
            ok, why = self._independent_confirm(
                kind="click", event_type="sensitive_confirm", context=ctx_probe,
                reason=f"敏感/未知副作用控件（{ctx_probe.side_effect}）需独立确认",
                grant_id=gid)
            if not ok:
                return self._deny(kind="click", reason=f"敏感点击未获批准：{why}",
                                  grant_id=gid, context=ctx_probe,
                                  needs_approval=True, blocked=True)
        ok_pre, why_pre, _g = self._precheck_action_grant(gid, "click")
        if not ok_pre:
            return self._deny(kind="click", reason=why_pre, grant_id=gid,
                              context=ctx_probe, blocked=True)
        ok_r, why_r, aid = self._revalidate_action(
            gid, ctx_probe, "click", allow_sensitive=allow_sensitive)
        if not ok_r:
            return self._deny(kind="click", reason=why_r, grant_id=gid,
                              context=ctx_probe, blocked=False)
        self._refresh_gate_snapshot(gid, grant)
        return self._do_click(selector, kind="click", ctx=ctx_probe, gid=gid,
                              action_id=aid, seq_before=self._block_seq_now())

    def fill(self, selector: str, text: str, *, grant_id: str = "") -> dict:
        ctx_probe = self.trusted_context(selector)
        kind = "password" if ctx_probe.element_type == "password" else "fill"
        gate = self._gate(kind, selector, grant_id=grant_id)
        if not gate.get("ok"):
            self._flush_pending_events()
            return gate
        try:
            self._page.locator(selector).first.fill(str(text), timeout=self.timeout_ms)
        except Exception as exc:
            self._flush_pending_events()
            return self._deny(kind=kind,
                              reason=f"填写失败: {type(exc).__name__}: {exc}",
                              grant_id=gate["grant_id"], context=gate["ctx"],
                              blocked=False)
        self._flush_pending_events()
        # 审计只记录字符数，绝不记录文本内容
        return self._success(kind=kind, ctx=gate["ctx"],
                             grant_id=gate["grant_id"], action_id=gate["action_id"],
                             text_chars=len(str(text)))


def _safe_call(fn, *args) -> None:
    try:
        fn(*args)
    except Exception:
        pass
