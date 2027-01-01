"""Shared CUA Service facade used by native and DSH host adapters (P0 / T1–T5).

Neither host implements routing, observation, dispatch, permission, recovery,
Teach or skill execution. Both translate their host-specific requests into
``SharedCuaService`` calls and receive the same ``UnifiedReceipt`` structure.

The Core is Qt-free and DSH-free: UI, model calls and platform providers are
injected by the host.

1.5.4 lifecycle guarantees:
  * every task scope owns its own ``HostAuthorization`` view, token, cancel
    binding and native observation; no scope reads another scope's state;
  * cancelling one task never disables other tasks;
  * ``release_scope`` drops only resources owned by that exact scope;
  * dispatched-but-unverified actions stay ``DISPATCHED_UNKNOWN`` and are
    never replayed, while verified/undispatched receipts are closed.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from typing import Any, Callable, Optional

from rivulet.integrations.cua_schema import OBSERVATION_TTL_S
from rivulet.vision.background_win32 import BackgroundError
from rivulet.integrations.hybrid.authorization import (
    CORE_VERSION, HostAuthorization, controlled_state_dir, normalize_origin,
)
from rivulet.integrations.hybrid.browser import BrowserAdapter
from rivulet.integrations.hybrid.browser_session import BrowserSessionManager
from rivulet.integrations.hybrid.contracts import (
    HostScope, ObservationRequest, UnifiedReceipt, CoreError, _strip_secrets,
)
from rivulet.integrations.hybrid.observation import ObservationService
from rivulet.integrations.hybrid.recovery import (
    RecoveryController, TrustedVerifierRegistry, file_state_verifier,
    window_dismissed_verifier,
)
from rivulet.integrations.hybrid.router import CapabilityRouter
from rivulet.integrations.hybrid.skills import SkillExecutor, SkillRegistry
from rivulet.integrations.hybrid.teach import TeachService

__all__ = ["SharedCuaService", "CORE_VERSION"]

SEMANTIC_ACTIONS = frozenset(("invoke", "set_value", "expand", "toggle", "select"))
VISUAL_ACTIONS = frozenset(("click", "right_click", "double_click", "move", "drag", "scroll"))
_HISTORY_LIMIT = 200
_TOKEN_HISTORY_LIMIT = 64


class _ScopedAuthorizationHook:
    """Router hook that always resolves the authorization of the active scope.

    ``CapabilityRouter`` stores one authorization reference, but concurrent
    native tasks each have an independent ``HostScope``. The service sets the
    active scope per call in thread-local storage; this proxy forwards every
    hook to that scope's own ``HostAuthorization`` instead of a shared mutable
    ``scope`` attribute.
    """

    def __init__(self, service: "SharedCuaService"):
        self._service = service

    def _target(self) -> HostAuthorization:
        auth = getattr(self._service._local, "authorization", None)
        return auth if auth is not None else self._service.authorization

    def is_authorized(self, window: dict) -> bool:
        return self._target().is_authorized(window)

    def bind_page(self, origin: Any, url: Any):
        return self._target().bind_page(origin, url)

    def require_cross_app(self) -> bool:
        return self._target().require_cross_app()

    def authorize_cross_app(self) -> bool:
        return self._target().require_cross_app()


class SharedCuaService:
    """Single implementation of the shared CUA capabilities."""

    def __init__(self, *, provider: Any = None,
                 authorization: Optional[HostAuthorization] = None,
                 router: Optional[CapabilityRouter] = None,
                 observation: Optional[ObservationService] = None,
                 recovery: Optional[RecoveryController] = None,
                 browser: Optional[BrowserAdapter] = None,
                 browser_manager: Optional[BrowserSessionManager] = None,
                 teach: Optional[TeachService] = None,
                 registry: Optional[SkillRegistry] = None,
                 lease: Any = None,
                 consent: Optional[Callable[[dict, str], bool]] = None,
                 state_dir: Optional[Any] = None,
                 clock: Callable[[], float] = time.time,
                 cancel: Optional[Callable[[], bool]] = None,
                 capabilities: Optional[dict[str, bool]] = None,
                 owns_provider: bool = False):
        self.state_dir = controlled_state_dir() if state_dir is None else state_dir
        self.clock = clock
        self._cancel_check = cancel or (lambda: False)
        self._global_cancelled = False
        self._scoped_cancel: dict[str, Callable[[], bool]] = {}
        self._cancelled_scopes: set[str] = set()
        self._local = threading.local()
        self._lock = threading.RLock()
        self.provider = provider
        self.lease = lease
        self._owns_provider = bool(owns_provider)
        self.consent = consent or (lambda _w, _p: False)
        self.capabilities = dict(capabilities or {
            "dom": browser is not None and browser.available,
            "uia": provider is not None,
            "region": provider is not None,
            "full": provider is not None,
        })
        self.authorization = authorization or HostAuthorization(
            HostScope(), state_dir=self.state_dir, consent=self.consent,
            lease=lease, clock=clock)
        self._authorizations: dict[str, HostAuthorization] = {
            self._scope_key(self.authorization.scope): self.authorization,
        }
        self.router = router or CapabilityRouter(
            capabilities=self.capabilities,
            authorization=_ScopedAuthorizationHook(self),
            cancel=self._active_cancelled)
        self.recovery = recovery or RecoveryController(
            state_dir=self.state_dir, clock=clock)
        self._register_default_verifiers()
        self.observation = observation or ObservationService(
            provider=provider, clock=clock, metrics_sink=self._record_metrics)
        self.browser_manager = browser_manager
        if browser is None:
            if self.browser_manager is None:
                self.browser_manager = BrowserSessionManager(
                    state_dir=self.state_dir, clock=clock)
            browser = BrowserAdapter(
                authorization=self.authorization,
                authorization_resolver=self.authorization_for,
                manager=self.browser_manager, clock=clock)
        else:
            if self.browser_manager is None:
                self.browser_manager = getattr(browser, "manager", None)
        self.browser = browser
        self.browser.authorization_resolver = self.authorization_for
        self.teach = teach or TeachService(
            base_dir=self.state_dir, consent=self.consent, clock=clock)
        self.registry = registry or SkillRegistry(base_dir=self.state_dir, clock=clock)
        self.executor = SkillExecutor(registry=self.registry,
                                      verifier=self._verifier, recovery=self.recovery)
        self._windows: dict[str, dict] = {}
        self._observations: dict[str, dict] = {}
        self._native_obs: dict[str, Any] = {}
        self._native_by_token: dict[str, Any] = {}
        self._action_baselines: dict[tuple[str, str], Any] = {}
        self._metrics: list[dict] = []

    # ── scope / authorization / cancellation plumbing ─────────────
    def _scope_key(self, scope: HostScope) -> str:
        return _strip_secrets(scope.key)

    def authorization_for(self, scope: HostScope) -> HostAuthorization:
        """Return the authorization view owned by exactly this scope."""
        key = self._scope_key(scope)
        with self._lock:
            auth = self._authorizations.get(key)
            if auth is None:
                base = self.authorization
                auth = HostAuthorization(
                    scope, state_dir=self.state_dir, consent=base.consent,
                    lease=base.lease, allowed_origins=base.allowed_origins,
                    core_version=base.core_version, clock=base.clock)
                self._authorizations[key] = auth
            return auth

    def bind_cancel(self, scope: HostScope, cancel: Optional[Callable[[], bool]]) -> None:
        """Bind a task-owned cancel signal (e.g. the chat run's cancel event)."""
        key = self._scope_key(scope)
        with self._lock:
            self._cancelled_scopes.discard(key)
            if cancel is None:
                self._scoped_cancel.pop(key, None)
            else:
                self._scoped_cancel[key] = cancel

    def _scope_cancelled(self, scope: HostScope) -> bool:
        key = self._scope_key(scope)
        if self._global_cancelled or key in self._cancelled_scopes:
            return True
        fn = self._scoped_cancel.get(key)
        try:
            return bool(fn and fn())
        except Exception:
            return False

    def _active_cancelled(self) -> bool:
        scope = getattr(self._local, "scope", None)
        if scope is not None:
            return self._scope_cancelled(scope)
        return self._cancel_check() or self._global_cancelled

    def _register_default_verifiers(self) -> None:
        registry = self.recovery.verifiers
        if "file_state" not in registry.names():
            registry.register("file_state", lambda _obs, exp, ctx: file_state_verifier(
                exp, base_dir=ctx.get("base_dir")))
        if "window_dismissed" not in registry.names():
            registry.register("window_dismissed", lambda _obs, exp, ctx:
                window_dismissed_verifier(exp, window_api=ctx.get("window_api"),
                                          hwnd=ctx.get("hwnd")))
        if "internal_observation" not in registry.names():
            registry.register("internal_observation", lambda obs, exp, _ctx:
                self._check_expectation(obs, exp) if obs is not None else None)

    def _record_metrics(self, metrics: Any) -> None:
        self._metrics.append(metrics.to_log_dict())
        self._metrics = self._metrics[-_HISTORY_LIMIT:]

    @property
    def metrics(self) -> list[dict]:
        return list(self._metrics)

    def _receipt(self, *, status: str = "NOT_EXECUTED", code: str = "OK",
                 error: str = "", route: str = "unsupported", reason: str = "",
                 reason_code: str = "OK", mode: str = "semantic",
                 capability: str = "unsupported", lifecycle: str = "UNDISPATCHED",
                 action: str = "", action_id: str = "", token: str = "",
                 frame: Optional[dict] = None, image: Optional[str] = None,
                 observation: Optional[dict] = None, details: Optional[dict] = None,
                 elapsed_ms: float = 0.0, metrics: Any = None) -> UnifiedReceipt:
        return UnifiedReceipt(
            status=status, code=code, error=error, route=route, reason=reason,
            reason_code=reason_code, mode=mode, capability=capability,
            lifecycle=lifecycle, action=action, action_id=action_id, token=token,
            frame=frame, image=image, observation=observation,
            details=details or {}, elapsed_ms=elapsed_ms, metrics=metrics)

    # ── native observation resolution for trusted verifiers ───────
    def _native_for(self, observation: Any, scope: Optional[HostScope] = None) -> Any:
        if observation is not None and not isinstance(observation, dict):
            return observation
        if scope is not None:
            native = self._native_obs.get(self._scope_key(scope))
            if native is not None:
                return native
        if isinstance(observation, dict):
            token = str(observation.get("token") or "")
            if token and token in self._native_by_token:
                return self._native_by_token[token]
        return None

    def _remember_native(self, scope: HostScope, token: str, native: Any) -> None:
        if native is None:
            return
        self._set_native_observation(scope, native)
        if token:
            self._native_by_token[token] = native
            while len(self._native_by_token) > _TOKEN_HISTORY_LIMIT:
                oldest = next(iter(self._native_by_token))
                self._native_by_token.pop(oldest, None)

    def _check_expectation(self, observation: Any, expectation: dict,
                           scope: Optional[HostScope] = None) -> Optional[bool]:
        if not isinstance(expectation, dict) or not expectation:
            return None
        if "file_state" in expectation or expectation.get("verifier") == "file_state":
            return file_state_verifier(expectation.get("file_state", expectation),
                                       base_dir=self.state_dir)
        native = self._native_for(observation, scope)
        if "window_dismissed" in expectation or expectation.get("kind") == "window_dismissed":
            api = getattr(self.provider, "api", None)
            window = None
            if isinstance(observation, dict):
                window = observation.get("window")
            elif native is not None:
                window = getattr(native, "window", None)
            hwnd = (window or {}).get("hwnd") if isinstance(window, dict) else None
            return window_dismissed_verifier(expectation, window_api=api, hwnd=hwnd)
        if self.provider is not None and native is not None and hasattr(
                self.provider, "check_expectation"):
            cancel = (lambda: self._scope_cancelled(scope)) if scope is not None else None
            try:
                return self.provider.check_expectation(native, expectation, cancelled=cancel)
            except Exception:
                return None
        return None

    def _verifier(self, expectation: dict, result: dict) -> Optional[bool]:
        observation = result.get("observation")
        native = self._native_for(observation)
        ctx = dict(result)
        ctx.setdefault("base_dir", str(self.state_dir))
        if isinstance(expectation, dict) and expectation.get("verifier"):
            fn = self.recovery.verifiers.get(str(expectation["verifier"]))
            if fn is not None:
                return fn(native if native is not None else observation, expectation, ctx)
        return self._check_expectation(observation, expectation)

    # ── routing ────────────────────────────────────────────────────
    def _fresh_window(self, scope: HostScope) -> dict:
        window = self._windows.get(self._scope_key(scope))
        if not window:
            raise CoreError("NO_DESKTOP",
                            "Select an authorized window before observing or acting",
                            status="NOT_EXECUTED")
        return window

    def _structured_view(self, payload: dict) -> dict:
        """Build a pure routing view from an actual observation (no model confidence)."""
        return {
            "window": payload.get("window") or {},
            "revision": int(payload.get("revision") or getattr(
                getattr(self.router, "_router", None), "_last_revision", 0) or 0) + 1,
            "token": payload.get("token") or "",
            "dom_candidates": payload.get("dom_candidates") or [],
            "uia_candidates": payload.get("uia_candidates") or payload.get("ui_elements") or [],
            "uia_available": bool(payload.get("uia_available")),
            "uia_complete": bool(payload.get("uia_complete")),
            "ambiguous": bool(payload.get("ambiguous")),
            "visual_available": self.capabilities.get("region", False) or self.capabilities.get("full", False),
            "origin": payload.get("origin"), "url": payload.get("url"),
            "page": payload.get("page") or {},
        }

    def _decide(self, scope: HostScope, window: dict, *, target: Optional[dict] = None,
                action: Optional[dict] = None, roi: Optional[dict] = None,
                origin: str = "", url: str = "", strategy: str = "A") -> Any:
        auth = self.authorization_for(scope)
        self._local.scope = scope
        self._local.authorization = auth
        if not auth.is_authorized(window):
            return self.router.decide(
                {"window": window}, target=target, action=action, roi=roi,
                origin=origin, url=url, strategy=strategy)
        stored = self._observations.get(self._scope_key(scope), {})
        view = self._structured_view({
            "window": window,
            "dom_candidates": stored.get("dom_candidates", []),
            "uia_candidates": stored.get("uia_candidates", stored.get("ui_elements", [])),
            "uia_available": bool(stored.get("uia_available", False)),
            "uia_complete": bool(stored.get("uia_complete", False)),
            "origin": origin, "url": url,
        })
        return self.router.decide(
            view, target=target, action=action, roi=roi,
            origin=origin, url=url, strategy=strategy,
            fresh_observation=True)

    # ── desktop capabilities ───────────────────────────────────────
    def _visual_capture(self, scope: HostScope, window: dict, capture):
        """Retry only the incomplete-mask case with a separate scoped grant.

        The shared CUA preference or a scoped consent can authorize a partially
        masked screenshot. Known sensitive controls remain masked.
        """
        auth = getattr(self, "_authorizations", {}).get(self._scope_key(scope))
        if auth is not None and auth.has_partial_visual_capture(window):
            return capture(True)
        try:
            return capture(False)
        except BackgroundError as exc:
            if exc.code != "SENSITIVE_MASK_INCOMPLETE":
                raise
        if self._scope_cancelled(scope):
            raise CoreError("CANCELLED", "Cancelled")
        auth = self.authorization_for(scope)
        if not auth.authorize_partial_visual_capture(window):
            raise CoreError("BLOCKED_POLICY",
                            "Partial screenshot sharing was not authorized. Select a different window or stop.",
                            status="BLOCKED")
        if self._scope_cancelled(scope):
            raise CoreError("CANCELLED", "Cancelled")
        return capture(True)

    def preview_window(self, scope: HostScope) -> str:
        """Read an authorized window for an opt-in local UI preview.

        This does not publish an observation or replace the action token.
        """
        import base64
        if self._scope_cancelled(scope) or self.provider is None:
            return ""
        window = self._fresh_window(scope)
        if not self.authorization_for(scope).is_authorized(window):
            return ""
        observed = self.provider.observe(
            # The user explicitly enables this local-only preview. It is never
            # returned as a model observation or stored in the activity history.
            window, max_edge=800, quality=65, include_uia=False, mode="full",
            region=None, allow_unmasked=True, cancelled=lambda: self._scope_cancelled(scope))
        frame = getattr(observed, "frame", None)
        return base64.b64encode(frame.jpeg).decode("ascii") if frame else ""

    def select(self, scope: HostScope, hwnd: Any, *, activate: bool = False) -> UnifiedReceipt:
        started = time.monotonic()
        if self._scope_cancelled(scope):
            return self._receipt(status="CANCELLED", code="CANCELLED", reason_code="CANCELLED")
        if self.provider is None:
            return self._receipt(status="UNSUPPORTED", code="CAPABILITY_UNAVAILABLE",
                                 reason_code="CAPABILITY_UNAVAILABLE")
        try:
            window = self.provider.select_window(hwnd)
            grant = self.authorization_for(scope).authorize_window(window, "control")
            key = self._scope_key(scope)
            previous_window = self._windows.get(key)
            self._windows[key] = window
            if previous_window and self._identity(previous_window) != self._identity(window):
                self._stop_unused_visual_watch(previous_window)
            self._observations.pop(key, None)
            self._native_obs.pop(key, None)
            if activate and not self.provider.api.activate(window):
                return self._receipt(status="BLOCKED", code="STALE_OBSERVATION",
                                     reason_code="STALE_OBSERVATION",
                                     error="Window selected and authorized, but Windows did not activate it",
                                     observation={"window": window, "authorized": True, "activated": False,
                                                  "scope": grant["scope"]})
            return self._receipt(
                status="VERIFIED", route="uia", capability="uia",
                reason_code="OK", mode="semantic",
                observation={"window": window, "authorized": True,
                             "scope": grant["scope"]},
                elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))
        except PermissionError as exc:
            return self._receipt(status="BLOCKED", code="FOREGROUND_AUTHORIZATION_REQUIRED",
                                 reason=str(exc), reason_code="FOREGROUND_AUTHORIZATION_REQUIRED",
                                 elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))
        except Exception as exc:
            return self._receipt(status="FAILED", code="INVALID_PARAMETERS", error=str(exc),
                                 elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))

    def observe(self, scope: HostScope, request: Optional[ObservationRequest] = None,
                *, target: Optional[dict] = None, action: Optional[dict] = None,
                roi: Optional[dict] = None, strategy: str = "A") -> UnifiedReceipt:
        started = time.monotonic()
        request = request or ObservationRequest()
        try:
            if self._scope_cancelled(scope):
                return self._receipt(status="CANCELLED", code="CANCELLED",
                                     reason_code="CANCELLED")
            window = self._fresh_window(scope)
            decision = self._decide(scope, window, target=target, action=action,
                                    roi=roi, strategy="V" if request.requires_image else strategy)
            if decision.unsupported:
                return self._receipt(status="UNSUPPORTED", code=decision.error_code or "UNSUPPORTED_ROUTE",
                                     reason=decision.reason, reason_code=decision.reason_code,
                                     route="unsupported",
                                     elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))
            if request.mode == "semantic" and request.requires_image:
                request = ObservationRequest(
                    mode="region" if request.region else "full",
                    include_image=request.include_image,
                    screenshot=request.screenshot,
                    visual_localization=request.visual_localization,
                    region=request.region, purpose=request.purpose)
            key = self._scope_key(scope)
            payload = self._visual_capture(scope, window, lambda partial: self.observation.observe(
                scope, window, request, route=decision.route,
                reason_code=decision.reason_code, allow_partial_mask=partial,
                cancelled=lambda: self._scope_cancelled(scope),
                native_sink=lambda obs: self._remember_native(scope, "", obs)))
            if isinstance(target, dict) and target:
                fields = {"element_id": "id", "id": "id", "automation_id": "automation_id",
                          "name": "name", "role": "role", "control_type": "role"}
                criteria = [(fields[k], v) for k, v in target.items() if k in fields and v]
                if criteria:
                    matches = [dict(e) for e in payload.get("uia_candidates", [])
                               if not (e.get("sensitive") or e.get("is_password") or e.get("restricted"))
                               and all(e.get(k) == v for k, v in criteria)]
                    seen = {e.get("id") for e in matches}
                    remainder = [e for e in payload.get("ui_elements", []) if e.get("id") not in seen]
                    payload["ui_elements"] = (matches + remainder)[:self.observation.max_elements]
            self._observations[key] = payload
            self._remember_native(scope, str(payload.get("token") or ""),
                                  self._native_obs.get(key))
            return self._receipt(
                status="VERIFIED", route=decision.route, reason=decision.reason,
                reason_code=decision.reason_code, mode=payload["mode"],
                capability=decision.capability, token=payload["token"],
                frame=payload.get("frame"), image=payload.get("image"),
                observation={k: v for k, v in payload.items() if k != "image"},
                elapsed_ms=round((time.monotonic() - started) * 1000.0, 3),
                metrics=self._metrics[-1] if self._metrics else None)
        except CoreError as exc:
            status = exc.status if exc.status in ("BLOCKED", "CANCELLED") else "NOT_EXECUTED"
            return self._receipt(status=status, code=exc.code, error=exc.message,
                                 reason_code=exc.code,
                                 elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))
        except BackgroundError as exc:
            code = exc.code if exc.code in ("TIMEOUT", "CANCELLED", "STALE_OBSERVATION",
                                            "BLOCKED_POLICY", "NO_DESKTOP",
                                            "INVALID_PARAMETERS") else "WORKER_ERROR"
            if exc.code == "SENSITIVE_MASK_INCOMPLETE":
                code = "CAPABILITY_UNAVAILABLE"
            return self._receipt(status="CANCELLED" if code == "CANCELLED" else "FAILED",
                                 code=code, error=str(exc),
                                 reason_code="CANCELLED" if code == "CANCELLED" else "CAPABILITY_UNAVAILABLE",
                                 details={"stage": "window_observation", "backend_code": exc.code,
                                          "dispatched": exc.dispatched},
                                 elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))
        except Exception as exc:
            return self._receipt(status="FAILED", code="WORKER_ERROR", error=str(exc),
                                 reason_code="CAPABILITY_UNAVAILABLE",
                                 elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))

    def find(self, scope: HostScope, semantic_target: dict) -> UnifiedReceipt:
        obs = self.observe(scope, ObservationRequest(), target=semantic_target)
        if obs.status != "VERIFIED":
            return obs
        elements = (obs.observation or {}).get("ui_elements") or []
        keys = {"element_id": ("id",), "id": ("id",), "automation_id": ("automation_id",),
                "name": ("name",), "control_type": ("control_type", "role"), "role": ("role",)}
        criteria = [(names, str(semantic_target[key])) for key, names in keys.items()
                    if semantic_target.get(key)]
        matches = [dict(e) for e in elements if not (e.get("sensitive") or e.get("is_password")
                                                     or e.get("restricted"))
                   and criteria and all(any(str(e.get(n) or "") == v for n in names)
                                        for names, v in criteria)]
        complete = (obs.observation or {}).get("uia_complete", False)
        # A previously observed runtime ID identifies one element directly.
        # Name/role searches still require a complete tree to claim uniqueness.
        exact_id = bool(semantic_target.get("element_id") or semantic_target.get("id"))
        if not complete and not (exact_id and len(matches) == 1):
            return self._receipt(
                status="UNKNOWN", code="STALE_OBSERVATION", route=obs.route,
                reason="The accessibility tree is incomplete; target uniqueness is unknown.",
                reason_code="UIA_INCOMPLETE", mode=obs.mode,
                capability=obs.capability, token=obs.token, frame=obs.frame,
                observation={"ui_elements": matches},
                details={"matches": None, "observed_matches": len(matches), "ambiguous": True},
                elapsed_ms=obs.elapsed_ms)
        unique = len(matches) == 1
        return self._receipt(
            status="VERIFIED" if unique else "UNKNOWN",
            code="OK" if unique else "STALE_OBSERVATION",
            route=obs.route, reason=obs.reason,
            reason_code="UNIQUE_STRUCTURED_TARGET" if unique else "STRUCTURED_AMBIGUOUS_LOCAL_VISION",
            mode=obs.mode, capability=obs.capability, token=obs.token,
            frame=obs.frame, observation={"ui_elements": matches},
            details={"matches": len(matches), "ambiguous": len(matches) > 1},
            elapsed_ms=obs.elapsed_ms)

    def _identity(self, window: dict) -> list[Any]:
        return [window.get(k) for k in ("hwnd", "pid", "process_started", "exe")]

    def _token_valid(self, scope: HostScope, token: str, window: dict) -> tuple[bool, str]:
        payload = self._observations.get(self._scope_key(scope))
        if not payload or not token or token != payload.get("token"):
            return False, "STALE_OBSERVATION"
        ttl = float(getattr(self.observation, "token_ttl_s", OBSERVATION_TTL_S))
        if self.clock() - float(payload.get("ts") or 0) > ttl:
            return False, "STALE_OBSERVATION"
        if self._identity(window) != self._identity(payload.get("window") or {}):
            return False, "WINDOW_CHANGED"
        return True, "OK"

    def latest_visual_token(self, scope: HostScope) -> str:
        """Resolve only the latest image-bearing observation for native input."""
        payload = self._observations.get(self._scope_key(scope)) or {}
        if payload.get("mode") not in ("full", "region") or not payload.get("image"):
            return ""
        return str(payload.get("token") or "")

    def action(self, scope: HostScope, params: dict) -> UnifiedReceipt:
        started = time.monotonic()
        params = dict(params or {})
        action = str(params.get("action") or "")
        action_id = str(params.get("action_id") or uuid.uuid4().hex)
        try:
            if self._scope_cancelled(scope):
                return self._receipt(status="CANCELLED", code="CANCELLED",
                                     reason_code="CANCELLED", action=action,
                                     action_id=action_id)
            window = self._fresh_window(scope)
            identity = self._identity(window)
            unresolved = self.recovery.unresolved(scope, identity)
            if unresolved:
                return self._receipt(
                    status="BLOCKED", code="UNKNOWN_REQUIRES_VERIFICATION",
                    error="Verify the previous uncertain action before sending input",
                    reason_code="UNKNOWN_REQUIRES_VERIFICATION",
                    lifecycle="DISPATCHED_UNKNOWN", action=action,
                    action_id=unresolved[0].action_id)
            token = str(params.get("observation_token") or params.get("frame_id") or "")
            if not token and params.get("element_id") and action in SEMANTIC_ACTIONS | {"click", "type", "key"}:
                # IDs are revalidated against the latest native snapshot before
                # dispatch. Do not require the model to copy opaque tokens.
                token = str((self._observations.get(self._scope_key(scope)) or {}).get("token") or "")
            ok, token_reason = self._token_valid(scope, token, window)
            if not ok:
                return self._receipt(status="NOT_EXECUTED", code=token_reason,
                                     reason_code=token_reason, action=action,
                                     action_id=action_id)
            payload = self._observations[self._scope_key(scope)]
            # A click on an observed element has a concrete focus postcondition.
            # Keep it with the receipt so a later verifier cannot substitute an
            # unrelated, already-existing window title.
            expectation = params.get("expectation")
            if not expectation and action == "type" and params.get("foreground") is True and params.get("element_id"):
                if isinstance(params.get("value"), str) and params.get("replace") is True:
                    expectation = {"element_id": params["element_id"], "value_matches": params["value"]}
                    params["expectation"] = expectation
            if not expectation and action == "click" and params.get("element_id"):
                elements = payload.get("ui_elements") or []
                target_element = next((e for e in elements if e.get("id") == params["element_id"]), None)
                if target_element and target_element.get("focused") is False:
                    expectation = {"element_id": params["element_id"], "property": "focused", "equals": True}
                    params["expectation"] = expectation
            if not expectation and action == "click" and not params.get("element_id"):
                # Bind an internal focus check when the clicked pixel belongs
                # unambiguously to an editable control. The model still uses
                # image coordinates and never needs to copy a UIA identifier.
                native = self._native_observation(scope)
                if native is not None and getattr(native, "frame", None) is not None:
                    try:
                        from rivulet.vision.background import map_frame_to_window_point
                        x, y = map_frame_to_window_point(native, params.get("x"), params.get("y"))
                        candidates = [
                            e for e in native.elements
                            if str(e.get("role") or "").casefold() in ("edit", "combobox")
                            and not (e.get("sensitive") or e.get("restricted") or e.get("is_password"))
                            and e.get("enabled") and e.get("focused") is False
                            and e.get("bounds", {}).get("left", 0) <= x < e.get("bounds", {}).get("right", 0)
                            and e.get("bounds", {}).get("top", 0) <= y < e.get("bounds", {}).get("bottom", 0)
                            and e.get("id")
                        ]
                        if len(candidates) == 1:
                            expectation = {"element_id": candidates[0]["id"],
                                           "property": "focused", "equals": True}
                            params["expectation"] = expectation
                    except (BackgroundError, AttributeError, TypeError, ValueError):
                        pass
            baseline = self._check_expectation(self._native_observation(scope), expectation, scope=scope) if expectation else None
            # A condition already true before dispatch cannot prove the action.
            bound_expectation = expectation if expectation and baseline is False else None
            if not bound_expectation:
                params.pop("expectation", None)
            frame = payload.get("frame") or {}
            mode = str(payload.get("mode") or "semantic")
            target = params.get("semantic_target") or params.get("target") or {}
            decision = self._decide(scope, window, target=target if isinstance(target, dict) else {},
                                    action={"action": action}, roi=params.get("region"),
                                    strategy="V" if params.get("foreground") is True
                                    and not params.get("element_id") else "A")
            if decision.unsupported:
                return self._receipt(status="UNSUPPORTED",
                                     code=decision.error_code or "UNSUPPORTED_ROUTE",
                                     reason=decision.reason, reason_code=decision.reason_code,
                                     action=action, action_id=action_id)
            # Visual coordinate actions must hold a current frame-bearing token.
            uses_coords = (action in VISUAL_ACTIONS or (
                params.get("foreground") is True and action in {"type", "key"}
            )) and not params.get("element_id")
            if uses_coords and (frame.get("width") or 0) <= 0:
                return self._receipt(
                    status="NOT_EXECUTED", code="TOKEN_REQUIRED_FOR_VISUAL_ACTION",
                    reason="Visual coordinate actions require a current region/full image token",
                    reason_code="TOKEN_REQUIRED_FOR_VISUAL_ACTION",
                    mode=mode, action=action, action_id=action_id)
            lease_state = self.lease.status() if self.lease is not None else {"held": True, "owner": "core"}
            if lease_state.get("paused"):
                return self._receipt(status="NOT_EXECUTED", code="LEASE_PAUSED",
                                     reason_code="BLOCKED_POLICY", action=action,
                                     action_id=action_id)
            fingerprint = hashlib.sha256(json.dumps(
                [action, params.get("element_id"), params.get("x"), params.get("y"),
                 params.get("value"), token], ensure_ascii=False, sort_keys=True,
                default=str).encode("utf-8")).hexdigest()
            pending = self.recovery.begin(action_id, scope, window_identity=identity,
                                          fingerprint=fingerprint, route=decision.route,
                                          reason_code=decision.reason_code)
            pending.verification = {"expected_postcondition": bound_expectation} if bound_expectation else {}
            before_native = self._native_observation(scope)
            try:
                out = self.provider.dispatch(
                    window, action, params,
                    observation=self._native_observation(scope),
                    expectation=params.get("expectation"),
                    cancelled=lambda: self._scope_cancelled(scope),
                    return_observation=True)
            except Exception as exc:
                out = {"status": "UNKNOWN", "dispatched": None, "error": str(exc)}
            status = str(out.get("status") or "UNKNOWN")
            dispatched = out.get("dispatched") is not False if status == "UNKNOWN" else bool(
                out.get("dispatched", status not in ("NOT_EXECUTED", "FAILED")))
            if dispatched and status in ("NOT_EXECUTED", "FAILED"):
                status = "UNKNOWN"
            if status == "UNKNOWN":
                # Input may have landed: keep DISPATCHED_UNKNOWN and never replay.
                self.recovery.mark_dispatched(scope, action_id, route=decision.route,
                                              reason_code=decision.reason_code)
                if (getattr(before_native, "frame", None) is not None
                        and hasattr(self, "_action_baselines")):
                    self._action_baselines[(self._scope_key(scope), action_id)] = before_native
                    while len(self._action_baselines) > _TOKEN_HISTORY_LIMIT:
                        self._action_baselines.pop(next(iter(self._action_baselines)))
            elif status == "VERIFIED":
                self.recovery.mark_verified(scope, action_id,
                                            verification={"verifier": "provider_receipt"})
            else:
                # NOT_EXECUTED / FAILED are known outcomes; do not leave the
                # action permanently blocking later input.
                self.recovery.mark_verified(
                    scope, action_id,
                    verification={"dispatched": dispatched, "status": status})
            after = out.pop("_observation", None)
            wants_image = params.get("include_image") is True or action == "screenshot"
            image_request = ObservationRequest(
                mode=("region" if params.get("region") else "full") if wants_image else "semantic",
                include_image=wants_image, region=params.get("region") if wants_image else None)
            key = self._scope_key(scope)
            after_payload = None
            observation_error = None
            try:
                if after is not None and (not wants_image or getattr(after, "frame", None) is not None):
                    after_payload = self.observation.publish(
                        after, request=image_request, scope=scope, route=decision.route,
                        reason_code=decision.reason_code, receipt_status=status,
                        native_sink=lambda obs: self._set_native_observation(scope, obs))
                else:
                    after_payload = self._visual_capture(scope, window, lambda partial: self.observation.observe(
                        scope, window, image_request, route=decision.route,
                        reason_code=decision.reason_code, allow_partial_mask=partial,
                        cancelled=lambda: self._scope_cancelled(scope),
                        native_sink=lambda obs: self._set_native_observation(scope, obs)))
            except Exception as exc:
                # Observation is best effort. Never overwrite the dispatch receipt
                # or permit reuse of the pre-action token if capture fails.
                observation_error = {"code": getattr(exc, "code", "WORKER_ERROR"),
                                     "error": str(exc)}
                self._observations.pop(key, None)
                self._native_obs.pop(key, None)
            if after_payload is not None:
                self._observations[key] = after_payload
                self._remember_native(scope, str(after_payload.get("token") or ""),
                                      self._native_observation(scope))
            if status == "UNKNOWN" and bound_expectation and after_payload is not None:
                verifier = str(params.get("verifier") or "internal_observation")
                rec = self.recovery.recover(
                    scope, action_id, fresh_observation=after_payload,
                    expectation=bound_expectation, verifier=verifier,
                    window_identity=identity,
                    verifier_context={"base_dir": str(self.state_dir)})
                if rec.get("status") == "VERIFIED":
                    status = "VERIFIED"
            lifecycle = ("VERIFIED" if status == "VERIFIED" else
                         "DISPATCHED_UNKNOWN" if dispatched else "UNDISPATCHED")
            payload = after_payload or {}
            return self._receipt(
                status=status, code=out.get("code") or ("OK" if status == "VERIFIED" else ""),
                error=str(out.get("error") or ""), route=decision.route,
                reason=decision.reason, reason_code=decision.reason_code,
                mode=mode, capability=decision.capability, lifecycle=lifecycle,
                action=action, action_id=action_id, token=payload.get("token", ""),
                frame=payload.get("frame"), image=payload.get("image"),
                observation={k: v for k, v in payload.items() if k != "image"} or None,
                details={"receipt": out, "pending": pending.action_id,
                         "observation_error": observation_error},
                elapsed_ms=round((time.monotonic() - started) * 1000.0, 3),
                metrics=self._metrics[-1] if self._metrics else None)
        except CoreError as exc:
            return self._receipt(status="NOT_EXECUTED", code=exc.code, error=exc.message,
                                 reason_code=exc.code, action=action, action_id=action_id,
                                 elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))
        except Exception as exc:
            return self._receipt(status="FAILED", code="WORKER_ERROR", error=str(exc),
                                 action=action, action_id=action_id,
                                 elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))

    def _native_observation(self, scope: HostScope) -> Any:
        return self._native_obs.get(self._scope_key(scope))

    def _set_native_observation(self, scope: HostScope, obs: Any) -> None:
        self._native_obs[self._scope_key(scope)] = obs

    def batch(self, scope: HostScope, steps: list[dict]) -> UnifiedReceipt:
        if not isinstance(steps, list) or not 1 <= len(steps) <= 5:
            return self._receipt(status="NOT_EXECUTED", code="INVALID_PARAMETERS",
                                 error="Batch requires 1 to 5 steps")
        receipts = []
        batch_id = uuid.uuid4().hex[:8]
        for index, step in enumerate(steps):
            if self._scope_cancelled(scope):
                break
            obs = self.find(scope, step.get("semantic_target") or {})
            matches = (obs.observation or {}).get("ui_elements") or []
            if obs.status != "VERIFIED" or len(matches) != 1:
                return self._receipt(status="FAILED" if receipts else "NOT_EXECUTED",
                                     code="STALE_OBSERVATION",
                                     error="Target missing or ambiguous",
                                     details={"steps": receipts, "stopped_at": index})
            request = {k: step[k] for k in ("action", "value", "clicks", "expectation",
                                            "include_image") if k in step}
            request.update(element_id=matches[0].get("id"),
                           observation_token=obs.token, action_id=f"batch:{batch_id}:{index}")
            out = self.action(scope, request)
            receipts.append({"action_id": out.action_id, "status": out.status,
                             "code": out.code, "route": out.route})
            if out.status != "VERIFIED":
                return self._receipt(status=out.status, code=out.code, error=out.error,
                                     details={"steps": receipts, "stopped_at": index},
                                     observation=out.observation)
        return self._receipt(status="VERIFIED" if len(receipts) == len(steps) else "UNKNOWN",
                             details={"steps": receipts})

    def verify(self, scope: HostScope, expectation: dict,
               previous_action_id: str = "", verifier: str = "internal_observation",
               *, visual: bool = False) -> UnifiedReceipt:
        started = time.monotonic()
        obs = self.observe(scope, ObservationRequest(mode="full" if visual else "semantic"))
        if obs.status != "VERIFIED":
            return obs
        record = self.recovery.get(scope, previous_action_id) if previous_action_id else None
        bound = (record.verification or {}).get("expected_postcondition") if record else None
        if previous_action_id and not expectation and bound:
            expectation = bound
        check = self._check_expectation(obs.observation, expectation or {}, scope=scope)
        status = "VERIFIED" if check is True else "FAILED" if check is False else "UNKNOWN"
        recovery_result = None
        pending = self.recovery.unresolved(scope, self._identity(self._fresh_window(scope)))
        if check is True and previous_action_id and bound and bound == expectation:
            rec = self.recovery.recover(
                scope, previous_action_id, fresh_observation=obs.observation,
                expectation=expectation or {}, verifier=verifier,
                window_identity=self._identity(self._fresh_window(scope)),
                verifier_context={"base_dir": str(self.state_dir)})
            recovery_result = rec.get("code")
            status = "VERIFIED" if rec.get("status") == "VERIFIED" else "UNKNOWN"
        elif visual and previous_action_id and not expectation and record and not bound:
            key = (self._scope_key(scope), previous_action_id)
            before = getattr(self, "_action_baselines", {}).get(key)
            after = self._native_observation(scope)
            identity = self._identity(self._fresh_window(scope))
            compare = getattr(self.provider, "_image_change", None)
            old_frame, new_frame = getattr(before, "frame", None), getattr(after, "frame", None)
            same_geometry = (old_frame is not None and new_frame is not None and
                             all(getattr(old_frame, k, None) == getattr(new_frame, k, None)
                                 for k in ("width", "height", "phys_width", "phys_height"))
                             and getattr(before, "crop", None) == getattr(after, "crop", None)
                             and before.window.get("bounds") == after.window.get("bounds"))
            if (record.lifecycle == "DISPATCHED_UNKNOWN" and record.dispatched
                    and record.window_identity == identity and same_geometry and callable(compare)
                    and compare(before, after) > 0.01):
                # This establishes observable progress only, never task completion.
                self.recovery.mark_verified(scope, previous_action_id, verification={
                    "verifier": "visual_progress", "scope": "observable_progress"})
                self._action_baselines.pop(key, None)
                status, recovery_result = "VERIFIED", "VISUAL_PROGRESS"
            else:
                status = "UNKNOWN"
        elif pending or previous_action_id:
            # A true observation alone does not resolve a dispatched action.
            status = "UNKNOWN"
        return self._receipt(status=status,
                             code="OK" if status == "VERIFIED" else "VERIFICATION_FAILED",
                             route=obs.route, reason=obs.reason,
                             reason_code=obs.reason_code, mode=obs.mode,
                             capability=obs.capability, token=obs.token,
                             frame=obs.frame, observation=obs.observation,
                             image=obs.image if visual else None,
                             details={"expectation": check, "recovery_code": recovery_result,
                                      "pending_action_ids": [r.action_id for r in pending]
                                      if status != "VERIFIED" else []},
                             elapsed_ms=round((time.monotonic() - started) * 1000.0, 3),
                             metrics=self._metrics[-1] if self._metrics else None)

    def wait(self, scope: HostScope, *, timeout_s: float = 5.0,
             threshold: float = 0.01, region: Optional[dict] = None) -> UnifiedReceipt:
        started = time.monotonic()
        try:
            if self._scope_cancelled(scope):
                return self._receipt(status="CANCELLED", code="CANCELLED",
                                     reason_code="CANCELLED")
            window = self._fresh_window(scope)
            out = self._visual_capture(scope, window, lambda partial: self.observation.wait_for_change(
                scope, window, timeout_s=timeout_s, threshold=threshold,
                allow_partial_mask=partial,
                request=ObservationRequest(mode="region" if region else "full",
                                           include_image=False,
                                           visual_localization=True, region=region),
                cancelled=lambda: self._scope_cancelled(scope),
                native_sink=lambda obs: self._remember_native(scope, "", obs)))
            payload = out.get("observation") or {}
            if payload.get("token"):
                # The returned token must refer to the same observation that
                # subsequent actions validate, including on a wait timeout.
                self._observations[self._scope_key(scope)] = payload
            self._remember_native(scope, str(payload.get("token") or ""),
                                  self._native_obs.get(self._scope_key(scope)))
            return self._receipt(
                status=out["status"], code=out.get("code", "OK"),
                route=payload.get("mode", "full"), capability=payload.get("mode", "full"),
                mode=payload.get("mode", "full"), reason_code="OK",
                token=payload.get("token"), frame=payload.get("frame"), image=payload.get("image"),
                observation={k: v for k, v in payload.items() if k != "image"},
                details={"changed": out["changed"], "diff": out["diff"]},
                elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))
        except CoreError as exc:
            status = exc.status if exc.status in ("BLOCKED", "CANCELLED") else "NOT_EXECUTED"
            return self._receipt(status=status, code=exc.code, error=exc.message,
                                 reason_code=exc.code)

    def pause(self, scope: Optional[HostScope] = None) -> dict:
        target = scope or self.authorization.scope
        key = self._scope_key(target)
        if self.lease is not None:
            return {"lease": self.lease.pause(key, "USER_INPUT")}
        return {"paused": True}

    def resume(self, scope: HostScope, window: Optional[dict] = None) -> dict:
        target_window = window or self._windows.get(self._scope_key(scope))
        auth = self.authorization_for(scope)
        if target_window is not None and not auth.is_authorized(target_window):
            raise CoreError("FOREGROUND_AUTHORIZATION_REQUIRED",
                            "Re-authorize the window before resuming", status="BLOCKED")
        if self.lease is not None:
            return {"lease": self.lease.resume(self._scope_key(scope))}
        return {"paused": False}

    def cancel(self, *, reason: str = "user_cancel",
               scope: Optional[HostScope] = None) -> dict:
        """Cancel one task scope; without a scope, cancel all future dispatches."""
        if scope is None:
            self._global_cancelled = True
        else:
            key = self._scope_key(scope)
            self._cancelled_scopes.add(key)
            if self.lease is not None:
                try:
                    self.lease.release(key)
                except Exception:
                    pass
        return {"cancelled": True, "reason": reason,
                "scope": scope.to_dict() if scope is not None else None}

    def reset_cancel(self) -> None:
        """Clear a global cancellation (task-scoped cancels are cleared by
        ``release_scope`` / ``bind_cancel``)."""
        self._global_cancelled = False

    def _stop_unused_visual_watch(self, window):
        if not window or any(self._identity(w) == self._identity(window) for w in self._windows.values()):
            return
        stop = getattr(self.provider, "stop_change_events", None)
        if stop:
            stop(window)

    def release_scope(self, scope: HostScope, *, release_authorization: bool = True) -> dict:
        """Release only the resources owned by this exact task scope."""
        key = self._scope_key(scope)
        self._cancelled_scopes.add(key)
        window = self._windows.pop(key, None)
        self._stop_unused_visual_watch(window)
        self._observations.pop(key, None)
        self._native_obs.pop(key, None)
        for baseline_key in list(self._action_baselines):
            if baseline_key[0] == key:
                self._action_baselines.pop(baseline_key, None)
        self._scoped_cancel.pop(key, None)
        self._cancelled_scopes.discard(key)
        released_auth = False
        if release_authorization:
            auth = self._authorizations.pop(key, None)
            if auth is not None:
                try:
                    auth.release()
                    released_auth = True
                except Exception:
                    pass
        browser_released = False
        if self.browser_manager is not None:
            try:
                self.browser.release_scope(scope)
                browser_released = True
            except Exception:
                pass
        return {"scope": scope.to_dict(), "authorization_released": released_auth,
                "browser_released": browser_released}

    def route_info(self, *, target: Optional[dict] = None,
                   action: Optional[dict] = None, scope: Optional[HostScope] = None) -> dict:
        scope = scope or HostScope()
        window = (self._windows.get(self._scope_key(scope)) if scope else None) or {}
        decision = self._decide(scope, window, target=target, action=action)
        info = decision.to_dict()
        info["core_version"] = CORE_VERSION
        info["capabilities"] = self.capability_summary()
        return info

    def capability_summary(self) -> dict:
        return {
            "dom": bool(self.browser.available),
            "uia": self.provider is not None,
            "region": self.provider is not None,
            "full": self.provider is not None,
            "teach_interpreter": bool(getattr(self.teach, "interpreter", None) is not None),
            "browser_backend": self.browser.backend_kind(),
            "browser_guidance": self.browser.guidance(),
        }

    # ── browser capabilities (T2): same state machine as desktop actions ──
    def _browser_identity(self, scope: HostScope) -> list[Any]:
        binding = self.browser.binding_for(scope) or {}
        return [binding.get("instance_id"), binding.get("tab_id"), binding.get("origin")]

    def _browser_publish(self, scope: HostScope, payload: dict) -> None:
        key = self._scope_key(scope)
        self._observations[key] = payload

    def browser_open(self, scope: HostScope, *, url: str = "", origin: str = "",
                     engine: str = "firefox", instance_id: str = "", tab_id: str = "",
                     cdp_endpoint: str = "", allowed_origins: tuple[str, ...] = (),
                     session_id: str = "", launch: Optional[bool] = None,
                     goal: str = "") -> UnifiedReceipt:
        """Attach or launch one explicitly authorized browser session.

        Priority: reuse a controlled session already attached to this scope or
        named by ``session_id``; otherwise attach the explicitly configured CDP
        endpoint; otherwise launch a new controlled browser only when the user
        chooses to (``launch=True`` or no endpoint/session given and a session
        factory is available). Never scans ports or opens a public debug port.
        """
        started = time.monotonic()
        try:
            if self._scope_cancelled(scope):
                return self._receipt(status="CANCELLED", code="CANCELLED",
                                     reason_code="CANCELLED")
            url_text = str(url or "")
            origin_norm = normalize_origin(str(origin or url_text))
            if not origin_norm or normalize_origin(url_text) != origin_norm:
                raise CoreError("ORIGIN_NOT_AUTHORIZED",
                                "A trusted origin and matching URL are required",
                                status="BLOCKED")
            manager = self.browser_manager
            opened: dict = {}
            if session_id and manager is not None:
                opened = manager.attach_existing(scope, session_id)
            elif cdp_endpoint:
                opened = manager.attach_cdp(scope, endpoint=cdp_endpoint) if manager else {}
            elif manager is not None and not manager.has_session(scope):
                if launch is False:
                    opened = {"started": False, "reason": "No browser session attached"}
                else:
                    opened = manager.open_controlled(
                        scope, engine=engine, origins=tuple(allowed_origins) or (origin_norm,),
                        goal=goal, consent=self.consent)
            if opened and not opened.get("started", True):
                guidance = opened.get("guidance") or self.browser.guidance()
                return self._receipt(
                    status="UNSUPPORTED" if opened.get("status") == "UNSUPPORTED" else "FAILED",
                    code=str(opened.get("code") or "BROWSER_CDP_UNAVAILABLE"),
                    error=str(opened.get("reason") or "Browser session is unavailable"),
                    reason_code=str(opened.get("code") or "BROWSER_CDP_UNAVAILABLE"),
                    details={"guidance": guidance})
            binding = self.browser.authorize_instance(
                scope, instance_id=instance_id or str(opened.get("session_id") or ""),
                tab_id=tab_id, origin=origin_norm, url=url_text,
                cdp_endpoint=cdp_endpoint, allowed_origins=tuple(allowed_origins or ()),
                engine=engine)
            # Mint the first DOM observation token so the authorized session can
            # immediately navigate (navigation itself invalidates this token).
            initial = {}
            try:
                initial = self.browser.observe(scope, ObservationRequest())
                self._browser_publish(scope, initial)
            except Exception:
                initial = {}
            self._sync_browser_capability()
            return self._receipt(
                status="VERIFIED", route="dom", reason_code="OK", capability="dom",
                token=str(initial.get("token") or ""),
                observation={"authorized": True, "binding": binding.get("binding", binding),
                             "backend": self.browser.backend_kind()},
                elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))
        except CoreError as exc:
            status = exc.status if exc.status in ("BLOCKED", "UNSUPPORTED", "CANCELLED") else "NOT_EXECUTED"
            return self._receipt(status=status, code=exc.code, error=exc.message,
                                 reason_code=exc.code,
                                 details={"guidance": self.browser.guidance()},
                                 elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))
        except Exception as exc:
            return self._receipt(status="FAILED", code="WORKER_ERROR", error=str(exc),
                                 details={"guidance": self.browser.guidance()},
                                 elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))

    def _sync_browser_capability(self) -> None:
        available = bool(self.browser.available)
        self.capabilities["dom"] = available
        caps = getattr(self.router, "capabilities", None)
        if isinstance(caps, dict):
            caps["dom"] = available

    def browser_observe(self, scope: HostScope,
                        request: Optional[ObservationRequest] = None) -> UnifiedReceipt:
        started = time.monotonic()
        request = request or ObservationRequest()
        try:
            if self._scope_cancelled(scope):
                return self._receipt(status="CANCELLED", code="CANCELLED",
                                     reason_code="CANCELLED")
            self._sync_browser_capability()
            payload = self.browser.observe(scope, request)
            self._browser_publish(scope, payload)
            return self._receipt(
                status="VERIFIED", route="dom", reason_code="UNIQUE_STRUCTURED_TARGET",
                capability="dom", mode=payload.get("mode", "semantic"),
                token=payload.get("token", ""), image=payload.get("image"),
                observation={k: v for k, v in payload.items() if k != "image"},
                details={"backend": self.browser.backend_kind()},
                elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))
        except CoreError as exc:
            return self._receipt(
                status=exc.status if exc.status in ("BLOCKED", "UNSUPPORTED", "CANCELLED") else "NOT_EXECUTED",
                code=exc.code, error=exc.message, reason_code=exc.code,
                details={"guidance": self.browser.guidance()},
                elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))
        except Exception as exc:
            return self._receipt(status="FAILED", code="WORKER_ERROR", error=str(exc),
                                 elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))

    def browser_find(self, scope: HostScope, target: dict) -> UnifiedReceipt:
        started = time.monotonic()
        try:
            if self._scope_cancelled(scope):
                return self._receipt(status="CANCELLED", code="CANCELLED",
                                     reason_code="CANCELLED")
            result = self.browser.find(scope, target or {})
            status = str(result.get("status") or "UNKNOWN")
            return self._receipt(
                status=status, code=str(result.get("code") or ("OK" if status == "VERIFIED" else "STALE_OBSERVATION")),
                reason=str(result.get("reason") or ""),
                reason_code=str(result.get("reason_code") or "OK"),
                route="dom", capability="dom", token=str(result.get("token") or ""),
                observation=result.get("observation"),
                details={k: v for k, v in result.items()
                         if k not in ("observation", "token", "status", "code", "reason_code", "reason")},
                elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))
        except CoreError as exc:
            return self._receipt(
                status=exc.status if exc.status in ("BLOCKED", "UNSUPPORTED", "CANCELLED") else "NOT_EXECUTED",
                code=exc.code, error=exc.message, reason_code=exc.code,
                details={"guidance": self.browser.guidance()},
                elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))
        except Exception as exc:
            return self._receipt(status="FAILED", code="WORKER_ERROR", error=str(exc),
                                 elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))

    def browser_action(self, scope: HostScope, params: dict) -> UnifiedReceipt:
        started = time.monotonic()
        params = dict(params or {})
        action = str(params.get("action") or "click")
        action_id = str(params.get("action_id") or uuid.uuid4().hex)
        try:
            if self._scope_cancelled(scope):
                return self._receipt(status="CANCELLED", code="CANCELLED",
                                     reason_code="CANCELLED", action=action,
                                     action_id=action_id)
            identity = self._browser_identity(scope)
            if not any(identity):
                raise CoreError("ORIGIN_NOT_AUTHORIZED",
                                "Authorize the browser session first", status="BLOCKED")
            unresolved = self.recovery.unresolved(scope, identity)
            if unresolved:
                return self._receipt(
                    status="BLOCKED", code="UNKNOWN_REQUIRES_VERIFICATION",
                    error="Verify the previous uncertain browser action before sending input",
                    reason_code="UNKNOWN_REQUIRES_VERIFICATION",
                    lifecycle="DISPATCHED_UNKNOWN", action=action,
                    action_id=unresolved[0].action_id)
            token = str(params.get("observation_token") or params.get("frame_id") or "")
            ok, reason = self.browser.token_valid(scope, token)
            if not ok:
                return self._receipt(status="NOT_EXECUTED", code=reason,
                                     reason_code=reason, action=action,
                                     action_id=action_id)
            lease_state = self.lease.status() if self.lease is not None else {"paused": False}
            if lease_state.get("paused"):
                return self._receipt(status="NOT_EXECUTED", code="LEASE_PAUSED",
                                     reason_code="BLOCKED_POLICY", action=action,
                                     action_id=action_id)
            target = params.get("target") or params.get("selector") or params.get("url") or ""
            fingerprint = hashlib.sha256(json.dumps(
                [action, target, params.get("value"), token], ensure_ascii=False,
                sort_keys=True, default=str).encode("utf-8")).hexdigest()
            self.recovery.begin(action_id, scope, window_identity=identity,
                                fingerprint=fingerprint, route="dom",
                                reason_code="UNIQUE_STRUCTURED_TARGET")
            try:
                out = self.browser.dispatch(scope, action, target, params)
            except CoreError:
                self.recovery.mark_verified(scope, action_id,
                                            verification={"undispatched": True})
                raise
            except Exception as exc:
                self.recovery.mark_dispatched(scope, action_id, route="dom")
                return self._receipt(status="UNKNOWN", code="DISPATCH_FAILED",
                                     error=str(exc), route="dom", capability="dom",
                                     reason_code="UNKNOWN_REQUIRES_VERIFICATION",
                                     lifecycle="DISPATCHED_UNKNOWN", action=action,
                                     action_id=action_id,
                                     elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))
            raw_status = str(out.get("status") or ("VERIFIED" if out.get("ok") else "UNKNOWN")).upper()
            if raw_status in ("OK", "DONE", "COMPLETED"):
                raw_status = "VERIFIED"
            if raw_status == "UNKNOWN":
                self.recovery.mark_dispatched(scope, action_id, route="dom")
            else:
                self.recovery.mark_verified(scope, action_id,
                                            verification={"dispatched": True,
                                                          "status": raw_status})
            # Any dispatched DOM action invalidates the prior token; a fresh
            # observation is required before the next input.
            after_payload = None
            if raw_status in ("VERIFIED", "UNKNOWN") and not self._scope_cancelled(scope):
                try:
                    after_payload = self.browser.observe(
                        scope, ObservationRequest(include_image=params.get("include_image") is True))
                    self._browser_publish(scope, after_payload)
                except Exception:
                    after_payload = None
            lifecycle = ("VERIFIED" if raw_status == "VERIFIED" else
                         "UNDISPATCHED" if raw_status == "NOT_EXECUTED" else "DISPATCHED_UNKNOWN")
            return self._receipt(
                status=raw_status,
                code=str(out.get("code") or ("OK" if raw_status == "VERIFIED" else "")),
                error=str(out.get("error") or out.get("reason") or ""),
                route="dom", reason_code=str(out.get("reason_code") or "UNIQUE_STRUCTURED_TARGET"),
                capability="dom", lifecycle=lifecycle, action=action, action_id=action_id,
                token=str((after_payload or {}).get("token") or ""),
                image=(after_payload or {}).get("image"),
                observation={k: v for k, v in (after_payload or {}).items() if k != "image"} or None,
                details={"result": out},
                elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))
        except CoreError as exc:
            return self._receipt(
                status=exc.status if exc.status in ("BLOCKED", "UNSUPPORTED", "CANCELLED") else "NOT_EXECUTED",
                code=exc.code, error=exc.message, reason_code=exc.code,
                action=action, action_id=action_id,
                details={"guidance": self.browser.guidance()},
                elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))
        except Exception as exc:
            return self._receipt(status="FAILED", code="WORKER_ERROR", error=str(exc),
                                 action=action, action_id=action_id,
                                 elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))

    def browser_verify(self, scope: HostScope, expectation: dict,
                       previous_action_id: str = "",
                       verifier: str = "internal_observation") -> UnifiedReceipt:
        started = time.monotonic()
        try:
            if self._scope_cancelled(scope):
                return self._receipt(status="CANCELLED", code="CANCELLED",
                                     reason_code="CANCELLED")
            out = self.browser.verify(scope, expectation or {})
            raw = str(out.get("status") or "UNKNOWN").upper()
            status = "VERIFIED" if raw in ("VERIFIED", "OK") else (
                "FAILED" if raw == "FAILED" else "UNKNOWN")
            if status == "VERIFIED" and previous_action_id:
                # browser.verify reads the real DOM/URL state, so it is itself
                # the trusted postcondition that resolves the pending action.
                if self.recovery.get(scope, previous_action_id) is not None:
                    self.recovery.mark_verified(
                        scope, previous_action_id,
                        verification={"verifier": "dom_postcondition",
                                      "expectation": expectation or {}})
            return self._receipt(
                status=status, code="OK" if status == "VERIFIED" else "VERIFICATION_FAILED",
                route="dom", reason_code="OK" if status == "VERIFIED" else "UNKNOWN_REQUIRES_VERIFICATION",
                capability="dom", observation=out, details={"result": out},
                elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))
        except CoreError as exc:
            return self._receipt(
                status=exc.status if exc.status in ("BLOCKED", "UNSUPPORTED", "CANCELLED") else "NOT_EXECUTED",
                code=exc.code, error=exc.message, reason_code=exc.code,
                details={"guidance": self.browser.guidance()},
                elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))
        except Exception as exc:
            return self._receipt(status="FAILED", code="WORKER_ERROR", error=str(exc),
                                 elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))

    def browser_release(self, scope: HostScope) -> dict:
        return self.browser.release_scope(scope)

    def close(self) -> None:
        for key in list(self._authorizations):
            try:
                self._authorizations[key].release()
            except Exception:
                pass
        self._authorizations.clear()
        self.recovery.close()
        if self.browser_manager is not None:
            try:
                self.browser_manager.close()
            except Exception:
                pass
        if self._owns_provider and self.provider is not None and hasattr(self.provider, "close"):
            try:
                self.provider.close()
            except Exception:
                pass
