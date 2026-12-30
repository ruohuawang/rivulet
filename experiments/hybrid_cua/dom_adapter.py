"""Playwright CDP DOM adapter for the local authorized fixture browser (Task T3).

Security invariants:
- Origin allowlist is 127.0.0.1 only; every navigation is re-checked against the
  bound origin/url before query, dispatch and verification.
- ``task_id`` / ``grant_id`` binding is verified against the authorization object
  or TaskGrantService before use and re-checked on every operation.
- Sensitive input values are redacted from ``dom_candidates`` and evidence.
- The fixture's ``/state`` endpoint belongs to the independent oracle; this
  adapter never reads it and never uses model self-report as success evidence.
- Disconnected CDP or navigation changes return ``UNKNOWN`` / ``STALE_OBSERVATION``.
"""
from __future__ import annotations

import time
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

from rivulet.kernel.task_grants import normalize_origin, origin_matches

__all__ = [
    "DomAdapter", "FakeDomAdapter", "DomAdapterError",
    "ALLOWED_HOST", "ALLOWED_SCHEME", "DOM_CANDIDATE_KEYS",
]

ALLOWED_HOST = "127.0.0.1"
ALLOWED_SCHEME = "http"
DOM_CANDIDATE_KEYS = (
    "id", "selector", "role", "name", "value", "bounds", "enabled", "visible", "sensitive",
)
SUPPORTED_ACTIONS = frozenset({"click", "fill", "set_value", "scroll"})
REDACTED_VALUE = ""

_DOM_CANDIDATES_JS = r"""
() => {
  const out = [];
  const nodes = document.querySelectorAll(
    'a,button,input,textarea,select,li[data-item],[id$="-status"],[role],[contenteditable="true"],[data-testid]');
  const visible = (el) => {
    const style = window.getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    return style.visibility !== 'hidden' && style.display !== 'none'
      && Number(style.opacity) > 0 && rect.width > 0 && rect.height > 0;
  };
  const selectorFor = (el) => {
    if (el.id) return '#' + CSS.escape(el.id);
    const tid = el.getAttribute('data-testid') || el.getAttribute('data-qa');
    if (tid) return '[data-testid="' + CSS.escape(tid) + '"]';
    const parts = [];
    let cur = el;
    for (let d = 0; cur && cur.nodeType === 1 && d < 12; d++) {
      const tag = cur.tagName.toLowerCase();
      let idx = 1;
      for (let sib = cur.previousElementSibling; sib; sib = sib.previousElementSibling) {
        if (sib.tagName.toLowerCase() === tag) idx++;
      }
      parts.unshift(tag + ':nth-of-type(' + idx + ')');
      if (cur === document.body || cur === document.documentElement) break;
      cur = cur.parentElement;
    }
    return parts.join('>');
  };
  const roleOf = (el) => {
    const explicit = el.getAttribute('role');
    if (explicit) return explicit;
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    if (tag === 'a') return 'link';
    if (tag === 'button' || (tag === 'input' && ['submit', 'button', 'reset'].includes(type))) return 'button';
    if (tag === 'textarea' || tag === 'select' || tag === 'input') return 'textbox';
    return tag;
  };
  for (let i = 0; i < nodes.length; i++) {
    const el = nodes[i];
    const rect = el.getBoundingClientRect();
    const type = (el.getAttribute('type') || '').toLowerCase();
    const autocomplete = (el.getAttribute('autocomplete') || '').toLowerCase();
    const label = el.getAttribute('aria-label') || el.getAttribute('data-testid') || '';
    const name = label || el.getAttribute('name') || el.id || (el.innerText || '').trim().slice(0, 80);
    const sensitive = type === 'password' || type === 'file'
      || /current-password|new-password|cc-|card|cvv|cvc/.test(autocomplete)
      || el.getAttribute('data-sensitive') === 'true'
      || /pass(word)?|pwd|otp|captcha|card|cvv/i.test(name);
    const selector = selectorFor(el);
    out.push({
      id: 'dom:' + selector,
      selector: selector,
      role: roleOf(el),
      name: name,
      data_id: el.getAttribute('data-id') || el.getAttribute('data-item') || '',
      value: sensitive ? '' : String(el.value != null ? el.value : (el.innerText || '')).slice(0, 512),
      bounds: {left: rect.left, top: rect.top, width: rect.width, height: rect.height},
      enabled: el.disabled !== true,
      visible: visible(el),
      sensitive: Boolean(sensitive)
    });
  }
  return out;
}
"""

_DOM_STATE_JS = r"""
(selector) => {
  const root = selector ? document.querySelectorAll(selector) : [];
  let element = null;
  if (root.length) {
    const el = root[0];
    const type = (el.getAttribute('type') || '').toLowerCase();
    const autocomplete = (el.getAttribute('autocomplete') || '').toLowerCase();
    const sensitive = type === 'password' || type === 'file'
      || /current-password|new-password|cc-|card|cvv|cvc/.test(autocomplete)
      || el.getAttribute('data-sensitive') === 'true';
    const rect = el.getBoundingClientRect();
    element = {
      count: root.length,
      value: sensitive ? '' : String(el.value != null ? el.value : ''),
      text: (el.innerText || el.textContent || '').trim().slice(0, 4000),
      visible: Boolean(rect.width > 0 && rect.height > 0),
      enabled: el.disabled !== true,
      checked: Boolean(el.checked),
      sensitive: Boolean(sensitive)
    };
  }
  return {
    url: location.href,
    title: document.title || '',
    text: (document.body && document.body.innerText || '').slice(0, 8000),
    element: element
  };
}
"""


class DomAdapterError(Exception):
    def __init__(self, code: str, message: str, *, status: str = "NOT_EXECUTED",
                 unknown: bool = False):
        super().__init__(message)
        self.code = code
        self.status = status
        self.unknown = unknown


def _origin_of(url: str) -> str:
    try:
        return normalize_origin(str(url or ""))
    except (TypeError, ValueError):
        return ""


def _sanitize_candidate(raw: dict) -> dict:
    sensitive = bool(raw.get("sensitive", False))
    bounds = raw.get("bounds")
    if isinstance(bounds, dict):
        bounds = {k: bounds.get(k) for k in ("left", "top", "width", "height")}
    else:
        bounds = None
    return {
        "id": str(raw.get("id") or raw.get("selector") or ""),
        "selector": str(raw.get("selector") or ""),
        "role": str(raw.get("role") or ""),
        "name": str(raw.get("name") or ""),
        "data_id": str(raw.get("data_id") or ""),
        "value": REDACTED_VALUE if sensitive else str(raw.get("value") or ""),
        "bounds": bounds,
        "enabled": bool(raw.get("enabled", True)),
        "visible": bool(raw.get("visible", True)),
        "sensitive": sensitive,
    }


class _BaseDomAdapter:
    """Shared origin/binding validation, timing and error semantics."""

    def __init__(
        self,
        *,
        cdp_endpoint: str,
        task_id: str,
        grant_id: str,
        authorization: Any = None,
        allowed_origins: Iterable[str] = (),
        expected_origin: Optional[str] = None,
        grant_service: Any = None,
        clock: Any = time.monotonic_ns,
    ) -> None:
        self.cdp_endpoint = str(cdp_endpoint or "")
        self.task_id = str(task_id or "")
        self.grant_id = str(grant_id or "")
        self.authorization = authorization
        self.grant_service = grant_service
        self.expected_origin = _origin_of(expected_origin) if expected_origin else ""
        self.allowed_origins = tuple(o for o in (_origin_of(x) for x in allowed_origins) if o)
        self.clock = clock
        self.timings_ns: dict[str, int] = {"dom_query": 0, "dispatch": 0, "verify": 0}
        self._connected = False
        self._bound_origin = ""
        self._bound_url = ""
        self._candidates: list[dict] = []
        self._query_revision = 0
        self.last_status: str = "OK"
        self.last_error_code: str = ""
        self.last_error: dict = {}

    @property
    def bound_origin(self) -> str:
        return self._bound_origin

    @property
    def bound_url(self) -> str:
        return self._bound_url

    @property
    def connected(self) -> bool:
        return self._connected

    def snapshot_timings(self) -> dict[str, int]:
        return dict(self.timings_ns)

    def _verify_origin(self, origin: str) -> str:
        norm = _origin_of(origin)
        if not norm:
            raise DomAdapterError("ORIGIN_NOT_ALLOWED", "Invalid browser origin")
        parts = urlsplit(norm)
        if parts.scheme != ALLOWED_SCHEME or parts.hostname != ALLOWED_HOST:
            raise DomAdapterError(
                "ORIGIN_NOT_ALLOWED",
                f"Origin is outside the 127.0.0.1 allowlist: {norm}",
            )
        if self.allowed_origins and norm not in self.allowed_origins:
            raise DomAdapterError("ORIGIN_NOT_ALLOWED", f"Origin not in explicit allowlist: {norm}")
        if self.expected_origin and norm != self.expected_origin:
            raise DomAdapterError("ORIGIN_NOT_ALLOWED", f"Origin does not match expected origin: {norm}")
        return norm

    def _verify_binding(self, origin: str, url: str) -> None:
        norm = self._verify_origin(origin)
        if not self.task_id or not self.grant_id:
            raise DomAdapterError("GRANT_BINDING_MISMATCH", "task_id and grant_id are required")
        if self.grant_service is not None:
            grant = self.grant_service.get(self.grant_id)
            if grant is None or not getattr(grant, "active", False):
                raise DomAdapterError("GRANT_BINDING_MISMATCH", "Grant is inactive or unknown",
                                      unknown=True)
            scope = getattr(grant, "scope", None)
            resources = tuple(getattr(scope, "resources", ()) or ())
            if not any(origin_matches(r, norm) for r in resources):
                raise DomAdapterError("GRANT_BINDING_MISMATCH", "Grant does not cover this origin")
            ctx = getattr(grant, "context", None)
            if ctx is not None and getattr(ctx, "task_id", "") and str(ctx.task_id) != self.task_id:
                raise DomAdapterError("GRANT_BINDING_MISMATCH", "Grant task_id mismatch")
        if self.authorization is not None:
            for attr, expected in (("task_id", self.task_id), ("grant_id", self.grant_id)):
                actual = getattr(self.authorization, attr, None)
                if actual and str(actual) != expected:
                    raise DomAdapterError("GRANT_BINDING_MISMATCH", f"Authorization {attr} mismatch")
            origins = getattr(self.authorization, "allowed_origins", None) or getattr(
                self.authorization, "origins", None)
            if origins and not any(origin_matches(str(o), norm) for o in origins):
                raise DomAdapterError("ORIGIN_NOT_ALLOWED", "Authorization origin mismatch")
            bind = getattr(self.authorization, "bind_page", None)
            if callable(bind):
                try:
                    bound = bind(norm, str(url))
                except Exception as exc:
                    raise DomAdapterError("GRANT_BINDING_MISMATCH", f"bind_page rejected: {exc}") from exc
                if not bound:
                    raise DomAdapterError("GRANT_BINDING_MISMATCH", "bind_page denied")
                if isinstance(bound, dict):
                    for attr, expected in (("task_id", self.task_id), ("grant_id", self.grant_id)):
                        if bound.get(attr) and str(bound[attr]) != expected:
                            raise DomAdapterError("GRANT_BINDING_MISMATCH",
                                                  f"bind_page returned mismatched {attr}")
                    if bound.get("origin") and _origin_of(str(bound["origin"])) != norm:
                        raise DomAdapterError("ORIGIN_NOT_ALLOWED", "bind_page returned mismatched origin")
            is_authorized = getattr(self.authorization, "is_authorized", None)
            if callable(is_authorized):
                window = getattr(self.authorization, "window", None) or {}
                try:
                    if not is_authorized(window):
                        raise DomAdapterError("AUTHORIZATION_REVOKED", "Authorization revoked",
                                              unknown=True)
                except DomAdapterError:
                    raise
                except Exception as exc:
                    raise DomAdapterError("AUTHORIZATION_REVOKED", str(exc), unknown=True) from exc
        self._bound_origin = norm
        self._bound_url = str(url)

    def rebind(self, *, origin: Optional[str] = None, url: Optional[str] = None) -> dict:
        """Verify and update origin/url binding after an authorized navigation."""
        current = self._current_page_url()
        target_url = str(url if url is not None else current)
        norm = self._verify_origin(origin or _origin_of(target_url))
        self._verify_binding(norm, target_url)
        self._bound_origin = norm
        self._bound_url = target_url
        return {"connected": True, "origin": norm, "url": target_url}

    def _check_session(self) -> Optional[tuple[str, str, str]]:
        """Return ``(status, error_code, message)`` when the session is not usable."""
        if not self._connected:
            return ("UNKNOWN", "CDP_DISCONNECTED", "CDP session is not connected")
        try:
            url = self._current_page_url()
        except Exception as exc:
            return ("UNKNOWN", "CDP_DISCONNECTED", str(exc))
        if not url:
            return ("UNKNOWN", "CDP_DISCONNECTED", "CDP returned no page URL")
        if _origin_of(url) != self._bound_origin or str(url) != self._bound_url:
            return ("STALE_OBSERVATION", "NAVIGATION_CHANGED",
                    "Page navigated away from the bound origin/url")
        if self.grant_service is not None:
            grant = self.grant_service.get(self.grant_id)
            if grant is None or not getattr(grant, "active", False):
                return ("UNKNOWN", "GRANT_REVOKED", "Bound grant is no longer active")
        is_authorized = getattr(self.authorization, "is_authorized", None)
        if callable(is_authorized):
            window = getattr(self.authorization, "window", None) or {}
            try:
                if not is_authorized(window):
                    return ("UNKNOWN", "AUTHORIZATION_REVOKED", "Authorization was revoked")
            except Exception as exc:
                return ("UNKNOWN", "AUTHORIZATION_REVOKED", str(exc))
        return None

    def _failure(self, status: str, code: str, message: str) -> dict:
        result = {
            "status": status,
            "error_code": code,
            "unknown": status == "UNKNOWN",
            "error": str(message),
            "timings_ns": self.snapshot_timings(),
        }
        self.last_status, self.last_error_code, self.last_error = status, code, result
        return result

    def _current_page_url(self) -> str:
        raise NotImplementedError

    def _read_candidates(self) -> list[dict]:
        raise NotImplementedError

    def _read_dom_state(self, selector: str) -> dict:
        raise NotImplementedError

    def _dispatch_locator(self, action: str, selector: str, args: dict) -> None:
        raise NotImplementedError

    def query_candidates(self) -> list[dict]:
        start = self.clock()
        try:
            problem = self._check_session()
            if problem:
                self._failure(*problem)
                return []
            raw = self._read_candidates()
            if not isinstance(raw, list):
                self._failure("UNKNOWN", "CDP_DISCONNECTED", "Invalid DOM candidate payload")
                return []
            self._candidates = [_sanitize_candidate(c) for c in raw if isinstance(c, dict)]
            self._query_revision += 1
            self.last_status, self.last_error_code, self.last_error = "VERIFIED", "", {}
            return [dict(c) for c in self._candidates]
        except DomAdapterError as exc:
            self._failure(exc.status, exc.code, str(exc))
            return []
        except Exception as exc:
            self._failure("UNKNOWN", "CDP_DISCONNECTED", str(exc))
            return []
        finally:
            self.timings_ns["dom_query"] = self.clock() - start

    def _selector_for_target(self, target: dict) -> str:
        selector = str(target.get("selector") or "")
        if selector:
            return selector
        target_id = str(target.get("id") or "")
        if target_id:
            for cand in self._candidates:
                if cand["id"] == target_id:
                    return cand["selector"]
        return ""

    def execute(self, action: Any, target: Optional[dict] = None, args: Optional[dict] = None) -> dict:
        start = self.clock()
        if isinstance(action, dict):
            target = dict(action.get("target") or {}) if target is None else target
            args = dict(action.get("args") or {}) if args is None else args
            action_name = str(action.get("action") or "")
        else:
            action_name = str(action or "")
        target = dict(target or {})
        args = dict(args or {})
        try:
            problem = self._check_session()
            if problem:
                return self._failure(*problem)
            if action_name not in SUPPORTED_ACTIONS:
                return self._failure("NOT_EXECUTED", "UNSUPPORTED_ACTION",
                                     f"Unsupported DOM action: {action_name}")
            selector = self._selector_for_target(target)
            if action_name in ("fill", "set_value", "click") and not selector:
                return self._failure("NOT_EXECUTED", "INVALID_TARGET",
                                     "A resolved DOM selector is required")
            self._dispatch_locator(action_name, selector, args)
            after = self._check_session()
            if after:
                return self._failure(*after)
            # Dispatch alone is not a success label; verify() must confirm real DOM state.
            return {
                "status": "UNKNOWN",
                "dispatch_status": "DISPATCHED",
                "dispatched": True,
                "unknown": True,
                "action": action_name,
                "selector": selector,
                "error_code": "",
                "error": "",
                "timings_ns": self.snapshot_timings(),
            }
        except DomAdapterError as exc:
            return self._failure(exc.status, exc.code, str(exc))
        except Exception as exc:
            return self._failure("UNKNOWN", "CDP_DISCONNECTED", str(exc))
        finally:
            self.timings_ns["dispatch"] = self.clock() - start

    def verify(self, expectation: Optional[dict]) -> dict:
        start = self.clock()
        expectation = dict(expectation or {})
        try:
            problem = self._check_session()
            if problem:
                return self._failure(*problem)
            selector = expectation.get("selector") or ""
            if not selector and expectation.get("element_id"):
                selector = self._selector_for_target({"id": str(expectation["element_id"])})
            state = self._read_dom_state(str(selector))
            if not isinstance(state, dict) or _origin_of(state.get("url")) != self._bound_origin:
                return self._failure("STALE_OBSERVATION", "NAVIGATION_CHANGED",
                                     "DOM state belongs to a different page")
            evidence: dict[str, Any] = {}
            checks: list[bool] = []

            def compare(key: str, actual: Any, expected: Any, contains: bool = False) -> None:
                if expected is None:
                    return
                actual_text = "" if actual is None else str(actual)
                if contains:
                    checks.append(str(expected) in actual_text)
                else:
                    checks.append(actual_text == str(expected))
                evidence[key + "_matched"] = checks[-1]

            compare("url", state.get("url"), expectation.get("url"))
            if "url_contains" in expectation:
                compare("url_contains", state.get("url"), expectation.get("url_contains"), contains=True)
            compare("title", state.get("title"), expectation.get("title"))
            if "title_contains" in expectation:
                compare("title_contains", state.get("title"), expectation.get("title_contains"), contains=True)
            if "text" in expectation:
                compare("text", state.get("text"), expectation["text"])
            if "text_contains" in expectation:
                compare("text_contains", state.get("text"), expectation["text_contains"], contains=True)
            if "text_not_contains" in expectation:
                checks.append(str(expectation["text_not_contains"]) not in str(state.get("text") or ""))
                evidence["text_not_contains_matched"] = checks[-1]

            element = state.get("element") or {}
            if isinstance(element, dict) and selector:
                for key in ("value", "value_matches", "text", "text_contains"):
                    if key in expectation:
                        actual = element.get("value" if key.startswith("value") else "text")
                        compare(key, "" if element.get("sensitive") else actual,
                                expectation[key], contains=key in ("value_matches", "text_contains"))
                for key in ("visible", "enabled", "checked"):
                    if key in expectation:
                        checks.append(bool(element.get(key)) == bool(expectation[key]))
                        evidence[key + "_matched"] = checks[-1]
                if "count" in expectation:
                    checks.append(int(element.get("count") or 0) == int(expectation["count"]))
                    evidence["count_matched"] = checks[-1]
            elif "count" in expectation:
                checks.append(0 == int(expectation["count"]))
                evidence["count_matched"] = checks[-1]

            if not checks:
                return self._failure("UNKNOWN", "EMPTY_EXPECTATION",
                                     "No verifiable DOM expectation was supplied")
            verified = all(checks)
            evidence["checks"] = len(checks)
            evidence["text_chars"] = len(str(state.get("text") or ""))
            return {
                "status": "VERIFIED" if verified else "FAILED",
                "verified": verified,
                "unknown": False,
                "dispatch_status": "VERIFIED" if verified else "FAILED",
                "error_code": "" if verified else "VERIFICATION_FAILED",
                "error": "" if verified else "DOM expectation did not match",
                "evidence": evidence,
                "timings_ns": self.snapshot_timings(),
            }
        except DomAdapterError as exc:
            return self._failure(exc.status, exc.code, str(exc))
        except Exception as exc:
            return self._failure("UNKNOWN", "CDP_DISCONNECTED", str(exc))
        finally:
            self.timings_ns["verify"] = self.clock() - start

    def close(self) -> None:
        self._connected = False


class DomAdapter(_BaseDomAdapter):
    """Real CDP adapter; attaches to an already-running experiment Chrome."""

    def __init__(self, *, cdp_endpoint: str, task_id: str, grant_id: str,
                 playwright_factory: Any = None, **kwargs) -> None:
        super().__init__(cdp_endpoint=cdp_endpoint, task_id=task_id, grant_id=grant_id, **kwargs)
        self._playwright_factory = playwright_factory
        self._pw = None
        self._pw_started = False
        self._browser = None
        self._context = None
        self._page = None

    def connect(self) -> dict:
        """Attach over CDP and verify origin + task/grant binding."""
        if not self.cdp_endpoint:
            raise DomAdapterError("INVALID_CDP_ENDPOINT", "A CDP endpoint is required")
        factory = self._playwright_factory
        if factory is None:
            from playwright.sync_api import sync_playwright
            factory = sync_playwright
        self._pw = factory()
        if hasattr(self._pw, "start") and not hasattr(self._pw, "chromium"):
            self._pw = self._pw.start()
            self._pw_started = True
        else:
            self._pw_started = False
        try:
            self._browser = self._pw.chromium.connect_over_cdp(self.cdp_endpoint)
            self._context = self._browser.contexts[0]
            self._page = self._context.pages[0]
            url = self._current_page_url()
            origin = _origin_of(url)
            self._verify_binding(origin, url)
            self._connected = True
            return {"connected": True, "origin": self._bound_origin, "url": self._bound_url}
        except DomAdapterError:
            self.close()
            raise
        except Exception as exc:
            self.close()
            raise DomAdapterError("CDP_DISCONNECTED", f"CDP connect failed: {exc}",
                                  unknown=True) from exc

    def _current_page_url(self) -> str:
        if self._page is None or self._browser is None or not self._browser.is_connected():
            raise DomAdapterError("CDP_DISCONNECTED", "CDP disconnected", unknown=True)
        return str(self._page.url)

    def _read_candidates(self) -> list[dict]:
        return list(self._page.evaluate(_DOM_CANDIDATES_JS))

    def _read_dom_state(self, selector: str) -> dict:
        return dict(self._page.evaluate(_DOM_STATE_JS, selector or None))

    def _dispatch_locator(self, action: str, selector: str, args: dict) -> None:
        locator = self._page.locator(selector)
        if action == "click":
            locator.click()
        elif action in ("fill", "set_value"):
            value = args.get("value", args.get("text", ""))
            locator.fill(str(value))
        elif action == "scroll":
            if selector:
                locator.scroll_into_view_if_needed()
            else:
                dx, dy = int(args.get("dx", 0)), int(args.get("dy", 0))
                self._page.mouse.wheel(dx, dy)

    def close(self) -> None:
        super().close()
        try:
            if self._browser is not None:
                self._browser.close()
        except Exception:
            pass
        finally:
            if getattr(self, "_pw_started", False) and self._pw is not None:
                try:
                    self._pw.stop()
                except Exception:
                    pass
            self._pw_started = False
            self._browser, self._context, self._page, self._pw = None, None, None, None


class FakeDomAdapter(_BaseDomAdapter):
    """Headless in-memory DOM adapter with identical validation semantics."""

    def __init__(
        self,
        *,
        cdp_endpoint: str = "http://127.0.0.1:9222",
        task_id: str = "task-1",
        grant_id: str = "grant-1",
        url: str = "http://127.0.0.1:8765/fixture",
        candidates: Iterable[dict] = (),
        state: Optional[dict] = None,
        disconnect: bool = False,
        **kwargs,
    ) -> None:
        super().__init__(cdp_endpoint=cdp_endpoint, task_id=task_id, grant_id=grant_id, **kwargs)
        self._url = str(url)
        self._candidates_source = [dict(c) for c in candidates]
        self._state = dict(state or {})
        self._state.setdefault("url", self._url)
        self._state.setdefault("title", "fixture")
        self._state.setdefault("text", "")
        self._state.setdefault("elements", {})
        self.disconnect = bool(disconnect)
        self.dispatched: list[tuple[str, str, dict]] = []

    @property
    def state(self) -> dict:
        return self._state

    def connect(self) -> dict:
        origin = _origin_of(self._url)
        self._verify_binding(origin, self._url)
        self._connected = True
        return {"connected": True, "origin": self._bound_origin, "url": self._bound_url}

    def navigate(self, url: str) -> None:
        self._url = str(url)
        self._state["url"] = self._url

    def _current_page_url(self) -> str:
        if self.disconnect:
            raise DomAdapterError("CDP_DISCONNECTED", "CDP disconnected", unknown=True)
        return self._url

    def _read_candidates(self) -> list[dict]:
        return [dict(c) for c in self._candidates_source]

    def _read_dom_state(self, selector: str) -> dict:
        element = self._state["elements"].get(selector) if selector else None
        return {
            "url": self._url,
            "title": self._state.get("title", ""),
            "text": self._state.get("text", ""),
            "element": dict(element) if isinstance(element, dict) else None,
        }

    def _dispatch_locator(self, action: str, selector: str, args: dict) -> None:
        self.dispatched.append((action, selector, dict(args)))
        if action in ("fill", "set_value") and selector:
            element = self._state["elements"].setdefault(selector, {})
            element["value"] = str(args.get("value", args.get("text", "")))
            element["count"] = max(1, int(element.get("count", 1)))
