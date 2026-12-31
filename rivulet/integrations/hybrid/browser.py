"""Shared browser adapter with explicit instance/tab/origin authorization (Task T3).

Implements a unified ``target / observe / dispatch / verify`` interface over an
injected CDP transport or the native ``browser_task_runner`` backend. Security
invariants:
  * Only a user-authorized browser instance, tab and origin may be used.
  * No global debugging port is opened automatically; wildcard endpoints and
    auto-discovered ports are rejected.
  * Authorization is never reused across origins or tabs.
  * Before dispatch the semantic DOM target is re-checked for uniqueness and
    identity; navigation or tab switches invalidate the prior token.
  * Missing CDP capability returns explicit ``unsupported`` (or caller-provided
    UIA/visual capability) and never silently takes over the foreground.
"""
from __future__ import annotations

import json
import time
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from rivulet.integrations.hybrid.authorization import HostAuthorization, normalize_origin
from rivulet.integrations.hybrid.contracts import (
    CoreError, GroundedTarget, HostScope, ObservationRequest, _strip_secrets,
)

__all__ = ["BrowserAdapter", "BrowserTaskRunnerBackend"]

_DOM_ACTIONS = frozenset(("click", "right_click", "double_click", "fill", "set_value",
                          "invoke", "scroll", "navigate", "verify"))


class BrowserTaskRunnerBackend:
    """Adapt native browser_task_runner tool semantics to the shared interface.

    ``invoke`` is a callable ``(tool_name, args) -> dict`` backed by the
    browser_task_runner's authorized tool registry (browser_read/click/fill/
    scroll/navigate). It never bypasses ``TaskGrantService`` checks.
    """

    TOOL_MAP = {
        "click": "browser_click", "right_click": "browser_click",
        "double_click": "browser_click", "fill": "browser_fill",
        "set_value": "browser_fill", "invoke": "browser_click",
        "scroll": "browser_scroll", "navigate": "browser_navigate",
        "observe": "browser_read", "verify": "browser_read",
    }

    def __init__(self, invoke: Callable[[str, dict], Any]):
        self.invoke = invoke

    def page_state(self) -> dict:
        result = self.invoke("browser_read", {})
        return result if isinstance(result, dict) else {"result": result}

    def query_candidates(self, target: Optional[dict] = None) -> list[dict]:
        state = self.page_state()
        candidates = state.get("dom_candidates") or state.get("elements") or []
        return [dict(c) for c in candidates if isinstance(c, dict)]

    def dispatch(self, action: str, selector: str, args: dict) -> dict:
        tool = self.TOOL_MAP.get(action)
        if tool is None:
            return {"status": "NOT_EXECUTED", "code": "UNSUPPORTED_ACTION",
                    "error": f"Unsupported browser action: {action}"}
        call_args = dict(args or {})
        if tool == "browser_click":
            call_args["selector"] = selector
        elif tool == "browser_fill":
            call_args["selector"] = selector
            call_args.setdefault("text", str(call_args.get("value") or ""))
        elif tool == "browser_navigate":
            call_args.setdefault("url", selector)
        out = self.invoke(tool, call_args)
        if isinstance(out, str):
            return {"status": "UNKNOWN" if "拒绝" in out or "denied" in out.lower() else "VERIFIED",
                    "code": "BLOCKED_POLICY" if "拒绝" in out else "OK", "error": out}
        return out if isinstance(out, dict) else {"status": "UNKNOWN", "result": out}

    def verify(self, expectation: dict) -> dict:
        state = self.page_state()
        text = str(state.get("text") or state.get("text_content") or "")
        if "text_contains" in expectation:
            ok = str(expectation["text_contains"]) in text
            return {"status": "VERIFIED" if ok else "FAILED", "matched": ok}
        if "url" in expectation:
            current = str(state.get("url") or "")
            ok = current == str(expectation["url"])
            return {"status": "VERIFIED" if ok else "FAILED", "matched": ok}
        return {"status": "UNKNOWN", "matched": None}


class BrowserAdapter:
    """Unified target/observe/dispatch/verify with strict scope binding."""

    def __init__(self, *, authorization: HostAuthorization,
                 cdp_transport: Any = None,
                 runner_backend: Optional[BrowserTaskRunnerBackend] = None,
                 fallback_capabilities: Optional[dict[str, bool]] = None,
                 clock: Callable[[], float] = time.time):
        self.authorization = authorization
        self.cdp_transport = cdp_transport
        self.runner_backend = runner_backend
        self.fallback_capabilities = dict(fallback_capabilities or {})
        self.clock = clock
        self._binding: dict[str, dict] = {}

    @property
    def available(self) -> bool:
        return self.cdp_transport is not None or self.runner_backend is not None

    @staticmethod
    def _normalize_endpoint(endpoint: str) -> tuple[bool, str]:
        """Reject wildcard/global debug endpoints; never auto-launch a port."""
        text = str(endpoint or "").strip()
        if not text:
            return False, "missing CDP endpoint"
        if "://" not in text:
            text = "http://" + text
        parts = urlsplit(text)
        if parts.hostname in {"0.0.0.0", "::", "127.0.0.1", "localhost"}:
            if parts.hostname in {"0.0.0.0", "::"}:
                return False, "global debug endpoint is not permitted"
            return True, text
        return False, "Only an explicitly authorized local browser instance endpoint is permitted"

    def authorize_instance(self, scope: HostScope, *, instance_id: str,
                           tab_id: str, origin: str, url: str,
                           cdp_endpoint: str = "",
                           allowed_origins: tuple[str, ...] = ()) -> dict:
        """Bind one user-authorized instance+tab+origin; never cross-reuse."""
        if not self.available:
            raise CoreError("BROWSER_CDP_UNAVAILABLE",
                            "No authorized CDP or browser runner capability is available",
                            status="UNSUPPORTED")
        if cdp_endpoint:
            ok, reason = self._normalize_endpoint(cdp_endpoint)
            if not ok:
                raise CoreError("ORIGIN_NOT_AUTHORIZED", reason, status="BLOCKED")
        origin_norm = normalize_origin(str(origin or ""))
        url_text = str(url or "")
        if not origin_norm or normalize_origin(url_text) != origin_norm:
            raise CoreError("ORIGIN_NOT_AUTHORIZED", "A trusted origin and matching URL are required",
                            status="BLOCKED")
        allowed = tuple(normalize_origin(o) for o in allowed_origins if normalize_origin(o))
        if allowed and origin_norm not in allowed:
            raise CoreError("ORIGIN_NOT_AUTHORIZED", "Origin is outside the authorized allowlist",
                            status="BLOCKED")
        grant = self.authorization.bind_page(origin_norm, url_text)
        if not grant:
            raise CoreError("ORIGIN_NOT_AUTHORIZED", "Origin was not explicitly authorized",
                            status="BLOCKED")
        key = _strip_secrets(scope.key)
        previous = self._binding.get(key)
        if previous and previous["origin"] != origin_norm and previous["tab_id"] != str(tab_id):
            raise CoreError("ORIGIN_NOT_AUTHORIZED",
                            "Authorization cannot be reused across origins or tabs", status="BLOCKED")
        binding = {
            "instance_id": _strip_secrets(str(instance_id)),
            "tab_id": _strip_secrets(str(tab_id)),
            "origin": origin_norm, "url": url_text,
            "cdp_endpoint": _strip_secrets(cdp_endpoint),
            "bound_at": self.clock(),
        }
        self._binding[key] = binding
        return {"authorized": True, "binding": dict(binding)}

    def _binding_for(self, scope: HostScope) -> Optional[dict]:
        return self._binding.get(_strip_secrets(scope.key))

    def _backend(self) -> Any:
        return self.cdp_transport or self.runner_backend

    def _page_identity(self, scope: HostScope) -> dict:
        binding = self._binding_for(scope)
        if binding is None:
            raise CoreError("ORIGIN_NOT_AUTHORIZED", "Authorize the browser instance/tab/origin first",
                            status="BLOCKED")
        backend = self._backend()
        state = backend.page_state() if hasattr(backend, "page_state") else {}
        state = state if isinstance(state, dict) else {}
        origin_norm = normalize_origin(str(state.get("origin") or state.get("url") or ""))
        tab_id = _strip_secrets(str(state.get("tab_id") or binding["tab_id"]))
        instance_id = _strip_secrets(str(state.get("instance_id") or binding["instance_id"]))
        if origin_norm != binding["origin"] or tab_id != binding["tab_id"] or (
                instance_id and instance_id != binding["instance_id"]):
            self._binding.pop(_strip_secrets(scope.key), None)
            raise CoreError("STALE_OBSERVATION",
                            "Navigation or tab switch invalidated the browser authorization",
                            status="BLOCKED")
        return {"binding": binding, "state": state}

    def target(self, scope: HostScope, selector: str) -> GroundedTarget:
        """Resolve a stable semantic DOM target and re-check uniqueness."""
        identity = self._page_identity(scope)
        backend = self._backend()
        candidates = backend.query_candidates({"selector": selector}) if hasattr(
            backend, "query_candidates") else (identity["state"].get("dom_candidates") or [])
        matches = [c for c in candidates if isinstance(c, dict) and (
            str(c.get("selector") or "") == selector
            or str(c.get("id") or "") == selector
            or str(c.get("role") or "") == selector
        )]
        if len(matches) != 1:
            raise CoreError("STALE_OBSERVATION",
                            "DOM target is missing or ambiguous; re-observe before dispatch",
                            status="BLOCKED")
        cand = matches[0]
        return GroundedTarget(
            kind="dom", id=str(cand.get("id") or ""), selector=selector,
            name=str(cand.get("name") or ""), role=str(cand.get("role") or ""),
            bounds=cand.get("bounds"), origin=identity["binding"]["origin"],
            url=identity["binding"]["url"])

    def observe(self, scope: HostScope, request: Optional[ObservationRequest] = None) -> dict:
        request = request or ObservationRequest()
        identity = self._page_identity(scope)
        state = dict(identity["state"])
        candidates = self._backend().query_candidates() if hasattr(
            self._backend(), "query_candidates") else (state.get("dom_candidates") or [])
        result = {
            "mode": "semantic", "route": "dom", "reason_code": "UNIQUE_STRUCTURED_TARGET",
            "capability": "dom", "origin": identity["binding"]["origin"],
            "url": identity["binding"]["url"], "tab_id": identity["binding"]["tab_id"],
            "dom_candidates": [dict(c) for c in candidates if isinstance(c, dict)],
            "window": state.get("window") or {"title": state.get("title") or ""},
            "region": {}, "ts": self.clock(),
        }
        # Pure semantic responses never embed image bytes.
        if request.requires_image:
            result["image"] = state.get("image")
            result["mode"] = "full" if result["image"] else "semantic"
        return result

    def dispatch(self, scope: HostScope, action: str, target: Any,
                 args: Optional[dict] = None) -> dict:
        if action not in _DOM_ACTIONS:
            raise CoreError("UNSUPPORTED_ACTION", f"Unsupported browser action: {action}",
                            status="NOT_EXECUTED")
        grounded = self.target(scope, target.get("selector") if isinstance(target, dict) else str(target or ""))
        # Re-check identity and uniqueness immediately before input dispatch.
        self._page_identity(scope)
        backend = self._backend()
        if hasattr(backend, "dispatch"):
            out = backend.dispatch(action, grounded.selector, dict(args or {}))
        else:
            out = backend.execute(action, {"selector": grounded.selector}, dict(args or {}))
        out = dict(out or {})
        out.setdefault("route", "dom")
        out.setdefault("capability", "dom")
        out.setdefault("reason_code", "UNIQUE_STRUCTURED_TARGET")
        return out

    def verify(self, scope: HostScope, expectation: dict) -> dict:
        self._page_identity(scope)
        backend = self._backend()
        out = backend.verify(expectation or {}) if hasattr(backend, "verify") else self.observe(scope)
        out = dict(out or {})
        out.setdefault("route", "dom")
        out.setdefault("reason_code", "OK")
        return out

    def unsupported(self, *, reason: str = "Browser CDP capability is unavailable") -> dict:
        """Explicit unsupported result; never silently take over the foreground."""
        fallback = [name for name, enabled in self.fallback_capabilities.items() if enabled]
        return {
            "status": "UNSUPPORTED", "code": "BROWSER_CDP_UNAVAILABLE",
            "route": "unsupported", "reason_code": "BROWSER_CDP_UNAVAILABLE",
            "capability": "unsupported", "error": reason,
            "alternatives": fallback,
            "request_foreground_authorization": not fallback,
        }
