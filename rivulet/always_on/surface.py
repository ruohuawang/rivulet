"""V3 动态 UI 协议 rivulet.surface.v1（第09章 / V323）。

- 组件白名单；未知组件显示安全占位，非法树整体拒绝；
- 绑定仅 JSON Pointer（/a/b/0），禁止表达式执行；
- 按钮 action_id 必须由服务端注册并映射到命令白名单，用户提交后重新验证；
- 组件最多 200、深度 12、文本 16000 字符；Markdown 禁原始 HTML；Chart 仅
  line/bar/scatter 且数据 ≤2000 点；不允许任意 JS、HTML、CSS、URL 或工具名。
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Set

from rivulet.always_on import contracts as c

SURFACE_VERSION = "rivulet.surface.v1"
COMPONENTS = frozenset((
    "Text", "Markdown", "Stack", "Grid", "Card", "Table", "Metric",
    "Progress", "Input", "Select", "Checkbox", "Button", "ArtifactLink", "Chart",
))
CHART_TYPES = frozenset(("line", "bar", "scatter"))
MAX_COMPONENTS = 200
MAX_DEPTH = 12
MAX_TEXT = 16000
MAX_CHART_POINTS = 2000
_JSON_POINTER = re.compile(r"^(?:/[^/]*)*$")
_HTML_TAG = re.compile(r"<\s*/?\s*[a-zA-Z][^>]*>")
_JS_SCHEME = re.compile(r"(?i)\b(javascript|vbscript|data|file)\s*:")
_EVENT_HANDLER = re.compile(r"(?i)\bon[a-z]+\s*=")
_FORBIDDEN_PROP = frozenset(("onclick", "onload", "onerror", "script", "innerHTML",
                             "dangerouslySetInnerHTML", "eval", "href", "src", "style"))


class SurfaceError(c.ValidationError):
    """非法 Surface 树或动作。"""


class UnknownComponent(c.ValidationError):
    """未知组件：客户端应显示安全占位，不执行。"""


def validate_pointer(ptr: str) -> str:
    if not isinstance(ptr, str) or not ptr.startswith("/") or not _JSON_POINTER.match(ptr):
        raise SurfaceError(f"invalid JSON Pointer: {ptr!r}")
    if ".." in ptr or "~2" in ptr:
        raise SurfaceError("pointer traversal forbidden")
    return ptr


def _check_text(value: str) -> None:
    if not isinstance(value, str):
        raise SurfaceError("text must be string")
    if len(value) > MAX_TEXT:
        raise SurfaceError("text exceeds 16000 chars")
    if _HTML_TAG.search(value) or _JS_SCHEME.search(value) or _EVENT_HANDLER.search(value):
        raise SurfaceError("raw HTML/JS/URL forbidden in text")


def validate_surface(doc: dict, *, registered_actions: Optional[Set[str]] = None) -> dict:
    """验证 Surface 文档，返回规范化 doc；非法抛 SurfaceError。"""
    if not isinstance(doc, dict):
        raise SurfaceError("surface must be object")
    if doc.get("version") != SURFACE_VERSION:
        raise SurfaceError("unsupported surface version")
    root_id = str(doc.get("root_id") or "")
    components = doc.get("components")
    if not isinstance(components, list) or not components:
        raise SurfaceError("components must be non-empty list")
    if len(components) > MAX_COMPONENTS:
        raise SurfaceError("too many components")
    by_id: Dict[str, dict] = {}
    for comp in components:
        if not isinstance(comp, dict):
            raise SurfaceError("component must be object")
        cid = str(comp.get("id") or "")
        if not cid or cid in by_id:
            raise SurfaceError("duplicate/empty component id")
        ctype = str(comp.get("type") or "")
        if ctype not in COMPONENTS:
            raise UnknownComponent(f"unknown component: {ctype}")
        by_id[cid] = comp
    if root_id not in by_id:
        raise SurfaceError("root_id not found")

    # 检查树深度、环、所有可访问组件
    def walk(cid: str, depth: int, seen: Set[str]) -> None:
        if depth > MAX_DEPTH:
            raise SurfaceError("tree depth exceeds 12")
        if cid in seen:
            raise SurfaceError("component cycle")
        comp = by_id[cid]
        props = comp.get("props") or {}
        if not isinstance(props, dict):
            raise SurfaceError("props must be object")
        for k, v in props.items():
            if k.lower() in _FORBIDDEN_PROP:
                raise SurfaceError(f"forbidden property: {k}")
            if isinstance(v, str):
                _check_text(v)
                if "http://" in v or "https://" in v:
                    raise SurfaceError("external URL forbidden")
        # Markdown 禁原始 HTML
        if comp["type"] == "Markdown":
            _check_text(str(props.get("text") or ""))
            if "<" in str(props.get("text") or ""):
                raise SurfaceError("Markdown raw HTML forbidden")
        # Chart 类型与点数
        if comp["type"] == "Chart":
            if str(props.get("chart_type") or "") not in CHART_TYPES:
                raise SurfaceError("invalid chart type")
            data = props.get("data") or []
            if not isinstance(data, list) or len(data) > MAX_CHART_POINTS:
                raise SurfaceError("chart data exceeds 2000 points")
        # Button action_id 必须在服务端白名单
        if comp["type"] == "Button":
            aid = str(props.get("action_id") or "")
            if not aid or (registered_actions is not None and aid not in registered_actions):
                raise SurfaceError(f"unregistered action_id: {aid}")
        # bindings 仅 JSON Pointer
        bindings = comp.get("bindings") or {}
        if not isinstance(bindings, dict):
            raise SurfaceError("bindings must be object")
        for v in bindings.values():
            validate_pointer(str(v))
        children = comp.get("children") or []
        if not isinstance(children, list):
            raise SurfaceError("children must be list")
        for ch in children:
            walk(str(ch), depth + 1, seen | {cid})

    walk(root_id, 1, set())
    return doc


def resolve_pointer(data: Any, pointer: str) -> Any:
    """仅按 JSON Pointer 读取数据，不执行表达式。"""
    validate_pointer(pointer)
    cur = data
    for part in pointer.split("/")[1:]:
        token = part.replace("~1", "/").replace("~0", "~")
        if isinstance(cur, dict):
            if token not in cur:
                return None
            cur = cur[token]
        elif isinstance(cur, list):
            try:
                cur = cur[int(token)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return cur
