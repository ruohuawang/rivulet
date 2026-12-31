"""P0-1 浏览器任务执行核心（Qt-free）：单所有者线程会话、一次任务授权与真实工具调度。

链路：
DesktopController.submit（明确浏览意图 / 显式入口）
  -> BrowserTaskService（真实 task_id / run_id，事件投放到 runtime / controller）
  -> BrowserTaskRunner（唯一 owner 线程创建/使用/关闭 ControlledBrowserSession）
  -> core.AgentLoop + core.ToolRegistry.dispatch（生产 OpenAI tool_calls 循环）
  -> browser_navigate / browser_read / browser_scroll / browser_click / browser_fill
  -> JSON 字符串 tool message 回传模型，action / action.result 事件进入工作台投影。

安全约束：
- 只有显式浏览器入口/mode/source、/browser 前缀或明确浏览意图 + URL 才路由到此；
  普通桌面/CUA 任务继续走原有 runtime.submit 路径。
- 会话构造、start/navigate/read/scroll/click/fill/authorize/close 全部在同一个
  专用 threading.Thread 内执行；外部只通过有界 queue.Queue 投递命令并有界等待。
- 任务级审批在任务工作线程调用（不占用 owner 线程、不阻塞 Qt 主线程）；通过后仅在
  获得真实 active grant 后才执行范围内工具，工具内复用 grant_id 且零重复审批。
- 本模块不 import PySide6；Qt queued signal 审批桥见 browser_wiring.py。
"""
from __future__ import annotations

import inspect
import json
import queue
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Optional
from urllib.parse import urlsplit

from rivulet.core import AgentLoop, ToolRegistry
from rivulet.kernel.task_grants import (
    DEFAULT_GRANT_TTL_S, TaskGrantService, normalize_origin,
)

BROWSER_SCOPE_ACTIONS = ("navigate", "read", "click", "scroll", "fill")
BROWSER_TOOL_NAMES = (
    "browser_navigate", "browser_read", "browser_scroll", "browser_click", "browser_fill",
)
BROWSER_TOOL_TO_ACTION = {
    "browser_navigate": "navigate",
    "browser_read": "read",
    "browser_scroll": "scroll",
    "browser_click": "click",
    "browser_fill": "fill",
}

# 契约 §2.4：C 的独立确认事件白名单；另兼容基线适配器的 independent_approval。
INDEPENDENT_EVENT_TYPES = frozenset({
    "sensitive_confirm", "cross_origin_navigate", "popup", "download",
    "file_chooser", "write_request", "independent_approval", "sensitive_event",
})
NOTIFY_EVENT_TYPES = frozenset({
    "session_start", "session_close", "grant_revoke", "audit", "blocked",
    "pre_gate_deny", "info",
})

DEFAULT_BROWSER_SYSTEM_PROMPT = (
    "你是 Rivulet 受控浏览器任务代理。只能使用 browser_navigate / browser_read / "
    "browser_scroll / browser_click / browser_fill 工具完成任务；根据每次工具返回的 "
    "JSON 真实结果（url、text_preview 等）判断下一步，不要臆造页面内容。范围内动作"
    "复用同一份任务授权，不要重复请求审批。完成后用简洁中文回答并引用页面真实内容。"
)

TOOLS_JSON_PATH = Path(__file__).resolve().parents[1] / "tools.json"
_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+", re.IGNORECASE)

# 少量知名站点的规范 origin 映射：仅用于生成**候选域名**，绝不是已授权目标。
# 用户仍必须在审批面板看到并确认真实候选 origin，才允许建立范围并导航。
_KNOWN_SITE_ORIGINS: dict[str, str] = {
    "huggingface": "https://huggingface.co",
    "huggingface.co": "https://huggingface.co",
    "hf.co": "https://huggingface.co",
    "github": "https://github.com",
    "github.com": "https://github.com",
    "wikipedia": "https://en.wikipedia.org",
    "wikipedia.org": "https://en.wikipedia.org",
    "bing": "https://www.bing.com",
    "bing.com": "https://www.bing.com",
    "google": "https://www.google.com",
    "google.com": "https://www.google.com",
    "baidu": "https://www.baidu.com",
    "baidu.com": "https://www.baidu.com",
    "youtube": "https://www.youtube.com",
    "youtube.com": "https://www.youtube.com",
    "bilibili": "https://www.bilibili.com",
    "bilibili.com": "https://www.bilibili.com",
    "reddit": "https://www.reddit.com",
    "reddit.com": "https://www.reddit.com",
    "stackoverflow": "https://stackoverflow.com",
    "stackoverflow.com": "https://stackoverflow.com",
    "pypi": "https://pypi.org",
    "pypi.org": "https://pypi.org",
}
_KNOWN_SITE_RE = re.compile(
    r"(?<![a-z0-9._-])("
    + "|".join(re.escape(k) for k in sorted(_KNOWN_SITE_ORIGINS, key=len, reverse=True))
    + r")(?![a-z0-9._-])",
    re.IGNORECASE,
)

# 明确浏览意图短语（配合 URL 或知名站点候选才自动路由；普通桌面/像素操作一律排除）
_BROWSE_INTENT_RE = re.compile(
    r"(浏览网页|浏览该网页|浏览网站|打开浏览器|启动浏览器|在浏览器[里中]|"
    r"用浏览器|使用浏览器|浏览器打开|读取网页|网页阅读|"
    r"\bbrowse\b|\bbrowser\b|open\s+in\s+browser|read\s+(?:this|the)\s+(?:web\s*page|page)\b|"
    r"\bvisit\s+https?://)",
    re.IGNORECASE,
)
# 裸知名站点名（如「进入huggingface」）需要少量导航动词作为结构信号，而非穷举业务词。
_NAVIGATION_INTENT_RE = re.compile(
    r"(进入|打开|访问|浏览|查看|搜索|查询|查找|"
    r"\bopen\b|\bvisit\b|\bgo\s+to\b|\bsearch\b|\blook\s+up\b|\bnavigate\s+to\b)",
    re.IGNORECASE,
)
_PIXEL_CUA_RE = re.compile(
    r"(截图桌面|全屏截图|桌面图标|鼠标点击屏幕|点击屏幕|像素|屏幕坐标|记事本|notepad)",
    re.IGNORECASE,
)
_EXPLICIT_COMPUTER_MODES = frozenset({"computer", "desktop", "cua", "stream"})
_EXPLICIT_BROWSER_MODES = frozenset({"browser", "browse"})
_EXPLICIT_BROWSER_SOURCES = frozenset({"browser", "quick_browser"})


def extract_urls(text: str) -> list[str]:
    """提取文本中的 http(s) URL（仅去掉末尾常见标点）。"""
    out = []
    for m in _URL_RE.findall(str(text or "")):
        cleaned = m.rstrip(".,;:!?，。；！）】")
        if cleaned:
            out.append(cleaned)
    return out


def _candidate_origin(raw: str) -> str:
    """规范为 ``scheme://host[:port]``（省略 http:80 / https:443 默认端口）。"""
    norm = normalize_origin(raw)
    parts = urlsplit(norm)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    default_port = 443 if parts.scheme == "https" else 80
    if parts.port == default_port:
        return f"{parts.scheme}://{host}"
    return f"{parts.scheme}://{host}:{parts.port}"


def candidate_origins_for_goal(text: str) -> tuple[str, ...]:
    """从目标文本生成**候选** origin：显式 URL 优先 + 少量知名站点规范映射。

    返回值仅代表待用户确认的候选域名，不代表已授权；调用方必须把真实候选域名
    展示在审批面板并经用户确认后才可建立任务级授权。
    """
    raw: list[str] = list(extract_urls(text))
    raw.extend(_KNOWN_SITE_ORIGINS[m.group(0).lower()]
               for m in _KNOWN_SITE_RE.finditer(str(text or "")))
    out: list[str] = []
    for item in raw:
        try:
            origin = _candidate_origin(item)
        except ValueError:
            continue
        if origin not in out:
            out.append(origin)
    return tuple(out)


def normalize_origins(origins) -> tuple[str, ...]:
    """把 URL 或 origin 字符串规范化为精确 origin 元组（非法值抛 ValueError）。"""
    result: list[str] = []
    for raw in origins or ():
        o = normalize_origin(str(raw))
        if o not in result:
            result.append(o)
    return tuple(result)


def load_browser_tool_defs() -> dict[str, dict]:
    """从 tools.json 读取冻结的 5 个结构化浏览器工具定义。"""
    data = json.loads(TOOLS_JSON_PATH.read_text(encoding="utf-8"))
    missing = [n for n in BROWSER_TOOL_NAMES if n not in data]
    if missing:
        raise KeyError(f"tools.json 缺少浏览器工具定义: {missing}")
    return {n: data[n] for n in BROWSER_TOOL_NAMES}


def register_browser_tools(target, runner: "BrowserTaskRunner") -> list[str]:
    """把 5 个浏览器工具挂载到真实 ToolRegistry 或 core.Agent（幂等覆盖）。

    支持两种目标：
    - ToolRegistry（AgentLoop 的 tool_dispatch=registry.dispatch）；
    - core.Agent / 具 .tools 的对象（同步 serial_tool_names 并刷新 loop.tool_defs，
      与 vision.tools.register_vision_tools 的接线方式一致）。
    """
    tools = target if isinstance(target, ToolRegistry) else getattr(target, "tools", None)
    if tools is None:
        raise TypeError("register_browser_tools 需要 ToolRegistry 或带 .tools 的 Agent")
    defs = load_browser_tool_defs()
    handlers = {
        "browser_navigate": lambda a: runner.handle_tool("browser_navigate", a),
        "browser_read": lambda a: runner.handle_tool("browser_read", a),
        "browser_scroll": lambda a: runner.handle_tool("browser_scroll", a),
        "browser_click": lambda a: runner.handle_tool("browser_click", a),
        "browser_fill": lambda a: runner.handle_tool("browser_fill", a),
    }
    for name in BROWSER_TOOL_NAMES:
        spec = defs[name]
        tools.register(name, spec["description"], spec["parameters"], handlers[name])
    if not isinstance(target, ToolRegistry):
        serial = getattr(target, "serial_tool_names", None)
        if serial is None:
            serial = set()
            target.serial_tool_names = serial
        serial.update(BROWSER_TOOL_NAMES)
        loop = getattr(target, "loop", None)
        if loop is not None:
            loop.serial_tool_names = serial
            loop.tool_defs = tools.get_definitions()
    return list(BROWSER_TOOL_NAMES)


def should_route_browser_task(
    text: str,
    *,
    mode: str = "auto",
    source: str = "desktop",
    browser: Optional[bool] = None,
    has_attachments: bool = False,
) -> tuple[bool, str]:
    """判定是否进入受控浏览器任务路由；绝不把所有桌面任务强制改为浏览器。

    路由规则（按优先级，基于显式模式与结构化意图信号，而非穷举关键词）：
    - browser=False 或 mode 为 computer/desktop/cua -> 明确电脑操作，False；
    - browser=True、mode='browser'/'browse'、source='browser'/'quick_browser'、
      '/browser'/'/browse' 前缀 -> 显式浏览入口 True；
    - 附件默认普通路径、像素桌面关键词 -> False；
    - Auto：明确浏览意图 + 可提取 http(s) URL，或导航意图 + 知名站点候选域名 -> True；
      候选域名仅为待确认目标，仍须经用户审批确认真实 origin 后才可导航。
    """
    mode_norm = str(mode or "auto").strip().lower()
    source_norm = str(source or "desktop").strip().lower()
    stripped = str(text or "").strip()
    low = stripped.lower()
    if browser is False:
        return (False, "explicitly disabled")
    if mode_norm in _EXPLICIT_COMPUTER_MODES:
        return (False, f"explicit computer mode={mode_norm}")
    if browser is True:
        return (True, "explicit browser=True")
    if mode_norm in _EXPLICIT_BROWSER_MODES:
        return (True, f"explicit mode={mode_norm}")
    if source_norm in _EXPLICIT_BROWSER_SOURCES:
        return (True, f"explicit source={source_norm}")
    if low.startswith(("/browser ", "/browse ")) or low in ("/browser", "/browse"):
        return (True, "explicit /browser or /browse command")
    if has_attachments:
        return (False, "attachments default to normal runtime route")
    if not stripped:
        return (False, "empty goal")
    if _PIXEL_CUA_RE.search(stripped):
        return (False, "pixel desktop keywords present")
    if extract_urls(stripped) and _BROWSE_INTENT_RE.search(stripped):
        return (True, "explicit browsing intent with URL; origin subject to task approval")
    if candidate_origins_for_goal(stripped) and (
        _BROWSE_INTENT_RE.search(stripped) or _NAVIGATION_INTENT_RE.search(stripped)
    ):
        return (True, "known site navigation candidate; origin subject to task approval")
    return (False, "no explicit browser intent")


class _FutureBox:
    __slots__ = ("event", "result", "error", "abandoned")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Any = None
        self.error: Optional[BaseException] = None
        self.abandoned = False


class OwnerThreadSessionProxy:
    """供 Qt/UI 审批代码读取属性并把方法调用转发到浏览器 owner 线程的安全代理。

    主 Agent 可将其赋给 ``app._browser_session``，兼容 C 的 ``_on_browser_event`` /
    ``_grant_scope_for`` / ``_prompt_approval``，同时避免 Qt 线程直接触碰 Playwright。
    """

    def __init__(self, runner: "BrowserTaskRunner", *, timeout_s: float = 15.0) -> None:
        self._runner = runner
        self._timeout_s = float(timeout_s)

    @property
    def session_id(self) -> str:
        s = self._runner._session
        return str(getattr(s, "session_id", "") or "") if s is not None else ""

    @property
    def task_id(self) -> str:
        return self._runner.task_id

    @property
    def run_id(self) -> str:
        return self._runner.run_id

    @property
    def grants(self):
        return self._runner.grants

    @property
    def scope(self):
        s = self._runner._session
        return getattr(s, "scope", None) if s is not None else None

    @property
    def current_grant_id(self) -> str:
        return str(getattr(self._runner, "_grant_id", "") or "")

    @property
    def app_identity(self) -> str:
        s = self._runner._session
        return str(getattr(s, "app_identity", "") or "") if s is not None else ""

    @property
    def approval_count(self) -> int:
        s = self._runner._session
        return int(getattr(s, "approval_count", 0) or 0) if s is not None else 0

    @property
    def headless(self) -> bool:
        return bool(self._runner.headless)

    @property
    def engine(self) -> str:
        return self._runner.engine

    def trusted_context(self, action: str = ""):
        return self._runner._invoke_on_owner(
            lambda: self._runner._session.trusted_context(action),
            timeout_s=self._timeout_s,
        )

    def prepare_scope(self, goal, origins, actions, task_id, run_id):
        return self._runner._invoke_on_owner(
            lambda: self._runner._session.prepare_scope(
                goal, tuple(origins), tuple(actions), task_id, run_id),
            timeout_s=self._timeout_s,
        )

    def authorize(self, context, action, *, user_approval_id: str = "", ttl_s=None):
        return self._runner._invoke_on_owner(
            lambda: self._runner._session.authorize(
                context, action, user_approval_id=user_approval_id, ttl_s=ttl_s),
            timeout_s=self._timeout_s,
        )

    def revoke(self, grant_id: str, reason: str = "") -> bool:
        if not grant_id:
            return False
        return bool(self._runner.grants.revoke(grant_id, reason))


def default_browser_llm_factory(runtime=None, *, egress_guard=None):
    """构建带 EgressGuard 的真实 OpenAI 兼容 LLMClient（FakeModel 仅在外部注入替代）。"""
    from rivulet.core import LLMClient
    from rivulet.stream.llm import build_stream_llm_config
    cfg, _label = build_stream_llm_config()
    guard = egress_guard or (getattr(runtime, "egress_guard", None) if runtime is not None else None)
    return LLMClient(cfg, egress_guard=guard)


class BrowserTaskRunner:
    """单个浏览器任务：唯一会话所有者线程 + 一次任务授权 + 结构化工具执行。"""

    def __init__(
        self,
        *,
        goal: str,
        origins: tuple[str, ...] = (),
        task_id: str = "",
        run_id: str = "",
        engine: str = "firefox",
        headless: bool = False,
        grants: Optional[TaskGrantService] = None,
        session_factory: Optional[Callable] = None,
        session_kwargs: Optional[dict] = None,
        task_approval_handler: Optional[Callable[[dict], str]] = None,
        independent_confirm_handler: Optional[Callable[[dict], str]] = None,
        on_event: Optional[Callable[[dict], Any]] = None,
        on_progress: Optional[Callable[[str, dict], None]] = None,
        command_timeout_s: float = 60.0,
        approval_timeout_s: float = 180.0,
        independent_timeout_s: float = 60.0,
        close_session_on_finish: bool = True,
        candidate_origins: tuple[str, ...] = (),
        confirmation_required: bool = False,
        route: str = "browser",
        reason: str = "browser task route",
    ) -> None:
        self.goal = str(goal or "").strip()
        self.origins = tuple(origins or ())
        self.candidate_origins = tuple(candidate_origins or ())
        self.confirmation_required = bool(confirmation_required)
        self.route = str(route or "browser")
        self.reason = str(reason or "browser task route")
        self.task_id = str(task_id or f"task-{uuid.uuid4().hex[:12]}")
        self.run_id = str(run_id or f"run-{uuid.uuid4().hex[:16]}")
        self.engine = str(engine or "firefox").strip().lower()
        self.headless = bool(headless)
        self._external_grants = grants
        self._grants: TaskGrantService = grants if grants is not None else TaskGrantService()
        self.session_factory = session_factory
        self.session_kwargs = dict(session_kwargs or {})
        self.task_approval_handler = task_approval_handler
        self.independent_confirm_handler = independent_confirm_handler
        self._external_on_event = on_event
        self.on_progress = on_progress

        self.command_timeout_s = max(0.2, min(90.0, float(command_timeout_s)))
        self.approval_timeout_s = max(0.5, float(approval_timeout_s))
        self.independent_timeout_s = max(0.5, min(80.0, float(independent_timeout_s)))
        self.close_session_on_finish = bool(close_session_on_finish)

        self._queue: "queue.Queue[Any]" = queue.Queue(maxsize=128)
        self._owner_thread: Optional[threading.Thread] = None
        self._owner_thread_id: Optional[int] = None
        self._owner_thread_ids: set[int] = set()
        self._thread_ids_lock = threading.Lock()

        self._session = None
        self._session_create_thread_id: Optional[int] = None
        self._grant_id = ""
        self._last_grant_id = ""
        self._user_approval_id = ""
        self._confirmed_origins: tuple[str, ...] = ()
        self._scope_dict: dict = {}

        self._state_lock = threading.RLock()
        self._start_lock = threading.Lock()
        self._state = "created"
        self._stop_lock = threading.Lock()
        self._stop_event = threading.Event()
        self.interrupt_event = threading.Event()
        self._stop_reason = ""
        self._closed = False
        self._close_error = ""

        self._record_lock = threading.Lock()
        self._tool_records: list[dict] = []
        self._tool_seq = 0
        self._terminal_emitted = False
        self.terminal: dict = {}
        self.approval_calls: list[dict] = []
        self._session_proxy = OwnerThreadSessionProxy(self)

    # ── 公开只读属性 ─────────────────────────────────────────────
    @property
    def session_id(self) -> str:
        return str(getattr(self._session, "session_id", "") or "") if self._session is not None else ""

    @property
    def session(self):
        """原始会话引用（只读检查用；跨线程调用方法请用 session_proxy）。"""
        return self._session

    @property
    def session_proxy(self) -> OwnerThreadSessionProxy:
        return self._session_proxy

    @property
    def session_handle(self) -> OwnerThreadSessionProxy:
        return self._session_proxy

    @property
    def grants(self) -> TaskGrantService:
        s = self._session
        if s is not None and getattr(s, "grants", None) is not None:
            return s.grants
        return self._grants

    @property
    def grant_id(self) -> str:
        return self._grant_id

    @property
    def last_grant_id(self) -> str:
        return self._last_grant_id

    @property
    def state(self) -> str:
        with self._state_lock:
            return self._state

    @property
    def owner_thread(self) -> Optional[threading.Thread]:
        return self._owner_thread

    @property
    def owner_thread_ids(self) -> set[int]:
        with self._thread_ids_lock:
            return set(self._owner_thread_ids)

    @property
    def session_create_thread_id(self) -> Optional[int]:
        return self._session_create_thread_id

    @property
    def tool_records(self) -> list[dict]:
        with self._record_lock:
            return [dict(r) for r in self._tool_records]

    def status(self) -> dict:
        gid = self._grant_id or self._last_grant_id
        grant = self.grants.get(gid) if gid else None
        s = self._session
        approval_count = int(getattr(s, "approval_count", 0) or 0) if s is not None else 0
        return {
            "task_id": self.task_id,
            "run_id": self.run_id,
            "session_id": self.session_id,
            "state": self.state,
            "grant_id": self._grant_id,
            "last_grant_id": self._last_grant_id or gid,
            "grant_active": bool(grant is not None and grant.active),
            "approval_count": approval_count,
            "task_approval_calls": len(self.approval_calls),
            "tool_actions": len(self.tool_records),
            "owner_thread_alive": bool(self._owner_thread and self._owner_thread.is_alive()),
            "owner_thread_id": self._owner_thread_id,
            "owner_thread_ids": sorted(self.owner_thread_ids),
            "session_create_thread_id": self._session_create_thread_id,
            "stop_reason": self._stop_reason,
            "close_error": self._close_error,
            "terminal": dict(self.terminal),
        }

    def _set_state(self, state: str) -> None:
        with self._state_lock:
            self._state = state

    def _route_meta(self) -> dict:
        """统一路由元数据：供 task.queued / 控制器事件 / 审批信息记录真实后端与依据。"""
        return {
            "route": self.route,
            "reason": self.reason,
            "backend": "browser",
            "task_id": self.task_id,
            "run_id": self.run_id,
            "candidate_origins": list(self.candidate_origins),
            "confirmation_required": self.confirmation_required,
        }

    def _emit_progress(self, etype: str, payload: dict) -> None:
        cb = self.on_progress
        if cb is None:
            return
        data = dict(payload)
        if etype in ("task.queued", "task.started", "task.done", "task.error"):
            meta = self._route_meta()
            for k, v in meta.items():
                data.setdefault(k, v)
        data.setdefault("task_id", self.task_id)
        data.setdefault("run_id", self.run_id)
        try:
            cb(etype, data)
        except Exception:
            pass

    # ── 单所有者线程与有界队列 ───────────────────────────────────
    def start(self) -> dict:
        """启动 owner 线程并在该线程内构造会话（不启动浏览器进程本身）。"""
        with self._start_lock:
            if self._closed:
                return {"ok": False, "reason": "runner already closed"}
            if self._owner_thread is None:
                self._owner_thread = threading.Thread(
                    target=self._owner_loop,
                    name=f"rivulet-browser-owner-{self.task_id[:8]}",
                    daemon=True,
                )
                self._owner_thread.start()
            if self._session is not None:
                return {"ok": True, "session_id": self.session_id}
            try:
                self._invoke_on_owner(self._owner_construct_session, timeout_s=30.0)
                return {"ok": True, "session_id": self.session_id}
            except Exception as exc:
                self._set_state("failed")
                return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}

    def _default_session_factory(self):
        from rivulet.vision.browser_adapter import ControlledBrowserSession
        return ControlledBrowserSession

    def _owner_construct_session(self) -> str:
        factory = self.session_factory or self._default_session_factory()
        kwargs = {
            "engine": self.engine,
            "headless": self.headless,
            "allowed_origins": self.origins,
            "on_event": self._on_session_event,
            "task_id": self.task_id,
            "run_id": self.run_id,
            "grants": self._grants,
            "goal": self.goal,
            **self.session_kwargs,
        }
        try:
            params = inspect.signature(factory).parameters
            if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
                kwargs = {k: v for k, v in kwargs.items() if k in params}
        except (TypeError, ValueError):
            pass
        self._session = factory(**kwargs)
        self._session_create_thread_id = threading.get_ident()
        return str(getattr(self._session, "session_id", "") or "")

    def _owner_loop(self) -> None:
        self._owner_thread_id = threading.get_ident()
        with self._thread_ids_lock:
            self._owner_thread_ids.add(self._owner_thread_id)
        while True:
            item = self._queue.get()
            if item is None:
                break
            fn, args, kwargs, box = item
            if box.abandoned:
                box.event.set()
                continue
            try:
                tid = threading.get_ident()
                with self._thread_ids_lock:
                    self._owner_thread_ids.add(tid)
                box.result = fn(*args, **kwargs)
            except BaseException as exc:  # noqa: BLE001 - 通过 Future 回传给调用方
                box.error = exc
            finally:
                box.event.set()

    def _invoke_on_owner(self, fn: Callable, *args,
                         timeout_s: Optional[float] = None, **kwargs):
        if self._owner_thread_id is not None and threading.get_ident() == self._owner_thread_id:
            return fn(*args, **kwargs)
        t = self._owner_thread
        if t is None or not t.is_alive():
            raise RuntimeError("browser owner thread is not running")
        timeout = self.command_timeout_s if timeout_s is None else float(timeout_s)
        timeout = max(0.1, float(timeout))
        box = _FutureBox()
        self._queue.put((fn, args, kwargs, box), timeout=min(timeout, 5.0))
        if not box.event.wait(timeout):
            box.abandoned = True
            self._handle_owner_timeout(timeout)
            raise TimeoutError(f"browser owner command timed out after {timeout:.2f}s")
        if box.error is not None:
            raise box.error
        return box.result

    def call_in_owner(self, fn: Callable, *args, timeout_s: Optional[float] = None, **kwargs):
        """在浏览器 owner 线程执行只读/诊断函数（供验收截图等安全使用）。"""
        return self._invoke_on_owner(fn, *args, timeout_s=timeout_s, **kwargs)

    def _handle_owner_timeout(self, timeout_s: float) -> None:
        """命令超时：标记会话失败、立即撤销 grant，并异步投递关闭清理。"""
        with self._state_lock:
            already_failed = self._state == "failed"
            self._state = "failed"
            self._close_error = f"owner command timeout ({timeout_s:.2f}s)"
        self._stop_reason = self._stop_reason or "command_timeout"
        self._stop_event.set()
        self.interrupt_event.set()
        # TaskGrantService 纯内存加锁，跨线程立即撤销是安全的
        try:
            self.grants.revoke_for_task(self.task_id)
        except Exception:
            pass
        self._grant_id = ""
        if not already_failed:
            threading.Thread(target=self._cleanup_after_timeout,
                             name=f"rivulet-browser-timeout-cleanup-{self.task_id[:8]}",
                             daemon=True).start()

    def _cleanup_after_timeout(self) -> None:
        try:
            self._invoke_on_owner(self._owner_close_session, timeout_s=15.0)
        except Exception as exc:
            self._close_error = (self._close_error + f"; close: {type(exc).__name__}: {exc}")[:500]
        self._stop_owner_thread(timeout_s=5.0)

    def _stop_owner_thread(self, timeout_s: float = 5.0) -> None:
        t = self._owner_thread
        if t is None:
            return
        if threading.get_ident() != self._owner_thread_id:
            try:
                self._queue.put(None, timeout=2.0)
            except Exception:
                pass
            t.join(timeout=timeout_s)

    # ── 启动浏览器与准备 scope（在 owner 线程）────────────────────
    def start_and_prepare(self) -> dict:
        started = self.start()
        if not started.get("ok"):
            self._set_state("failed")
            return {"started": False, "status": "FAIL", "reason": started.get("reason", "")}
        try:
            return self._invoke_on_owner(
                self._owner_start_and_prepare, timeout_s=90.0)
        except Exception as exc:
            self._set_state("failed")
            return {"started": False, "status": "FAIL", "reason": f"{type(exc).__name__}: {exc}"}

    def _owner_start_and_prepare(self) -> dict:
        s = self._session
        info = dict(s.start() or {})
        ok = bool(info.get("ok") or info.get("started"))
        if not ok:
            raw_status = str(info.get("status") or "FAIL")
            reason = str(info.get("reason") or "受控浏览器启动失败")
            install = str(info.get("install") or "")
            is_dep = bool(install) or raw_status in ("NOT RUN", "NOT RUN (NOT INSTALLED)") or (
                "playwright" in reason.lower() and ("缺失" in reason or "不可用" in reason)
            )
            status = "DEPENDENCY_MISSING" if is_dep else raw_status
            self._set_state("failed")
            return {
                "started": False, "status": status, "session_status": raw_status,
                "reason": reason, "install": install, "engine": self.engine,
            }
        origins = list(self.origins)
        if not origins:
            origins = list(self.candidate_origins) or extract_urls(self.goal)[:1]
        norm_origins = normalize_origins(origins) if origins else ()
        if not norm_origins:
            ctx0 = s.trusted_context()
            if getattr(ctx0, "origin", ""):
                norm_origins = (ctx0.origin,)
        if not norm_origins:
            self._set_state("failed")
            return {
                "started": False, "status": "FAIL",
                "reason": "缺少可确认的浏览目标 http(s) origin（origins 或目标 URL）",
                "engine": self.engine,
            }
        scope = s.prepare_scope(
            self.goal, tuple(norm_origins), BROWSER_SCOPE_ACTIONS, self.task_id, self.run_id)
        self._confirmed_origins = tuple(norm_origins)
        self._scope_dict = scope.to_dict() if hasattr(scope, "to_dict") else dict(scope)
        ctx = s.trusted_context()
        self._set_state("scope_ready")
        return {
            "started": True, "status": "OK", "engine": self.engine,
            "app_identity": str(getattr(ctx, "app_identity", "") or info.get("app_identity", "")),
            "origin": str(getattr(ctx, "origin", "") or (norm_origins[0] if norm_origins else "")),
            "scope": dict(self._scope_dict),
            "origins": list(self._confirmed_origins),
            "session_id": self.session_id,
            "task_id": self.task_id,
            "run_id": self.run_id,
        }

    # ── 一次任务级授权 ───────────────────────────────────────────
    def authorize_task(self) -> dict:
        """调用一次任务审批；通过后获得唯一 active grant_id（全部在 owner 线程授权）。"""
        if self.state in ("failed", "closed", "stopped"):
            return {"authorized": False, "status": "DENIED", "reason": f"会话状态为 {self.state}"}
        if self._stop_event.is_set():
            self.stop("stopped_before_task_approval")
            return {"authorized": False, "status": "DENIED", "reason": "stopped before approval"}

        req_id = "bap-task-" + uuid.uuid4().hex
        seen_keys = set()
        display_list: list[str] = []
        for origin in [*self.candidate_origins, *self._confirmed_origins]:
            try:
                key = normalize_origin(origin)
            except ValueError:
                key = origin
            if key not in seen_keys:
                seen_keys.add(key)
                display_list.append(origin)
        display_origins = tuple(display_list)
        primary_origin = display_origins[0] if display_origins else ""
        urls = extract_urls(self.goal)
        info = {
            "type": "task_approval",
            "kind": "browse",
            "approval_id": req_id,
            "request_id": req_id,
            "action": "browser.browse",
            "target": primary_origin or (urls[0] if urls else self.goal[:200]),
            "risk": (
                "候选域名尚非已授权目标，请在审批面板确认真实域名后继续；"
                if self.confirmation_required else ""
            ) + "浏览器任务级授权（绑定 task/run/session/origin，最长 10 分钟）",
            "data_scope": "导航、读取、点击、滚动、普通输入（不含敏感/跨域/下载/弹窗）",
            "goal": self.goal,
            "url": urls[0] if urls else "",
            "origin": primary_origin,
            "target_origin": primary_origin,
            "origins": list(display_origins),
            "actions": list(BROWSER_SCOPE_ACTIONS),
            "ttl_s": float(DEFAULT_GRANT_TTL_S),
            "session_id": self.session_id,
            "app_identity": str(getattr(self._session, "app_identity", "") or ""),
            "scope": dict(self._scope_dict),
            "session_proxy": self._session_proxy,
            "cancel_event": self._stop_event,
            **self._route_meta(),
        }
        self._set_state("authorizing")
        self.approval_calls.append(dict(info))
        self._emit_progress("state", {"state": "approval", "summary": "等待浏览器任务授权"})
        try:
            if self.task_approval_handler is not None:
                decision = self._call_bounded(
                    self.task_approval_handler, dict(info), self.approval_timeout_s)
            elif self._external_on_event is not None:
                # 契约：未注入 handler 时降级使用外部 on_event，需明确非 deny 才通过
                decision = self._call_bounded(
                    self._external_on_event, dict(info), self.approval_timeout_s)
            else:
                decision = "deny:no-task-approval-handler"
        finally:
            self._emit_progress("state", {"state": "thinking"})

        dec_str = decision if isinstance(decision, str) else (
            str(decision.get("choice")) if isinstance(decision, dict) else "")
        allowed = bool(dec_str) and dec_str.startswith("allow") and not dec_str.startswith("deny")
        if self._stop_event.is_set():
            self.stop("stopped_during_task_approval")
            return {"authorized": False, "status": "DENIED",
                    "reason": "task cancelled during approval; grant not created"}
        if not allowed:
            self._set_state("stopped")
            self.stop("task_approval_denied")
            self._set_state("stopped")
            return {
                "authorized": False, "status": "DENIED",
                "reason": dec_str or "task approval not granted",
            }

        try:
            gid = self._invoke_on_owner(
                self._owner_authorize, req_id, primary_origin, timeout_s=30.0)
        except Exception as exc:
            self.stop("task_authorize_failed")
            return {
                "authorized": False, "status": "DENIED",
                "reason": f"authorize failed: {type(exc).__name__}: {exc}",
            }
        self._grant_id = str(gid)
        self._last_grant_id = self._grant_id
        self._user_approval_id = req_id
        if self._stop_event.is_set():
            self.stop("stopped_immediately_after_authorize")
            return {"authorized": False, "status": "DENIED",
                    "reason": "cancelled immediately after authorize; grant revoked"}
        self._set_state("ready")
        grant = self.grants.get(gid)
        return {
            "authorized": True, "grant_id": gid,
            "task_id": self.task_id, "run_id": self.run_id, "session_id": self.session_id,
            "scope": dict(self._scope_dict),
            "expires_at": float(getattr(grant, "expires_at", 0.0) or 0.0),
            "decision": dec_str,
        }

    def _owner_authorize(self, req_id: str, primary_origin: str) -> str:
        if self._stop_event.is_set():
            raise PermissionError("task stopped before session.authorize")
        s = self._session
        # 若外部审批 UI（如 C 的 _prompt_approval 在 allow_task 分支）已通过 owner 代理
        # 创建过同一 task/run/session 的 active grant，直接复用，避免重复建 grant。
        existing = self._find_active_scope_grant()
        if existing is not None:
            try:
                s.current_grant_id = existing.grant_id
            except Exception:
                pass
            return str(existing.grant_id)
        ctx = s.trusted_context()
        grant = s.authorize(
            ctx, {"kind": "browse", "target": primary_origin or self.task_id},
            user_approval_id=req_id, ttl_s=float(DEFAULT_GRANT_TTL_S))
        gid = str(getattr(grant, "grant_id", "") or "")
        if not gid or not getattr(grant, "active", False):
            raise PermissionError("session.authorize did not return an active grant")
        stored = self.grants.get(gid)
        if stored is None or not stored.active:
            raise PermissionError("created grant is not active in TaskGrantService")
        return gid

    def _find_active_scope_grant(self):
        try:
            grants = self.grants.list_grants(
                task_id=self.task_id, run_id=self.run_id, active_only=True)
        except Exception:
            return None
        best = None
        for g in grants or ():
            if str(getattr(g, "session_id", "") or "") != self.session_id:
                continue
            scope = getattr(g, "scope", None)
            actions = set(getattr(scope, "actions", ()) or ())
            if not set(BROWSER_SCOPE_ACTIONS).issubset(actions):
                continue
            if not self._grant_backend_ok(g):
                continue
            if best is None or float(getattr(g, "created_at", 0.0)) > float(getattr(best, "created_at", 0.0)):
                best = g
        return best

    @staticmethod
    def _call_bounded(fn: Callable, arg: Any, timeout_s: float) -> Any:
        """在有界时间内执行外部回调；超时自动返回 'deny:timeout'，不永久卡住任务。"""
        done = threading.Event()
        holder: dict = {}

        def _run():
            try:
                holder["result"] = fn(arg)
            except BaseException as exc:  # noqa: BLE001
                holder["error"] = exc
            finally:
                done.set()

        t = threading.Thread(target=_run, daemon=True, name="rivulet-approval-callback")
        t.start()
        if not done.wait(timeout_s):
            return "deny:timeout"
        if "error" in holder:
            return f"deny:callback-error:{type(holder['error']).__name__}"
        return holder.get("result")

    # ── session.on_event 内部多路复用（运行在 owner 线程）────────────────
    def _on_session_event(self, event: dict) -> Optional[str]:
        if not isinstance(event, dict):
            return "deny:invalid-event"
        kind = str(event.get("type") or "")
        ev_copy = dict(event)
        ev_copy.setdefault("task_id", self.task_id)
        ev_copy.setdefault("run_id", self.run_id)
        ev_copy.setdefault("session_id", self.session_id)
        # 外部观察者只作审计通知（返回值不用于 task_approval 决策）
        if self._external_on_event is not None:
            try:
                self._external_on_event(ev_copy)
            except Exception:
                pass
        if kind == "task_approval":
            # 已由 task_approval_handler 完成一次用户确认；authorize 携带 user_approval_id，
            # on_event 返回 None 不会二次弹窗，也不视为拒绝。
            return None
        if kind in NOTIFY_EVENT_TYPES:
            return None
        if kind in INDEPENDENT_EVENT_TYPES:
            if self._stop_event.is_set() or self.independent_confirm_handler is None:
                return "deny:independent-confirmation-unavailable"
            ev_for_cb = dict(ev_copy)
            ev_for_cb.setdefault("approval_id", "bind-" + uuid.uuid4().hex)
            ev_for_cb["cancel_event"] = self._stop_event
            try:
                res = self._call_bounded(
                    self.independent_confirm_handler, ev_for_cb,
                    min(self.independent_timeout_s, 80.0))
            except Exception as exc:
                return f"deny:independent-error:{type(exc).__name__}"
            if isinstance(res, dict):
                res = res.get("choice", "deny")
            s = str(res or "")
            if s.startswith("deny"):
                return s
            if s in ("allow_once", "allow_task", "allow"):
                return s
            return "deny:unapproved-independent"
        return "deny:unknown-event-type"

    # ── 工具注册与执行（由 ToolRegistry.dispatch 调用）──────────────────
    def handle_tool(self, tool_name: str, args: Optional[dict]) -> str:
        """执行一次结构化浏览器工具，返回 JSON 字符串作为 OpenAI tool message content。"""
        a = dict(args or {}) if isinstance(args, dict) else {}
        invalid = self._validate_tool_args(tool_name, a)
        if invalid:
            self._emit_progress("action.rejected", {
                "action_id": "reject-" + uuid.uuid4().hex[:12],
                "name": tool_name, "action": BROWSER_TOOL_TO_ACTION.get(tool_name, tool_name),
                "reason": invalid, "detail": invalid,
            })
            return json.dumps({"ok": False, "status": "INVALID_ARGS",
                               "blocked": False, "reason": invalid}, ensure_ascii=False)

        gate_reason = self._tool_gate_reason()
        if gate_reason:
            return json.dumps({
                "ok": False, "status": "STOPPED" if self._stop_event.is_set() else "DENIED",
                "blocked": True, "reason": gate_reason, "action": BROWSER_TOOL_TO_ACTION.get(tool_name, tool_name),
            }, ensure_ascii=False)

        gid = self._grant_id
        with self._record_lock:
            self._tool_seq += 1
            step = self._tool_seq
        public_action_id = f"bt-{self.task_id[:8]}-{step}-{uuid.uuid4().hex[:6]}"
        kind = BROWSER_TOOL_TO_ACTION.get(tool_name, tool_name)
        safe_summary = self._safe_summary(tool_name, a)

        self._emit_progress("action", {
            "action_id": public_action_id, "name": tool_name, "tool": tool_name,
            "action": kind, "raw": safe_summary, "summary": safe_summary,
            "label": safe_summary, "step": step, "session_id": self.session_id,
        })

        started = time.time()
        try:
            raw_res = self._invoke_on_owner(
                self._owner_action, tool_name, a, gid,
                timeout_s=min(self.command_timeout_s, 90.0))
            res = dict(raw_res) if isinstance(raw_res, dict) else {"ok": False, "reason": "invalid session result"}
        except TimeoutError as exc:
            res = {"ok": False, "status": "TIMEOUT", "blocked": True,
                   "reason": str(exc), "action": kind, "grant_id": gid}
        except Exception as exc:
            res = {"ok": False, "status": "ERROR", "blocked": False,
                   "reason": f"{type(exc).__name__}: {exc}", "action": kind, "grant_id": gid}

        ok = bool(res.get("ok"))
        reason = str(res.get("reason") or res.get("denial_reason") or "")
        if not ok:
            res["reason"] = reason or "browser action failed"
        res["blocked"] = bool(res.get("blocked") or res.get("denied") or (not ok and res.get("status") == "DENIED"))
        res.setdefault("grant_id", gid)
        res["task_id"] = self.task_id
        res["run_id"] = self.run_id
        res["action_id"] = str(res.get("action_id") or public_action_id)

        record = {
            "tool": tool_name, "args": self._safe_args(tool_name, a),
            "action_id": public_action_id, "session_action_id": res.get("action_id"),
            "ok": ok, "grant_id": gid, "reason": reason,
            "elapsed_ms": round((time.time() - started) * 1000, 2),
            "origin": res.get("origin", ""), "url": res.get("url", ""),
        }
        with self._record_lock:
            self._tool_records.append(record)

        detail = reason or str(res.get("url") or res.get("page_title") or "ok")
        self._emit_progress("action.result", {
            "action_id": public_action_id, "name": tool_name, "tool": tool_name,
            "action": kind, "ok": ok, "summary": f"{safe_summary} -> {'OK' if ok else 'FAIL'}",
            "detail": detail[:240], "reason": reason, "url": res.get("url", ""),
            "origin": res.get("origin", ""), "grant_id": gid, "step": step,
            "session_id": self.session_id,
        })
        return json.dumps(res, ensure_ascii=False, default=str)

    @staticmethod
    def _grant_backend_ok(grant) -> bool:
        """切换执行后端后不得复用旧范围：仅浏览器/混合后端授权可用于浏览器工具。"""
        scope = getattr(grant, "scope", None)
        backend = str(getattr(scope, "backend", "") or "").strip().lower()
        return backend in ("", "browser", "hybrid")

    def _tool_gate_reason(self) -> str:
        if self._stop_event.is_set() or self.interrupt_event.is_set():
            return "浏览器任务已停止或取消，拒绝启动新动作"
        if self.state in ("stopping", "stopped", "closed", "failed"):
            return f"浏览器任务状态 {self.state}，拒绝执行动作"
        gid = self._grant_id
        if not gid:
            return "尚无有效任务授权 grant_id，拒绝执行"
        grant = self.grants.get(gid)
        if grant is None or not grant.active:
            return "任务授权不存在、已撤销或已过期，拒绝执行"
        if not self._grant_backend_ok(grant):
            return "授权范围绑定其他执行后端，需重新验证授权范围后才能执行浏览器动作"
        return ""

    @staticmethod
    def _validate_tool_args(tool_name: str, a: dict) -> str:
        if tool_name not in BROWSER_TOOL_NAMES:
            return f"unknown browser tool: {tool_name}"
        if tool_name == "browser_navigate":
            url = str(a.get("url") or "").strip()
            if not url.lower().startswith(("http://", "https://")):
                return "browser_navigate 需要有效 http(s) url"
            try:
                normalize_origin(url)
            except ValueError as exc:
                return f"非法目标 URL: {exc}"
        elif tool_name in ("browser_click", "browser_fill"):
            if not str(a.get("selector") or "").strip():
                return f"{tool_name} 需要非空 selector"
        if tool_name == "browser_fill" and "text" not in a:
            return "browser_fill 缺少 text 参数"
        if tool_name == "browser_scroll":
            for k in ("dy", "dx"):
                if k in a:
                    try:
                        int(a[k])
                    except (TypeError, ValueError):
                        return f"browser_scroll.{k} 必须为整数"
        return ""

    @staticmethod
    def _safe_args(tool_name: str, a: dict) -> dict:
        out = dict(a)
        if tool_name == "browser_fill" and "text" in out:
            out["text_chars"] = len(str(out.get("text") or ""))
            del out["text"]
        return out

    @staticmethod
    def _safe_summary(tool_name: str, a: dict) -> str:
        if tool_name == "browser_navigate":
            return f"browser_navigate({a.get('url', '')})"
        if tool_name in ("browser_click", "browser_fill"):
            sel = str(a.get("selector", ""))[:120]
            if tool_name == "browser_fill":
                return f"browser_fill({sel}, {len(str(a.get('text') or ''))} chars)"
            return f"browser_click({sel})"
        if tool_name == "browser_scroll":
            return f"browser_scroll(dy={int(a.get('dy', 0))}, dx={int(a.get('dx', 0))})"
        return "browser_read()"

    def _owner_action(self, tool_name: str, a: dict, gid: str) -> dict:
        s = self._session
        if s is None:
            return {"ok": False, "status": "FAIL", "reason": "session not created"}
        if tool_name == "browser_navigate":
            return s.navigate(str(a["url"]), grant_id=gid)
        if tool_name == "browser_read":
            return s.read(grant_id=gid)
        if tool_name == "browser_scroll":
            return s.scroll(dy=int(a.get("dy", 0) or 0), dx=int(a.get("dx", 0) or 0), grant_id=gid)
        if tool_name == "browser_click":
            return s.click(str(a["selector"]), grant_id=gid)
        if tool_name == "browser_fill":
            return s.fill(str(a["selector"]), str(a.get("text", "")), grant_id=gid)
        return {"ok": False, "status": "INVALID_ARGS", "reason": f"unknown tool {tool_name}"}

    # ── 生产模型工具循环 ─────────────────────────────────────────
    def run_task(
        self,
        *,
        llm=None,
        llm_factory: Optional[Callable[[], Any]] = None,
        agent=None,
        tool_registry: Optional[ToolRegistry] = None,
        system_prompt: str = DEFAULT_BROWSER_SYSTEM_PROMPT,
        max_turns: int | None = None,
        emit_lifecycle: bool = True,
        emit_queued: bool = True,
    ) -> dict:
        """执行完整任务：start -> 一次审批 -> 真实 AgentLoop/ToolRegistry -> 清理。

        ``task.done`` 只在真实循环/授权结束并完成清理后发布一次，绝不伪造。
        """
        started_at = time.time()
        steps = 0
        status = "done"
        summary = ""
        error = ""
        try:
            if emit_lifecycle and emit_queued:
                self._emit_progress("task.queued", {
                    "task": self.goal, "source": "browser", "mode": "browser", "engine": self.engine,
                    "origins": list(self.origins or self.candidate_origins),
                    **self._route_meta(),
                })
            if emit_lifecycle:
                self._emit_progress("task.started", {
                    "task": self.goal, "source": "browser", "mode": "browser", "engine": self.engine,
                    "origins": list(self.origins or self.candidate_origins),
                    **self._route_meta(),
                })
            prep = self.start_and_prepare()
            if not prep.get("started"):
                status = "error"
                error = str(prep.get("reason") or "browser start failed")
                summary = f"浏览器启动失败：{error}"
            else:
                auth = self.authorize_task()
                if not auth.get("authorized"):
                    status = "stopped" if self._stop_event.is_set() else "stopped"
                    summary = f"浏览器任务未获授权或已取消：{auth.get('reason', '')}"
                elif self._stop_event.is_set():
                    status = "stopped"
                    summary = "浏览器任务在授权后被取消"
                else:
                    llm_obj = llm or self._resolve_llm(llm_factory)
                    loop = self._build_loop(
                        llm_obj, agent=agent, tool_registry=tool_registry,
                        system_prompt=system_prompt, max_turns=max_turns)
                    self._set_state("running")
                    res = loop.run([{"role": "user", "content": self.goal}], stream=False)
                    steps = int(getattr(res, "turns_used", 0) or 0)
                    summary = str(getattr(res, "content", "") or "")
                    error = str(getattr(res, "error", "") or "")
                    if self._stop_event.is_set() or getattr(res, "stop_reason", "") in ("interrupted", "cancelled"):
                        status = "stopped"
                        summary = summary or f"浏览器任务已停止：{self._stop_reason or 'cancelled'}"
                    elif error:
                        status = "error"
                        summary = summary or f"模型循环失败：{error}"
                    else:
                        status = "done"
                        summary = summary or "浏览器任务完成"
        except Exception as exc:  # noqa: BLE001 - 如实转错误终态
            if self._stop_event.is_set():
                status = "stopped"
                summary = f"浏览器任务已停止：{self._stop_reason or str(exc)}"
            else:
                status = "error"
                error = f"{type(exc).__name__}: {exc}"
                summary = f"浏览器任务异常：{error}"
        finally:
            # 撤销本次 run/task 的 grant 并在 owner 线程关闭会话、退出 owner 线程
            self.close("task_finished" if status == "done" else f"task_{status}")

        elapsed = round(time.time() - started_at, 2)
        self.terminal = {
            "task_id": self.task_id, "run_id": self.run_id, "session_id": self.session_id,
            "task": self.goal, "status": status, "summary": summary, "steps": steps,
            "elapsed": elapsed, "error": error, "last_grant_id": self._last_grant_id,
            "tool_actions": len(self.tool_records),
        }
        if emit_lifecycle and not self._terminal_emitted:
            self._terminal_emitted = True
            if status == "error":
                self._emit_progress("task.error", {"error": error, "run_id": self.run_id})
            self._emit_progress("task.done", dict(self.terminal))
        return dict(self.terminal)

    def _resolve_llm(self, llm_factory: Optional[Callable[[], Any]]):
        if llm_factory is not None:
            return llm_factory()
        # 非 FakeModel 的真实模型路径：复用 Stream 激活模型配置与 EgressGuard
        return default_browser_llm_factory()

    def _build_loop(self, llm_obj, *, agent, tool_registry, system_prompt, max_turns) -> AgentLoop:
        if agent is not None:
            register_browser_tools(agent, self)
            loop = agent.loop
            loop.llm = llm_obj
            loop.tool_dispatch = agent.tools.dispatch
            loop.tool_defs = agent.tools.get_definitions()
            loop._interrupt = self.interrupt_event
            loop.serial_tool_names = set(loop.serial_tool_names or ()) | set(BROWSER_TOOL_NAMES)
            loop.egress_task_id = self.task_id
            return loop
        registry = tool_registry or ToolRegistry()
        register_browser_tools(registry, self)
        loop = AgentLoop(
            llm=llm_obj, system_prompt=system_prompt,
            tool_defs=registry.get_definitions(), tool_dispatch=registry.dispatch,
            max_turns=max_turns, on_token=self._on_token, on_envelope=None,
            interrupt_event=self.interrupt_event,
            serial_tool_names=BROWSER_TOOL_NAMES,
        )
        loop.egress_task_id = self.task_id
        return loop

    def _on_token(self, token: str) -> None:
        if token:
            self._emit_progress("token", {"delta": str(token)})

    # ── 停止 / 撤销 / 关闭（幂等）─────────────────────────────────
    def stop(self, reason: str = "browser_stop") -> dict:
        with self._stop_lock:
            if self._closed and self._stop_event.is_set():
                return {"ok": True, "already_stopped": True, "reason": self._stop_reason}
            self._stop_reason = self._stop_reason or str(reason or "browser_stop")
            self._stop_event.set()
            self.interrupt_event.set()
            if self.state not in ("failed", "closed", "stopped"):
                self._set_state("stopping")
            # 先立即在 TaskGrantService 撤销（纯内存加锁，无需等待 owner 线程）
            last_gid = self._grant_id or self._last_grant_id
            try:
                self.grants.revoke_for_run(self.run_id)
            except Exception:
                pass
            try:
                self.grants.revoke_for_task(self.task_id)
            except Exception:
                pass
            if last_gid:
                try:
                    self.grants.revoke(last_gid, self._stop_reason)
                except Exception:
                    pass
            self._grant_id = ""  # 清空当前授权引用

            # 向 owner 线程投递关闭会话命令（有界等待）；超时也不跨线程碰 Playwright
            clean = True
            t = self._owner_thread
            if self._session is not None and t is not None and t.is_alive():
                try:
                    self._invoke_on_owner(self._owner_close_session, timeout_s=15.0)
                except Exception as exc:
                    clean = False
                    self._close_error = f"owner close failed/timeout: {type(exc).__name__}: {exc}"
            elif self._session is not None and (t is None or not t.is_alive()):
                # 会话从未在 owner 线程启动过时，不跨线程调用 close()
                self._close_error = "owner thread not running at close"

            self._stop_owner_thread(timeout_s=5.0)
            if self.state != "failed":
                self._set_state("stopped")
            self._closed = True if clean else self._closed
            if self._owner_thread is not None and not self._owner_thread.is_alive():
                self._closed = True
            self._emit_progress("browser.lifecycle", {
                "state": self.state, "reason": self._stop_reason, "clean": clean,
                "grant_id": last_gid,
            })
            return {"ok": clean, "reason": self._stop_reason, "clean": clean}

    def _owner_close_session(self) -> None:
        s = self._session
        if s is None:
            return
        try:
            gid = str(getattr(s, "current_grant_id", "") or "")
            if gid:
                s.revoke(gid, self._stop_reason or "browser_close")
        except Exception:
            pass
        if self.close_session_on_finish or self._stop_event.is_set() or self.state == "failed":
            s.close()

    def close(self, reason: str = "browser_runner_close") -> dict:
        res = self.stop(reason=reason)
        self._set_state("closed" if res.get("clean", True) else "failed")
        self._closed = True
        return res


class BrowserTaskService:
    """面向 DesktopController / app.py 的浏览器任务服务：任务管理、事件与生命周期。"""

    def __init__(
        self,
        controller=None,
        *,
        runtime=None,
        grants: Optional[TaskGrantService] = None,
        session_factory: Optional[Callable] = None,
        task_approval_handler: Optional[Callable[[dict], str]] = None,
        independent_confirm_handler: Optional[Callable[[dict], str]] = None,
        on_event: Optional[Callable[[dict], Any]] = None,
        llm=None,
        llm_factory: Optional[Callable[[], Any]] = None,
        default_engine: str = "firefox",
        command_timeout_s: float = 60.0,
        approval_timeout_s: float = 180.0,
        independent_timeout_s: float = 60.0,
        max_turns: int | None = None,
        close_session_on_finish: bool = True,
        auto_route: bool = True,
    ) -> None:
        self.controller = controller
        self.runtime = runtime if runtime is not None else getattr(controller, "runtime", None)
        self.grants = grants if grants is not None else TaskGrantService()
        self.session_factory = session_factory
        self.task_approval_handler = task_approval_handler
        self.independent_confirm_handler = independent_confirm_handler
        self.on_event = on_event
        self.llm = llm
        self.llm_factory = llm_factory
        self._browser_egress_guard = None
        self.default_engine = str(default_engine or "firefox")
        self.command_timeout_s = float(command_timeout_s)
        self.approval_timeout_s = float(approval_timeout_s)
        self.independent_timeout_s = float(independent_timeout_s)
        self.max_turns = None if max_turns is None else int(max_turns)
        self.close_session_on_finish = bool(close_session_on_finish)
        self.auto_route = bool(auto_route)

        self._lock = threading.RLock()
        self._runners: Dict[str, BrowserTaskRunner] = {}
        self._workers: Dict[str, threading.Thread] = {}
        self._done_events: Dict[str, threading.Event] = {}
        self._local_emit_seq = 0
        self._active_task_id: str = ""
        self._closed = False
        self.last_start_info: Dict[str, dict] = {}

    @property
    def active_task_id(self) -> str:
        with self._lock:
            return self._active_task_id

    def bind_controller(self, controller) -> None:
        self.controller = controller
        if self.runtime is None:
            self.runtime = getattr(controller, "runtime", None)

    def should_route(self, draft, *, source: str = "desktop",
                     browser: Optional[bool] = None) -> tuple[bool, str]:
        if not self.auto_route and browser is not True:
            return (False, "auto_route disabled")
        return should_route_browser_task(
            getattr(draft, "text", str(draft or "")),
            mode=str(getattr(draft, "mode", "auto") or "auto"),
            source=source, browser=browser,
            has_attachments=bool(getattr(draft, "attachments", ()) or ()),
        )

    def start_browser_task(
        self,
        goal: str,
        origins: tuple[str, ...] = (),
        engine: str = "firefox",
        task_id: str = "",
        run_id: str = "",
        *,
        llm=None,
        source: str = "browser",
        confirmed_origins: Optional[tuple[str, ...]] = None,
        session_kwargs: Optional[dict] = None,
        agent=None,
        tool_registry: Optional[ToolRegistry] = None,
        route: str = "",
        reason: str = "",
    ) -> dict:
        """非阻塞启动浏览任务：立即返回真实 task_id/run_id/session_id，异步执行授权与循环。

        ``origins`` 为空时，可由 ``candidate_origins_for_goal`` 生成候选域名并启动；
        候选域名仅作为待确认范围传入 runner/审批信息（``confirmation_required=True``），
        用户确认真实候选域名并建立 active grant 前不会导航。
        """
        with self._lock:
            if self._closed:
                return {"started": False, "status": "CLOSED", "reason": "BrowserTaskService 已关闭"}
        text = str(goal or "").strip()
        if not text:
            return {"started": False, "status": "FAIL", "reason": "浏览任务目标为空"}
        raw_origins = tuple(origins or ()) or tuple(confirmed_origins or ())
        candidate_origins: tuple[str, ...] = ()
        confirmation_required = False
        try:
            if raw_origins:
                norm_origins = normalize_origins(raw_origins)
            else:
                candidate_origins = candidate_origins_for_goal(text)
                confirmation_required = bool(candidate_origins)
                norm_origins = normalize_origins(candidate_origins)
        except ValueError as exc:
            return {"started": False, "status": "FAIL", "reason": f"目标 origin 非法: {exc}"}
        if not norm_origins:
            return {
                "started": False, "status": "FAIL",
                "reason": "浏览任务需要明确的 http(s) 目标 origin（origins 参数、目标 URL 或可确认的知名站点候选域名）",
            }

        eng = str(engine or self.default_engine or "firefox").strip().lower()
        tid = str(task_id or self._next_runtime_task_id())
        rid = str(run_id or f"run-{uuid.uuid4().hex[:16]}")
        source_norm = str(source or "browser").strip().lower()
        route_norm = str(route or (
            "explicit_browser" if source_norm in _EXPLICIT_BROWSER_SOURCES else "browser"))
        reason_norm = str(reason or (
            "candidate origins require user confirmation" if confirmation_required
            else "browser task service entry"))

        with self._lock:
            existing = self._runners.get(tid)
            if existing is not None and existing.state not in ("closed", "failed", "stopped"):
                return {"started": False, "status": "CONFLICT",
                        "task_id": tid, "reason": "该 task_id 已有活动浏览器任务"}

        runner = BrowserTaskRunner(
            goal=text, origins=norm_origins, task_id=tid, run_id=rid,
            engine=eng, headless=False, grants=self.grants,
            session_factory=self.session_factory, session_kwargs=session_kwargs,
            task_approval_handler=self.task_approval_handler,
            independent_confirm_handler=self.independent_confirm_handler,
            on_event=self.on_event, on_progress=self._on_runner_progress,
            command_timeout_s=self.command_timeout_s,
            approval_timeout_s=self.approval_timeout_s,
            independent_timeout_s=self.independent_timeout_s,
            close_session_on_finish=self.close_session_on_finish,
            candidate_origins=candidate_origins,
            confirmation_required=confirmation_required,
            route=route_norm, reason=reason_norm,
        )
        opened = runner.start()  # 仅构造会话（owner 线程），毫秒级返回真实 session_id
        if not opened.get("ok"):
            runner.close("session_construct_failed")
            return {
                "started": False, "status": "FAIL",
                "reason": str(opened.get("reason") or "浏览器会话创建失败"),
                "task_id": tid, "run_id": rid,
            }

        done_ev = threading.Event()
        with self._lock:
            self._runners[tid] = runner
            self._done_events[tid] = done_ev
            self._active_task_id = tid
        rt_done = getattr(self.runtime, "_done_events", None)
        if isinstance(rt_done, dict):
            rt_done[tid] = done_ev

        # 真实任务入队事件（工作台据此建立 TaskSummary 并进入 running）
        self._emit_runtime("task.queued", {
            "task_id": tid, "run_id": rid, "session_id": runner.session_id,
            "task": text, "source": source, "mode": "browser", "engine": eng,
            "route": route_norm, "reason": reason_norm, "backend": "browser",
            "origins": list(norm_origins),
            "candidate_origins": list(candidate_origins),
            "confirmation_required": confirmation_required,
        })
        worker = threading.Thread(
            target=self._run_worker,
            args=(runner, llm, agent, tool_registry),
            name=f"rivulet-browser-task-{tid[:8]}", daemon=True,
        )
        with self._lock:
            self._workers[tid] = worker
        worker.start()

        info = {
            "started": True, "status": "RUNNING", "state": "RUNNING",
            "task_id": tid, "run_id": rid, "session_id": runner.session_id,
            "engine": eng, "mode": "browser", "source": source,
            "route": route_norm, "reason": reason_norm, "backend": "browser",
            "origins": list(norm_origins),
            "candidate_origins": list(candidate_origins),
            "confirmation_required": confirmation_required,
            "scope_prepared": False,
            "grant_service": self.grants,
        }
        self.last_start_info[tid] = dict(info)
        return info

    def _run_worker(self, runner: BrowserTaskRunner, llm, agent, tool_registry) -> None:
        llm_factory = self.llm_factory
        if llm is None and self.llm is None and llm_factory is None:
            llm_factory = self._default_llm
        try:
            terminal = runner.run_task(
                llm=llm if llm is not None else self.llm,
                llm_factory=llm_factory, agent=agent, tool_registry=tool_registry,
                max_turns=self.max_turns, emit_lifecycle=True, emit_queued=False,
            )
        except Exception as exc:  # noqa: BLE001 - 兜底也必须清理并给唯一终态
            try:
                runner.close("worker_exception")
            finally:
                terminal = {
                    "task_id": runner.task_id, "run_id": runner.run_id,
                    "session_id": runner.session_id, "task": runner.goal,
                    "status": "error", "summary": f"浏览器任务内部异常：{exc}",
                    "steps": len(runner.tool_records), "elapsed": 0.0,
                    "error": f"{type(exc).__name__}: {exc}",
                    "last_grant_id": runner.last_grant_id,
                    "tool_actions": len(runner.tool_records),
                }
                if not runner._terminal_emitted:
                    runner._terminal_emitted = True
                    self._on_runner_progress("task.error", {"task_id": runner.task_id, "error": terminal["error"]})
                    self._on_runner_progress("task.done", terminal)
        finally:
            done_ev = None
            tid = runner.task_id
            if self._browser_egress_guard is not None:
                self._browser_egress_guard.revoke(task_id=tid)
            with self._lock:
                done_ev = self._done_events.get(tid)
                if self._active_task_id == tid:
                    self._active_task_id = ""
            if done_ev is not None:
                done_ev.set()
            # 保留已 set 的 _done_events[tid]，与 StreamRuntime.wait_for 原生语义一致
            rt = self.runtime
            release = getattr(rt, "_release_task_handles", None)
            if callable(release):
                try:
                    release(tid)
                except Exception:
                    pass
            if terminal.get("status") == "done":
                self._emit_runtime("browser.grant_settled", {
                    "task_id": tid, "run_id": runner.run_id,
                    "grant_id": terminal.get("last_grant_id", ""), "active": False,
                })

    def _default_llm(self):
        # GUI 浏览器任务在本进程运行，daemon 代理无法传递 Python 门禁实例。
        # 浏览器任务不接收附件，使用与普通对话相同的受控策略路径。
        guard = getattr(self.runtime, "egress_guard", None)
        if guard is None:
            from rivulet.effects.egress_guard import EgressGuard
            from rivulet.paths import resolve_workspace_dir
            with self._lock:
                if self._closed:
                    raise RuntimeError("浏览器任务服务已关闭")
                if self._browser_egress_guard is None:
                    directory = resolve_workspace_dir() / "desktop"
                    directory.mkdir(parents=True, exist_ok=True)
                    self._browser_egress_guard = EgressGuard(
                        allow_policy_only=True, db_path=directory / "browser-egress.sqlite3")
                guard = self._browser_egress_guard
        return default_browser_llm_factory(self.runtime, egress_guard=guard)

    def _next_runtime_task_id(self) -> str:
        rt = self.runtime
        if rt is not None and callable(getattr(rt, "next_task_id", None)):
            return str(rt.next_task_id())
        return uuid.uuid4().hex[:8]

    def _on_runner_progress(self, etype: str, payload: dict) -> None:
        self._emit_runtime(etype, payload)

    def _emit_runtime(self, etype: str, data: dict) -> None:
        payload = dict(data or {})
        rt = self.runtime
        # 优先走真实 StreamRuntime 事件总线（含 Journal 持久化与既有订阅）
        if rt is not None and callable(getattr(rt, "_emit", None)):
            try:
                rt._emit(etype, **payload)
                return
            except Exception:
                pass
        # 回退：直接经 controller._on_runtime_event（适配 DaemonRuntimeProxy / 轻量 runtime）
        with self._lock:
            self._local_emit_seq += 1
            seq = self._local_emit_seq
        raw = {
            "seq": seq, "ts": time.time(), "type": etype, "data": payload,
            "event_id": f"browser-ev-{uuid.uuid4().hex[:16]}", "replay": False,
        }
        ctrl = self.controller
        if ctrl is not None and callable(getattr(ctrl, "_on_runtime_event", None)):
            ctrl._on_runtime_event(raw)

    def session_proxy_for(self, task_id: str = "") -> Optional[OwnerThreadSessionProxy]:
        with self._lock:
            tid = task_id or self._active_task_id
            r = self._runners.get(tid)
        return r.session_proxy if r is not None else None

    def get_runner(self, task_id: str = "") -> Optional[BrowserTaskRunner]:
        with self._lock:
            tid = task_id or self._active_task_id
            return self._runners.get(tid)

    def status(self, task_id: str = "") -> dict:
        with self._lock:
            if task_id:
                r = self._runners.get(task_id)
                return r.status() if r is not None else {}
            return {
                "closed": self._closed,
                "active_task_id": self._active_task_id,
                "tasks": {tid: r.status() for tid, r in self._runners.items()},
            }

    def wait_for(self, task_id: str, timeout: Optional[float] = None) -> bool:
        with self._lock:
            ev = self._done_events.get(task_id)
        if ev is None:
            rt_ev = getattr(self.runtime, "_done_events", {}).get(task_id) \
                if isinstance(getattr(self.runtime, "_done_events", None), dict) else None
            ev = rt_ev
        return bool(ev and ev.wait(timeout))

    def stop(self, task_id: str = "", reason: str = "browser_service_stop") -> dict:
        with self._lock:
            if task_id:
                targets = [self._runners[task_id]] if task_id in self._runners else []
            else:
                # 停止当前所有未终结的浏览器任务（不触碰普通 CUA runtime 以外的桌面状态）
                targets = [r for r in self._runners.values()
                           if not r._terminal_emitted and not r._stop_event.is_set()]
        results = {}
        for r in targets:
            if self._browser_egress_guard is not None:
                self._browser_egress_guard.revoke(task_id=r.task_id)
            self._emit_runtime("state", {"task_id": r.task_id, "state": "stopping"})
            results[r.task_id] = r.stop(reason=reason)
        return {"stopped": list(results), "results": results}

    def close(self, timeout_s: float = 15.0) -> dict:
        with self._lock:
            self._closed = True
            runners = list(self._runners.values())
            workers = list(self._workers.values())
        out = self.stop(reason="browser_service_close")
        for r in runners:
            try:
                r.close("browser_service_close")
            except Exception:
                pass
        deadline = time.monotonic() + max(1.0, float(timeout_s))
        for w in workers:
            if w is threading.current_thread():
                continue
            left = deadline - time.monotonic()
            if left <= 0:
                break
            w.join(timeout=min(2.0, left))
        alive_owners = [r.task_id for r in runners if r._owner_thread is not None and r._owner_thread.is_alive()]
        alive_workers = [w for w in workers if w.is_alive()]
        if not alive_workers and not alive_owners and self._browser_egress_guard is not None:
            self._browser_egress_guard.close()
            self._browser_egress_guard = None
        return {"ok": not alive_owners and not alive_workers and not out.get("failed"),
                "alive_owner_tasks": alive_owners}
