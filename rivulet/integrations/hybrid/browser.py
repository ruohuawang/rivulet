"""Shared browser adapter with explicit instance/tab/origin authorization (Task T2/T3).

Implements a unified ``target / observe / find / dispatch / verify`` interface
over an injected CDP transport, the native ``browser_task_runner`` backend or
an explicitly managed controlled Playwright session. Security invariants:
  * Only a user-authorized browser instance, tab and origin may be used.
  * No global debugging port is opened automatically; wildcard endpoints and
    auto-discovered ports are rejected.
  * Authorization is never reused across origins or tabs; navigation to a new
    origin requires ``reverify_origin`` consent and invalidates the old token.
  * Every dispatched action invalidates the current DOM token; the next input
    needs a fresh observation.
  * Before dispatch the semantic DOM target is re-checked for uniqueness and
    identity; missing capability returns explicit ``unsupported`` with
    actionable guidance and never silently takes over the foreground.
"""
from __future__ import annotations

import time
import uuid
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from rivulet.integrations.cua_schema import OBSERVATION_TTL_S
from rivulet.integrations.hybrid.authorization import HostAuthorization, normalize_origin
from rivulet.integrations.hybrid.browser_session import browser_guidance
from rivulet.integrations.hybrid.contracts import (
    CoreError, GroundedTarget, HostScope, ObservationRequest, _strip_secrets,
)

__all__ = ["BrowserAdapter", "BrowserTaskRunnerBackend", "browser_guidance"]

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


def _candidate_matches(cand: dict, criteria: dict) -> bool:
    for key, raw in criteria.items():
        if raw in (None, ""):
            continue
        value = str(raw)
        if key == "selector":
            if not (str(cand.get("selector") or "") == value
                    or str(cand.get("dom_id") or "") == value
                    or str(cand.get("id") or "") == value
                    or (value.startswith("#") and str(cand.get("dom_id") or "") == value[1:])):
                return False
        elif key == "id":
            if not (str(cand.get("dom_id") or "") == value or str(cand.get("id") or "") == value):
                return False
        elif key == "name":
            if str(cand.get("name") or "").casefold() != value.casefold():
                return False
        elif key == "name_contains":
            if value.casefold() not in str(cand.get("name") or "").casefold():
                return False
        elif key in ("role", "control_type"):
            if value.casefold() not in (str(cand.get("role") or "").casefold(),
                                        str(cand.get("tag") or "").casefold()):
                return False
        elif key == "tag":
            if str(cand.get("tag") or "").casefold() != value.casefold():
                return False
        elif key == "text":
            if value.casefold() not in (str(cand.get("text") or "") + " " +
                                        str(cand.get("name") or "")).casefold():
                return False
    return True


class BrowserAdapter:
    """Unified target/observe/find/dispatch/verify with strict scope binding."""

    def __init__(self, *, authorization: HostAuthorization,
                 authorization_resolver: Optional[Callable[[HostScope], HostAuthorization]] = None,
                 cdp_transport: Any = None,
                 runner_backend: Optional[BrowserTaskRunnerBackend] = None,
                 manager: Any = None,
                 fallback_capabilities: Optional[dict[str, bool]] = None,
                 clock: Callable[[], float] = time.time):
        self.authorization = authorization
        self.authorization_resolver = authorization_resolver
        self.cdp_transport = cdp_transport
        self.runner_backend = runner_backend
        self.manager = manager
        self.fallback_capabilities = dict(fallback_capabilities or {})
        self.clock = clock
        self._binding: dict[str, dict] = {}
        self._tokens: dict[str, dict] = {}
        self._seq = 0

    # ── capability / backend helpers ─────────────────────────────
    @property
    def available(self) -> bool:
        if self.cdp_transport is not None or self.runner_backend is not None:
            return True
        if self.manager is not None:
            return bool(self.manager.available)
        return False

    def backend_kind(self) -> str:
        if self.manager is not None:
            for scope_key, record in getattr(self.manager, "_by_scope", {}).items():
                if record.get("backend"):
                    return str(record["backend"])
            if self.cdp_transport is None and self.runner_backend is None:
                return str(self.manager.backend_kind())
        if self.cdp_transport is not None:
            return "cdp"
        if self.runner_backend is not None:
            return "runner"
        return "none"

    def guidance(self) -> dict:
        info = browser_guidance()
        fallback = [name for name, enabled in self.fallback_capabilities.items() if enabled]
        info["alternatives"] = fallback
        info["request_foreground_authorization"] = not fallback
        return info

    @staticmethod
    def _normalize_endpoint(endpoint: str) -> tuple[bool, str]:
        """Reject wildcard/global debug endpoints; never auto-launch a port."""
        text = str(endpoint or "").strip()
        if not text:
            return False, "missing CDP endpoint"
        if "://" not in text:
            text = "http://" + text
        parts = urlsplit(text)
        if parts.hostname in {"0.0.0.0", "::"}:
            return False, "global debug endpoint is not permitted"
        if parts.hostname in {"127.0.0.1", "localhost"}:
            return True, text
        return False, "Only an explicitly authorized local browser instance endpoint is permitted"

    def _auth(self, scope: HostScope) -> HostAuthorization:
        resolver = self.authorization_resolver
        if callable(resolver):
            return resolver(scope)
        return self.authorization

    def _backend(self, scope: Optional[HostScope] = None) -> Any:
        if scope is not None and self.manager is not None:
            transport = self.manager.transport_for(scope)
            if transport is not None:
                return transport
        return self.cdp_transport or self.runner_backend

    def _require_backend(self, scope: HostScope) -> Any:
        backend = self._backend(scope)
        if backend is None:
            if self.manager is not None and self.manager.has_session(scope):
                raise CoreError("BROWSER_CDP_UNAVAILABLE",
                                "Browser session transport is unavailable", status="UNSUPPORTED")
            raise CoreError("BROWSER_CDP_UNAVAILABLE",
                            "No authorized browser session or transport is available; "
                            "authorize/launch a controlled browser first",
                            status="UNSUPPORTED")
        return backend

    # ── authorization & token lifecycle ──────────────────────────
    def binding_for(self, scope: HostScope) -> Optional[dict]:
        return self._binding.get(_strip_secrets(scope.key))

    def _invalidate_token(self, scope: HostScope) -> None:
        key = _strip_secrets(scope.key)
        self._tokens.pop(key, None)
        binding = self._binding.get(key)
        if binding is not None:
            binding["token"] = ""

    def _mint_token(self, scope: HostScope, binding: dict, state: dict) -> str:
        key = _strip_secrets(scope.key)
        self._seq += 1
        token = "dom1." + uuid.uuid4().hex
        self._tokens[key] = {
            "token": token, "ts": self.clock(), "seq": self._seq,
            "origin": binding["origin"],
            "url": str(state.get("url") or binding.get("url") or ""),
            "tab_id": binding.get("tab_id") or "",
            "instance_id": binding.get("instance_id") or "",
        }
        binding["token"] = token
        return token

    def token_valid(self, scope: HostScope, token: str) -> tuple[bool, str]:
        key = _strip_secrets(scope.key)
        binding = self._binding.get(key)
        if binding is None:
            return False, "ORIGIN_NOT_AUTHORIZED"
        payload = self._tokens.get(key)
        if not payload or not token or token != payload.get("token"):
            return False, "STALE_OBSERVATION"
        if self.clock() - float(payload.get("ts") or 0) > OBSERVATION_TTL_S:
            self._invalidate_token(scope)
            return False, "STALE_OBSERVATION"
        return True, "OK"

    def authorize_instance(self, scope: HostScope, *, instance_id: str,
                           tab_id: str, origin: str, url: str,
                           cdp_endpoint: str = "",
                           allowed_origins: tuple[str, ...] = (),
                           engine: str = "") -> dict:
        """Bind one user-authorized instance+tab+origin; never cross-reuse."""
        if not self.available:
            raise CoreError("BROWSER_CDP_UNAVAILABLE",
                            "No authorized CDP, controlled browser or runner capability is available",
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
        key = _strip_secrets(scope.key)
        previous = self._binding.get(key)
        tab_norm = str(tab_id or (previous or {}).get("tab_id") or "")
        if previous and previous["origin"] == origin_norm and (
                not tab_norm or previous.get("tab_id") == tab_norm):
            # In-scope reuse of an already authorized binding (no re-prompt).
            return {"authorized": True, "binding": dict(previous), "reused": True}
        if previous and (previous["origin"] != origin_norm or (
                tab_norm and previous.get("tab_id") != tab_norm)):
            raise CoreError("ORIGIN_NOT_AUTHORIZED",
                            "Authorization cannot be reused across origins or tabs; "
                            "call reverify for cross-origin navigation",
                            status="BLOCKED")
        auth = self._auth(scope)
        grant = auth.bind_page(origin_norm, url_text, allowed_origins=allowed)
        if not grant:
            raise CoreError("ORIGIN_NOT_AUTHORIZED",
                            "Origin was not explicitly authorized or another origin is bound",
                            status="BLOCKED")
        backend = self._backend(scope)
        if backend is None:
            raise CoreError("BROWSER_CDP_UNAVAILABLE",
                            "No browser transport is attached to this session", status="UNSUPPORTED")
        info = self.manager.session_info(scope) if self.manager is not None else {}
        binding = {
            "instance_id": _strip_secrets(str(instance_id or info.get("session_id") or "")),
            "tab_id": _strip_secrets(tab_norm or str(info.get("tab_id") or "")),
            "origin": origin_norm, "url": url_text,
            "cdp_endpoint": _strip_secrets(cdp_endpoint),
            "engine": str(engine or info.get("engine") or ""),
            "session_id": _strip_secrets(str(info.get("session_id") or "")),
            "backend": str(info.get("backend") or self.backend_kind()),
            "allowed_origins": list(allowed),
            "token": "", "bound_at": self.clock(),
        }
        self._binding[key] = binding
        self._tokens.pop(key, None)
        return {"authorized": True, "binding": dict(binding)}

    def _page_identity(self, scope: HostScope) -> dict:
        key = _strip_secrets(scope.key)
        binding = self._binding.get(key)
        if binding is None:
            raise CoreError("ORIGIN_NOT_AUTHORIZED", "Authorize the browser instance/tab/origin first",
                            status="BLOCKED")
        backend = self._require_backend(scope)
        state = backend.page_state() if hasattr(backend, "page_state") else {}
        state = state if isinstance(state, dict) else {}
        reported_url = str(state.get("url") or "")
        origin_norm = normalize_origin(reported_url or str(state.get("origin") or ""))
        tab_id = _strip_secrets(str(state.get("tab_id") or binding.get("tab_id") or ""))
        instance_id = _strip_secrets(str(state.get("instance_id") or binding.get("instance_id") or ""))
        if origin_norm and origin_norm != binding["origin"]:
            # Page moved to another origin outside an authorized navigation:
            # drop binding + token and require explicit re-verification.
            self._binding.pop(key, None)
            self._tokens.pop(key, None)
            raise CoreError("ORIGIN_NOT_AUTHORIZED",
                            "Page origin changed; re-authorize the new origin before acting",
                            status="BLOCKED")
        if binding.get("tab_id") and tab_id and tab_id != binding["tab_id"]:
            self._binding.pop(key, None)
            self._tokens.pop(key, None)
            raise CoreError("STALE_OBSERVATION",
                            "Tab switch invalidated the browser authorization",
                            status="BLOCKED")
        if binding.get("instance_id") and instance_id and instance_id != binding["instance_id"]:
            self._binding.pop(key, None)
            self._tokens.pop(key, None)
            raise CoreError("STALE_OBSERVATION",
                            "Browser instance changed; re-authorize first", status="BLOCKED")
        if reported_url:
            binding["url"] = reported_url
        return {"binding": binding, "state": state}

    # ── DOM capabilities ─────────────────────────────────────────
    def _candidates(self, scope: HostScope, state: dict, criteria: Optional[dict] = None) -> list[dict]:
        backend = self._require_backend(scope)
        if hasattr(backend, "query_candidates"):
            try:
                candidates = backend.query_candidates(criteria or {})
            except Exception:
                candidates = []
        else:
            candidates = state.get("dom_candidates") or []
        return [dict(c) for c in (candidates or []) if isinstance(c, dict)]

    def target(self, scope: HostScope, selector: Any) -> GroundedTarget:
        """Resolve a stable semantic DOM target and re-check uniqueness."""
        identity = self._page_identity(scope)
        criteria = dict(selector) if isinstance(selector, dict) else {"selector": str(selector or "")}
        candidates = self._candidates(scope, identity["state"], criteria)
        matches = [c for c in candidates if _candidate_matches(c, criteria)]
        if len(matches) != 1:
            raise CoreError("STALE_OBSERVATION",
                            "DOM target is missing or ambiguous; re-observe before dispatch",
                            status="BLOCKED")
        cand = matches[0]
        return GroundedTarget(
            kind="dom", id=str(cand.get("id") or ""), selector=str(cand.get("selector") or ""),
            name=str(cand.get("name") or ""), role=str(cand.get("role") or ""),
            bounds=cand.get("bounds"), origin=identity["binding"]["origin"],
            url=identity["binding"]["url"])

    def find(self, scope: HostScope, target: Any) -> dict:
        """Structured-first target lookup; ambiguous/missing never guesses."""
        identity = self._page_identity(scope)
        criteria = dict(target) if isinstance(target, dict) else {"selector": str(target or "")}
        candidates = self._candidates(scope, identity["state"], criteria)
        matches = [c for c in candidates if _candidate_matches(c, criteria)]
        token = self._mint_token(scope, identity["binding"], identity["state"])
        unique = len(matches) == 1
        reason_code = ("UNIQUE_STRUCTURED_TARGET" if unique else
                       "STRUCTURED_AMBIGUOUS_LOCAL_VISION" if len(matches) > 1 else
                       "STALE_OBSERVATION")
        reason = ("" if unique else
                  "DOM target is ambiguous; use a more specific selector or local vision"
                  if len(matches) > 1 else
                  "DOM target was not found; re-observe the page")
        alternatives = [name for name, enabled in self.fallback_capabilities.items() if enabled]
        grounded = None
        if unique:
            cand = matches[0]
            grounded = GroundedTarget(
                kind="dom", id=str(cand.get("id") or ""),
                selector=str(cand.get("selector") or ""), name=str(cand.get("name") or ""),
                role=str(cand.get("role") or ""), bounds=cand.get("bounds"),
                origin=identity["binding"]["origin"], url=identity["binding"]["url"]).to_dict()
        summary = [{"id": c.get("id"), "selector": c.get("selector"), "name": c.get("name"),
                    "role": c.get("role"), "enabled": c.get("enabled", True)}
                   for c in matches[:8]]
        return {
            "status": "VERIFIED" if unique else "UNKNOWN",
            "code": "OK" if unique else "STALE_OBSERVATION",
            "reason": reason, "reason_code": reason_code,
            "route": "dom", "capability": "dom", "token": token,
            "target": grounded, "matches": len(matches), "candidates": summary,
            "needs_local_vision": not unique, "alternatives": alternatives,
            "observation": {
                "mode": "semantic", "route": "dom", "origin": identity["binding"]["origin"],
                "url": identity["binding"]["url"],
                "tab_id": identity["binding"].get("tab_id", ""),
                "dom_candidates": summary, "ts": self.clock(), "token": token,
            },
        }

    def observe(self, scope: HostScope, request: Optional[ObservationRequest] = None) -> dict:
        request = request or ObservationRequest()
        identity = self._page_identity(scope)
        state = dict(identity["state"])
        candidates = self._candidates(scope, state)
        binding = identity["binding"]
        token = self._mint_token(scope, binding, state)
        backend = self._require_backend(scope)
        change_hint = getattr(backend, "change_hint", None)
        mutation_count = None
        if callable(change_hint):
            try:
                mutation_count = change_hint(binding["origin"])
            except Exception:
                pass
        result = {
            "mode": "semantic", "route": "dom", "reason_code": "UNIQUE_STRUCTURED_TARGET",
            "capability": "dom", "origin": binding["origin"],
            "url": str(state.get("url") or binding.get("url") or ""),
            "tab_id": binding.get("tab_id", ""),
            "session_id": binding.get("session_id", ""),
            "title": str(state.get("title") or ""),
            "dom_candidates": [dict(c) for c in candidates[:80]],
            "window": state.get("window") or {"title": state.get("title") or ""},
            "region": {}, "ts": self.clock(), "token": token,
            "dom_change_hint": mutation_count,
        }
        # Pure semantic responses never embed image bytes.
        if request.requires_image:
            image = state.get("image")
            if image:
                result["image"] = image
                result["mode"] = "full"
            else:
                # No page screenshot transport: report structured-only honestly.
                result["reason_code"] = "CAPABILITY_UNAVAILABLE"
                result["visual_unavailable"] = True
        return result

    def dispatch(self, scope: HostScope, action: str, target: Any,
                 args: Optional[dict] = None) -> dict:
        if action not in _DOM_ACTIONS:
            raise CoreError("UNSUPPORTED_ACTION", f"Unsupported browser action: {action}",
                            status="NOT_EXECUTED")
        identity = self._page_identity(scope)
        binding = identity["binding"]
        args = dict(args or {})
        if action == "navigate":
            if isinstance(target, dict):
                target_url = str(target.get("url") or target.get("selector") or "")
            elif target is not None:
                target_url = str(target)
            else:
                target_url = ""
            url = str(args.get("url") or target_url)
            new_origin = normalize_origin(url)
            if not new_origin or normalize_origin(url) != new_origin:
                raise CoreError("INVALID_PARAMETERS",
                                "navigate requires an http(s) URL with a valid origin")
            allowed = tuple(args.get("allowed_origins") or binding.get("allowed_origins") or ())
            if new_origin != binding["origin"]:
                grant = self._auth(scope).reverify_origin(
                    new_origin, url, allowed_origins=allowed)
                if not grant:
                    raise CoreError("ORIGIN_NOT_AUTHORIZED",
                                    "Cross-origin navigation requires explicit re-authorization",
                                    status="BLOCKED")
                binding["origin"] = new_origin
                binding["url"] = url
                self._invalidate_token(scope)
            else:
                binding["url"] = url
            dispatch_target = url
        else:
            grounded = self.target(scope, target)
            # Re-check identity and uniqueness immediately before input dispatch.
            self._page_identity(scope)
            dispatch_target = grounded.selector
        backend = self._require_backend(scope)
        if hasattr(backend, "dispatch"):
            out = backend.dispatch(action, dispatch_target, args)
        else:
            out = backend.execute(action, {"selector": dispatch_target}, args)
        out = dict(out or {})
        out.setdefault("route", "dom")
        out.setdefault("capability", "dom")
        out.setdefault("reason_code", "UNIQUE_STRUCTURED_TARGET")
        # Any dispatched action may change the page: old DOM token is spent.
        self._invalidate_token(scope)
        return out

    def verify(self, scope: HostScope, expectation: dict) -> dict:
        self._page_identity(scope)
        backend = self._require_backend(scope)
        out = backend.verify(expectation or {}) if hasattr(backend, "verify") else self.observe(scope)
        out = dict(out or {})
        out.setdefault("route", "dom")
        out.setdefault("reason_code", "OK")
        return out

    def release_scope(self, scope: HostScope) -> dict:
        key = _strip_secrets(scope.key)
        self._binding.pop(key, None)
        self._tokens.pop(key, None)
        if self.manager is not None:
            return self.manager.release_scope(scope)
        return {"released": False}

    def unsupported(self, *, reason: str = "Browser CDP capability is unavailable") -> dict:
        """Explicit unsupported result; never silently take over the foreground."""
        fallback = [name for name, enabled in self.fallback_capabilities.items() if enabled]
        return {
            "status": "UNSUPPORTED", "code": "BROWSER_CDP_UNAVAILABLE",
            "route": "unsupported", "reason_code": "BROWSER_CDP_UNAVAILABLE",
            "capability": "unsupported", "error": reason,
            "alternatives": fallback,
            "guidance": self.guidance(),
            "request_foreground_authorization": not fallback,
        }
