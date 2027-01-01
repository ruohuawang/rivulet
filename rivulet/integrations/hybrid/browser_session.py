"""Explicit browser session manager for the shared CUA Core (Rivulet 1.5.4 / T2).

Owns the transport for one authorized browser session per task scope:

  * reuse a controlled Playwright session that is already attached to the
    scope, or a borrowed session explicitly named by the user;
  * attach an explicitly configured loopback CDP endpoint through an injected
    connector (never scans ports, never opens a public debug port);
  * launch a new controlled browser only when the user chooses to.

Every session records whether it is **owned** (created here and closed on
release) or **borrowed** (detached only, never closed). DOM observe / find /
action / verify share the same task state machine in ``SharedCuaService``.
"""
from __future__ import annotations

import importlib.util
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from rivulet.integrations.hybrid.contracts import CoreError, _strip_secrets

__all__ = [
    "BrowserSessionManager", "ControlledSessionTransport", "as_transport",
    "browser_guidance",
]

_DOM_PAGE_STATE_JS = """() => ({
  url: String(location.href || ''),
  origin: String(location.origin || ''),
  title: String(document.title || ''),
  text: String((document.body && document.body.innerText) || '').slice(0, 20000)
})"""

_DOM_CANDIDATES_JS = """() => {
  const nodes = Array.from(document.querySelectorAll(
    'a[href],button,input,select,textarea,[role],[contenteditable="true"],[onclick]'));
  const seen = new Set();
  const out = [];
  for (const el of nodes) {
    if (seen.has(el)) continue;
    seen.add(el);
    if (out.length >= 80) break;
    const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : {left:0,top:0,width:0,height:0};
    const visible = !!(rect.width || rect.height) &&
      (typeof getComputedStyle !== 'function' || getComputedStyle(el).visibility !== 'hidden');
    let selector = '';
    if (el.id) selector = '#' + el.id;
    else if (el.getAttribute && el.getAttribute('name')) {
      selector = el.tagName.toLowerCase() + '[name="' + el.getAttribute('name').replace(/"/g, '\\\\"') + '"]';
    } else if (el.getAttribute && el.getAttribute('aria-label')) {
      selector = el.tagName.toLowerCase() + '[aria-label="' + el.getAttribute('aria-label').replace(/"/g, '\\\\"') + '"]';
    } else {
      const parent = el.parentElement;
      if (parent) {
        const siblings = Array.from(parent.children).filter(c => c.tagName === el.tagName);
        const idx = siblings.indexOf(el) + 1;
        selector = el.tagName.toLowerCase() + ':nth-of-type(' + idx + ')';
      }
    }
    out.push({
      selector,
      id: el.id || '',
      name: String(el.getAttribute('aria-label') || el.innerText || el.value ||
                   el.getAttribute('placeholder') || el.getAttribute('title') || '').trim().slice(0, 120),
      role: String(el.getAttribute('role') || el.tagName.toLowerCase()),
      tag: el.tagName.toLowerCase(),
      text: String(el.innerText || '').trim().slice(0, 200),
      bounds: {x: rect.left, y: rect.top, width: rect.width, height: rect.height},
      enabled: !(el.disabled === true || el.getAttribute('aria-disabled') === 'true'),
      visible,
    });
  }
  return out;
}"""


def browser_guidance() -> dict:
    """Actionable guidance shown when no authorized browser connection exists."""
    return {
        "status": "UNSUPPORTED",
        "code": "BROWSER_CDP_UNAVAILABLE",
        "message": "没有可用的已授权浏览器会话。",
        "steps": [
            "在“能力 → 对话工具”中启用浏览器工具并填写允许的网站（每行一个 origin），"
            "Rivulet 会在用户确认后启动受控浏览器，无需填写任何 CDP 参数。",
            "若要在已打开的浏览器中操作，请在浏览器中显式开启仅监听 127.0.0.1 的本地调试端口，"
            "并在工具参数中提供该端点；Rivulet 不会扫描端口，也不会开放公网调试端口。",
            "无法获得授权连接时，可继续使用桌面窗口（UIA/视觉）方式操作该浏览器窗口。",
        ],
        "request_foreground_authorization": True,
    }


def _is_loopback_endpoint(endpoint: str) -> tuple[bool, str]:
    text = str(endpoint or "").strip()
    if not text:
        return False, "missing CDP endpoint"
    if "://" not in text:
        text = "http://" + text
    try:
        parts = urlsplit(text)
    except ValueError:
        return False, "invalid CDP endpoint"
    if parts.hostname in {"0.0.0.0", "::"}:
        return False, "global debug endpoint is not permitted"
    if parts.hostname not in {"127.0.0.1", "localhost"}:
        return False, "Only an explicitly authorized local browser endpoint (127.0.0.1/localhost) is permitted"
    return True, text


class ControlledSessionTransport:
    """Adapt an existing ``ControlledBrowserSession`` to the transport interface.

    The session's own gate (grant / origin allowlist / DOM evidence) stays
    authoritative: every action is still dispatched through the session
    methods, and a denial is reported as ``NOT_EXECUTED`` with the reason.
    """

    backend_kind = "controlled_playwright"

    def __init__(self, session: Any):
        self.session = session
        self._change_signal = None

    def change_hint(self, origin):
        """Poll a DOM mutation counter only after the caller verifies origin."""
        from rivulet.vision.hybrid_visual import DomChangeSignal
        page = self._page()
        if page is None:
            return None
        if (self._change_signal is None or self._change_signal.page is not page
                or self._change_signal.origin != origin):
            self.close_change_signal()
            self._change_signal = DomChangeSignal(page, origin)
        try:
            revision = self._change_signal.poll()
            return {"revision": revision, "changed": self._change_signal.changed}
        except Exception:
            return None

    def close_change_signal(self):
        signal, self._change_signal = self._change_signal, None
        if signal is not None:
            try:
                signal.close()
            except Exception:
                pass

    def _page(self) -> Any:
        return getattr(self.session, "_page", None)

    def page_state(self) -> dict:
        page = self._page()
        state: dict = {}
        if page is not None:
            try:
                data = page.evaluate(_DOM_PAGE_STATE_JS)
                if isinstance(data, dict):
                    state = dict(data)
            except Exception:
                state = {}
        if not state:
            state = {
                "url": str(getattr(self.session, "_last_known_url", "") or ""),
                "origin": str(getattr(self.session, "_last_known_origin", "") or ""),
                "title": "", "text": "",
            }
        session_id = str(getattr(self.session, "session_id", "") or "")
        state.setdefault("tab_id", session_id)
        state.setdefault("instance_id", session_id)
        return state

    def query_candidates(self, target: Optional[dict] = None) -> list[dict]:
        page = self._page()
        if page is None:
            return []
        try:
            items = page.evaluate(_DOM_CANDIDATES_JS) or []
        except Exception:
            return []
        out: list[dict] = []
        for index, item in enumerate(items[:80]):
            if not isinstance(item, dict):
                continue
            out.append({
                "id": f"dom:{index}",
                "selector": str(item.get("selector") or ""),
                "dom_id": str(item.get("id") or ""),
                "name": str(item.get("name") or ""),
                "role": str(item.get("role") or ""),
                "tag": str(item.get("tag") or ""),
                "text": str(item.get("text") or ""),
                "bounds": item.get("bounds"),
                "enabled": item.get("enabled", True),
                "visible": item.get("visible", True),
            })
        return out

    def dispatch(self, action: str, selector: str, args: dict) -> dict:
        session = self.session
        grant_id = str(getattr(session, "current_grant_id", "") or "")
        try:
            if action == "navigate":
                url = str(args.get("url") or selector or "")
                result = session.navigate(url, grant_id=grant_id)
            elif action in ("click", "right_click", "double_click", "invoke"):
                result = session.click(selector, grant_id=grant_id)
            elif action in ("fill", "set_value"):
                result = session.fill(selector, str(args.get("value", args.get("text", ""))),
                                      grant_id=grant_id)
            elif action == "scroll":
                dy = args.get("dy")
                if dy is None:
                    dy = int(args.get("clicks", 0) or 0) * 100
                result = session.scroll(int(dy), grant_id=grant_id)
            else:
                return {"status": "NOT_EXECUTED", "code": "UNSUPPORTED_ACTION",
                        "error": f"Unsupported browser action: {action}"}
        except Exception as exc:  # dispatch may have partially landed
            return {"status": "UNKNOWN", "code": "DISPATCH_FAILED", "error": str(exc)}
        if not isinstance(result, dict):
            return {"status": "UNKNOWN", "result": result}
        ok = bool(result.get("ok"))
        if ok:
            return {"status": "VERIFIED", "code": "OK", "result": result}
        denied = bool(result.get("denied") or result.get("blocked"))
        return {
            "status": "NOT_EXECUTED" if denied else "FAILED",
            "code": "BLOCKED_POLICY" if denied else "DISPATCH_FAILED",
            "error": str(result.get("reason") or result.get("denial_reason") or "browser action failed"),
            "result": result,
        }

    def verify(self, expectation: dict) -> dict:
        state = self.page_state()
        text = str(state.get("text") or "")
        url = str(state.get("url") or "")
        title = str(state.get("title") or "")
        if "text_contains" in expectation:
            ok = str(expectation["text_contains"]) in text
            return {"status": "VERIFIED" if ok else "FAILED", "matched": ok}
        if "url" in expectation:
            ok = url == str(expectation["url"])
            return {"status": "VERIFIED" if ok else "FAILED", "matched": ok}
        if "url_contains" in expectation:
            ok = str(expectation["url_contains"]) in url
            return {"status": "VERIFIED" if ok else "FAILED", "matched": ok}
        if "title_contains" in expectation:
            ok = str(expectation["title_contains"]) in title
            return {"status": "VERIFIED" if ok else "FAILED", "matched": ok}
        return {"status": "UNKNOWN", "matched": None}


def as_transport(obj: Any) -> Any:
    """Normalize a transport / controlled session into the transport protocol."""
    if obj is None:
        return None
    needed = ("page_state", "query_candidates", "dispatch", "verify")
    if all(callable(getattr(obj, name, None)) for name in needed):
        return obj
    if callable(getattr(obj, "click", None)) and callable(getattr(obj, "navigate", None)):
        return ControlledSessionTransport(obj)
    return None


class BrowserSessionManager:
    """One explicit browser session per task scope, with ownership tracking."""

    def __init__(self, *, state_dir: Optional[Path] = None,
                 session_factory: Optional[Callable[..., Any]] = None,
                 cdp_connector: Optional[Callable[[str], Any]] = None,
                 clock: Callable[[], float] = time.time):
        self.state_dir = Path(state_dir) if state_dir is not None else None
        self.session_factory = session_factory
        self.cdp_connector = cdp_connector
        self.clock = clock
        self._by_scope: dict[str, dict] = {}
        self._by_id: dict[str, dict] = {}

    @staticmethod
    def _key(scope: Any) -> str:
        return _strip_secrets(scope.key)

    @property
    def available(self) -> bool:
        if self.session_factory is not None or self.cdp_connector is not None:
            return True
        if self._by_scope or self._by_id:
            return True
        try:
            return importlib.util.find_spec("playwright") is not None
        except (ImportError, ValueError):
            return False

    def has_session(self, scope: Any) -> bool:
        return self._key(scope) in self._by_scope

    def backend_kind(self) -> str:
        for record in self._by_scope.values():
            if record.get("backend"):
                return str(record["backend"])
        if self.cdp_connector is not None:
            return "cdp_explicit"
        if self.available:
            return "controlled_playwright"
        return "none"

    def session_info(self, scope: Any) -> dict:
        record = self._by_scope.get(self._key(scope))
        if record is None:
            return {}
        return {k: record.get(k) for k in ("session_id", "owned", "engine", "backend",
                                           "origin", "url", "tab_id", "attached_at")}

    def transport_for(self, scope: Any) -> Any:
        record = self._by_scope.get(self._key(scope))
        return record.get("transport") if record else None

    def _record(self, scope: Any, *, transport: Any, owned: bool, session_id: str = "",
                engine: str = "", origin: str = "", url: str = "", tab_id: str = "",
                backend: str = "", raw: Any = None) -> dict:
        key = self._key(scope)
        sid = str(session_id or f"browser-{uuid.uuid4().hex[:12]}")
        record = {
            "scope_key": key, "session_id": sid, "transport": transport,
            "owned": bool(owned), "engine": str(engine or ""), "origin": str(origin or ""),
            "url": str(url or ""), "tab_id": str(tab_id or sid), "backend": str(backend or ""),
            "raw": raw, "attached_at": self.clock(),
        }
        self._by_scope[key] = record
        self._by_id[sid] = record
        return record

    def attach(self, scope: Any, transport: Any, *, owned: bool = False,
               session_id: str = "", engine: str = "", origin: str = "",
               url: str = "", tab_id: str = "", backend: str = "", raw: Any = None) -> dict:
        normalized = as_transport(transport)
        if normalized is None:
            raise CoreError("BROWSER_CDP_UNAVAILABLE", "Browser transport is not usable",
                            status="UNSUPPORTED")
        record = self._record(scope, transport=normalized, owned=owned,
                              session_id=session_id, engine=engine, origin=origin,
                              url=url, tab_id=tab_id, backend=backend, raw=raw)
        return {"started": True, "session_id": record["session_id"],
                "owned": owned, "backend": backend or "attached"}

    def attach_existing(self, scope: Any, session_id: str) -> dict:
        """Borrow a session the user explicitly selected; never steals another scope's."""
        sid = str(session_id or "")
        record = self._by_id.get(sid)
        if record is None:
            return {"started": False, "status": "UNSUPPORTED",
                    "code": "BROWSER_CDP_UNAVAILABLE",
                    "reason": f"Browser session {sid!r} is not attached to Rivulet",
                    "guidance": browser_guidance()}
        key = self._key(scope)
        if record["scope_key"] not in (key, ""):
            raise CoreError("ORIGIN_NOT_AUTHORIZED",
                            "Browser session belongs to another conversation", status="BLOCKED")
        if record["scope_key"] == key:
            return {"started": True, "session_id": sid, "owned": record["owned"],
                    "backend": record["backend"]}
        # Borrow: point this scope at the existing record without taking ownership.
        self._by_scope[key] = dict(record, scope_key=key, owned=False)
        return {"started": True, "session_id": sid, "owned": False,
                "backend": record["backend"]}

    def attach_cdp(self, scope: Any, *, endpoint: str) -> dict:
        ok, normalized = _is_loopback_endpoint(endpoint)
        if not ok:
            raise CoreError("ORIGIN_NOT_AUTHORIZED", normalized, status="BLOCKED")
        if self.cdp_connector is None:
            return {"started": False, "status": "UNSUPPORTED",
                    "code": "BROWSER_CDP_UNAVAILABLE",
                    "reason": "No explicit CDP connector is configured for this endpoint",
                    "guidance": browser_guidance()}
        try:
            connected = self.cdp_connector(normalized)
        except Exception as exc:
            return {"started": False, "status": "FAILED", "code": "BROWSER_CDP_UNAVAILABLE",
                    "reason": f"CDP connection failed: {exc}", "guidance": browser_guidance()}
        transport = as_transport(connected)
        if transport is None:
            return {"started": False, "status": "UNSUPPORTED", "code": "BROWSER_CDP_UNAVAILABLE",
                    "reason": "CDP connector returned no usable transport",
                    "guidance": browser_guidance()}
        record = self._record(scope, transport=transport, owned=False,
                              session_id=getattr(connected, "session_id", ""),
                              engine="cdp", backend="cdp_explicit")
        return {"started": True, "session_id": record["session_id"], "owned": False,
                "backend": "cdp_explicit"}

    def open_controlled(self, scope: Any, *, engine: str = "firefox",
                        origins: tuple[str, ...] = (), goal: str = "",
                        consent: Optional[Callable[[dict, str], bool]] = None,
                        session_factory: Optional[Callable[..., Any]] = None,
                        approval_id: str = "", headless: bool = False) -> dict:
        """Launch one controlled visible browser after explicit user consent."""
        factory = session_factory or self.session_factory
        if factory is None:
            try:
                from rivulet.vision.browser_adapter import ControlledBrowserSession
                factory = ControlledBrowserSession
            except Exception as exc:
                return {"started": False, "status": "UNSUPPORTED",
                        "code": "BROWSER_CDP_UNAVAILABLE",
                        "reason": f"Controlled browser is unavailable: {exc}",
                        "guidance": browser_guidance()}
        if consent is None:
            return {"started": False, "status": "BLOCKED", "code": "BLOCKED_POLICY",
                    "reason": "Launching a browser requires user consent",
                    "guidance": browser_guidance()}
        origin_list = tuple(o for o in (str(x) for x in origins) if o)

        def on_event(event: dict) -> str:
            if not isinstance(event, dict):
                return "deny:invalid-event"
            if str(event.get("type") or "") == "task_approval":
                approved = consent({"title": goal or "controlled browser",
                                    "origin": origin_list[0] if origin_list else "",
                                    "origins": list(origin_list)}, "control")
                return "allow_once" if approved else "deny:user"
            # Independent confirmations are never auto-approved by the Core.
            return "deny:requires-independent-confirmation"

        try:
            session = factory(engine=engine, headless=bool(headless),
                              allowed_origins=origin_list, on_event=on_event,
                              task_id=str(getattr(scope, "run_id", "") or ""),
                              run_id=str(getattr(scope, "run_id", "") or ""),
                              goal=goal)
        except Exception as exc:
            return {"started": False, "status": "FAILED", "code": "BROWSER_CDP_UNAVAILABLE",
                    "reason": f"Controlled browser could not be created: {exc}",
                    "guidance": browser_guidance()}
        try:
            started = session.start() if callable(getattr(session, "start", None)) else {"ok": False}
        except Exception as exc:
            started = {"ok": False, "reason": str(exc)}
        if not isinstance(started, dict) or not started.get("ok"):
            reason = str((started or {}).get("reason") or "controlled browser failed to start")
            install = (started or {}).get("install") if isinstance(started, dict) else None
            return {"started": False, "status": str((started or {}).get("status") or "FAILED"),
                    "code": "BROWSER_CDP_UNAVAILABLE", "reason": reason,
                    "install": install, "guidance": browser_guidance()}
        try:
            actions = ("navigate", "read", "click", "fill", "scroll")
            if callable(getattr(session, "prepare_scope", None)):
                session.prepare_scope(goal or "browser task", origin_list or (),
                                      actions, str(getattr(scope, "run_id", "") or ""),
                                      str(getattr(scope, "run_id", "") or ""))
            if callable(getattr(session, "authorize", None)):
                ctx = session.trusted_context("")
                session.authorize(ctx, "browse",
                                  user_approval_id=approval_id or f"core-{uuid.uuid4().hex[:12]}")
        except Exception as exc:
            try:
                session.close()
            except Exception:
                pass
            return {"started": False, "status": "BLOCKED", "code": "BLOCKED_POLICY",
                    "reason": f"Controlled browser authorization failed: {exc}",
                    "guidance": browser_guidance()}
        record = self._record(scope, transport=ControlledSessionTransport(session),
                              owned=True, session_id=str(getattr(session, "session_id", "") or ""),
                              engine=engine, origin=origin_list[0] if origin_list else "",
                              backend="controlled_playwright", raw=session)
        return {"started": True, "session_id": record["session_id"], "owned": True,
                "engine": engine, "backend": "controlled_playwright"}

    def release_scope(self, scope: Any, *, close_owned: bool = True) -> dict:
        key = self._key(scope)
        record = self._by_scope.pop(key, None)
        if record is None:
            return {"released": False}
        close_signal = getattr(record.get("transport"), "close_change_signal", None)
        if callable(close_signal):
            close_signal()
        if record.get("owned") and close_owned:
            raw = record.get("raw")
            closer = getattr(raw, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    pass
            self._by_id.pop(str(record.get("session_id") or ""), None)
        # A borrowed session is detached only; its owner still holds it.
        return {"released": True, "owned": bool(record.get("owned")),
                "closed": bool(record.get("owned") and close_owned),
                "session_id": record.get("session_id", "")}

    def close(self) -> None:
        for key in list(self._by_scope):
            record = self._by_scope.pop(key, None)
            close_signal = getattr(record.get("transport"), "close_change_signal", None) if record else None
            if callable(close_signal):
                close_signal()
            if record and record.get("owned"):
                raw = record.get("raw")
                closer = getattr(raw, "close", None)
                if callable(closer):
                    try:
                        closer()
                    except Exception:
                        pass
        self._by_id.clear()
