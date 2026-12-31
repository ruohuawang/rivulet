"""Shared CUA Service facade used by native and DSH host adapters (P0 / T1–T5).

Neither host implements routing, observation, dispatch, permission, recovery,
Teach or skill execution. Both translate their host-specific requests into
``SharedCuaService`` calls and receive the same ``UnifiedReceipt`` structure.

The Core is Qt-free and DSH-free: UI, model calls and platform providers are
injected by the host.
"""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from typing import Any, Callable, Optional

from rivulet.integrations.cua_schema import OBSERVATION_TTL_S
from rivulet.integrations.hybrid.authorization import (
    CORE_VERSION, HostAuthorization, controlled_state_dir,
)
from rivulet.integrations.hybrid.browser import BrowserAdapter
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


class SharedCuaService:
    """Single implementation of the shared CUA capabilities."""

    def __init__(self, *, provider: Any = None,
                 authorization: Optional[HostAuthorization] = None,
                 router: Optional[CapabilityRouter] = None,
                 observation: Optional[ObservationService] = None,
                 recovery: Optional[RecoveryController] = None,
                 browser: Optional[BrowserAdapter] = None,
                 teach: Optional[TeachService] = None,
                 registry: Optional[SkillRegistry] = None,
                 lease: Any = None,
                 consent: Optional[Callable[[dict, str], bool]] = None,
                 state_dir: Optional[Any] = None,
                 clock: Callable[[], float] = time.time,
                 cancel: Optional[Callable[[], bool]] = None,
                 capabilities: Optional[dict[str, bool]] = None):
        self.state_dir = controlled_state_dir() if state_dir is None else state_dir
        self.clock = clock
        self._cancel_check = cancel or (lambda: False)
        self.provider = provider
        self.lease = lease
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
        self.router = router or CapabilityRouter(
            capabilities=self.capabilities, authorization=self.authorization,
            cancel=self._cancel_check)
        self.recovery = recovery or RecoveryController(
            state_dir=self.state_dir, clock=clock)
        self._register_default_verifiers()
        self.observation = observation or ObservationService(
            provider=provider, clock=clock, metrics_sink=self._record_metrics)
        self.browser = browser or BrowserAdapter(
            authorization=self.authorization, clock=clock)
        self.teach = teach or TeachService(
            base_dir=self.state_dir, consent=self.consent, clock=clock)
        self.registry = registry or SkillRegistry(base_dir=self.state_dir, clock=clock)
        self.executor = SkillExecutor(registry=self.registry,
                                      verifier=self._verifier, recovery=self.recovery)
        self._windows: dict[str, dict] = {}
        self._observations: dict[str, dict] = {}
        self._native_obs: dict[str, Any] = {}
        self._metrics: list[dict] = []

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

    def _check_expectation(self, observation: Any, expectation: dict) -> Optional[bool]:
        if not isinstance(expectation, dict) or not expectation:
            return None
        if "file_state" in expectation or expectation.get("verifier") == "file_state":
            return file_state_verifier(expectation.get("file_state", expectation),
                                       base_dir=self.state_dir)
        if "window_dismissed" in expectation or expectation.get("kind") == "window_dismissed":
            api = getattr(self.provider, "api", None)
            hwnd = (observation or {}).get("window", {}).get("hwnd") if isinstance(observation, dict) else None
            return window_dismissed_verifier(expectation, window_api=api, hwnd=hwnd)
        if self.provider is not None and hasattr(self.provider, "check_expectation"):
            return self.provider.check_expectation(observation, expectation,
                                                   cancelled=self._cancel_check)
        return None

    def _verifier(self, expectation: dict, result: dict) -> Optional[bool]:
        if isinstance(expectation, dict) and expectation.get("verifier"):
            fn = self.recovery.verifiers.get(str(expectation["verifier"]))
            if fn is not None:
                return fn(result.get("observation"), expectation, result)
        return self._check_expectation(result.get("observation"), expectation)

    def _scope_key(self, scope: HostScope) -> str:
        return _strip_secrets(scope.key)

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
            "revision": int(payload.get("revision") or self.router._router._last_revision or 0) + 1,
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
        # Authorize strictly per host/conversation/run.
        self.authorization.scope = scope
        if not self.authorization.is_authorized(window):
            return self.router.decide(
                {"window": window}, target=target, action=action, roi=roi,
                origin=origin, url=url, strategy=strategy)
        view = self._structured_view({
            "window": window,
            "dom_candidates": self._observations.get(self._scope_key(scope), {}).get("dom_candidates", []),
            "uia_candidates": self._observations.get(self._scope_key(scope), {}).get("uia_candidates", []),
            "uia_available": True, "uia_complete": True,
            "visual_available": True, "origin": origin, "url": url,
        })
        return self.router.decide(
            view, target=target, action=action, roi=roi,
            origin=origin, url=url, strategy=strategy,
            fresh_observation=True)

    def select(self, scope: HostScope, hwnd: Any) -> UnifiedReceipt:
        started = time.monotonic()
        if self._cancel_check():
            return self._receipt(status="CANCELLED", code="CANCELLED", reason_code="CANCELLED")
        if self.provider is None:
            return self._receipt(status="UNSUPPORTED", code="CAPABILITY_UNAVAILABLE",
                                 reason_code="CAPABILITY_UNAVAILABLE")
        try:
            window = self.provider.select_window(hwnd)
            grant = self.authorization.authorize_window(window, "control")
            self._windows[self._scope_key(scope)] = window
            self._observations.pop(self._scope_key(scope), None)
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
            window = self._fresh_window(scope)
            decision = self._decide(scope, window, target=target, action=action,
                                    roi=roi, strategy=strategy)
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
            payload = self.observation.observe(
                scope, window, request, route=decision.route,
                reason_code=decision.reason_code, cancelled=self._cancel_check)
            self._observations[self._scope_key(scope)] = payload
            return self._receipt(
                status="VERIFIED", route=decision.route, reason=decision.reason,
                reason_code=decision.reason_code, mode=payload["mode"],
                capability=decision.capability, token=payload["token"],
                frame=payload.get("frame"), image=payload.get("image"),
                observation={k: v for k, v in payload.items() if k != "image"},
                elapsed_ms=round((time.monotonic() - started) * 1000.0, 3),
                metrics=self._metrics[-1] if self._metrics else None)
        except CoreError as exc:
            return self._receipt(status="NOT_EXECUTED", code=exc.code, error=exc.message,
                                 reason_code=exc.code,
                                 elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))
        except Exception as exc:
            return self._receipt(status="FAILED", code="WORKER_ERROR", error=str(exc),
                                 elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))

    def find(self, scope: HostScope, semantic_target: dict) -> UnifiedReceipt:
        obs = self.observe(scope, ObservationRequest(), target=semantic_target)
        if obs.status != "VERIFIED":
            return obs
        elements = (obs.observation or {}).get("ui_elements") or []
        keys = {"automation_id": ("automation_id",), "name": ("name",),
                "control_type": ("control_type", "role"), "role": ("role",)}
        criteria = [(names, str(semantic_target[key])) for key, names in keys.items()
                    if semantic_target.get(key)]
        matches = [dict(e) for e in elements if not e.get("sensitive") and not e.get("is_password")
                   and criteria and all(any(str(e.get(n) or "") == v for n in names)
                                        for names, v in criteria)]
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
        if self.clock() - float(payload.get("ts") or 0) > OBSERVATION_TTL_S:
            return False, "STALE_OBSERVATION"
        if self._identity(window) != self._identity(payload.get("window") or {}):
            return False, "WINDOW_CHANGED"
        return True, "OK"

    def action(self, scope: HostScope, params: dict) -> UnifiedReceipt:
        started = time.monotonic()
        params = dict(params or {})
        action = str(params.get("action") or "")
        action_id = str(params.get("action_id") or uuid.uuid4().hex)
        try:
            if self._cancel_check():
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
            ok, token_reason = self._token_valid(scope, token, window)
            if not ok:
                return self._receipt(status="NOT_EXECUTED", code=token_reason,
                                     reason_code=token_reason, action=action,
                                     action_id=action_id)
            payload = self._observations[self._scope_key(scope)]
            frame = payload.get("frame") or {}
            mode = str(payload.get("mode") or "semantic")
            target = params.get("semantic_target") or params.get("target") or {}
            decision = self._decide(scope, window, target=target if isinstance(target, dict) else {},
                                    action={"action": action}, roi=params.get("region"))
            if decision.unsupported:
                return self._receipt(status="UNSUPPORTED",
                                     code=decision.error_code or "UNSUPPORTED_ROUTE",
                                     reason=decision.reason, reason_code=decision.reason_code,
                                     action=action, action_id=action_id)
            # Visual coordinate actions must hold a current frame-bearing token.
            uses_coords = action in VISUAL_ACTIONS and not params.get("element_id")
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
            try:
                out = self.provider.dispatch(
                    window, action, params,
                    observation=getattr(self.observation, "provider", None) and
                    self._last_native_observation(scope),
                    expectation=params.get("expectation"),
                    cancelled=self._cancel_check, return_observation=True)
            except Exception as exc:
                out = {"status": "UNKNOWN", "dispatched": None, "error": str(exc)}
            status = str(out.get("status") or "UNKNOWN")
            dispatched = bool(out.get("dispatched", status != "NOT_EXECUTED"))
            if dispatched or status == "UNKNOWN":
                self.recovery.mark_dispatched(scope, action_id, route=decision.route,
                                              reason_code=decision.reason_code)
            else:
                self.recovery.mark_verified(scope, action_id,
                                            verification={"undispatched": True})
            after = out.pop("_observation", None)
            image_request = ObservationRequest(
                mode="region" if params.get("region") else "full",
                include_image=params.get("include_image") is True or action == "screenshot")
            if after is not None:
                after_payload = self.observation.publish(
                    after, request=image_request, scope=scope, route=decision.route,
                    reason_code=decision.reason_code, receipt_status=status)
            else:
                after_payload = self.observation.observe(
                    scope, window, image_request, route=decision.route,
                    reason_code=decision.reason_code, cancelled=self._cancel_check)
            self._observations[self._scope_key(scope)] = after_payload
            self._set_native_observation(scope, after)
            if status == "UNKNOWN" and params.get("expectation"):
                verifier = str(params.get("verifier") or "internal_observation")
                rec = self.recovery.recover(
                    scope, action_id, fresh_observation=after_payload,
                    expectation=params["expectation"], verifier=verifier,
                    window_identity=identity)
                if rec.get("status") == "VERIFIED":
                    status = "VERIFIED"
            lifecycle = ("VERIFIED" if status == "VERIFIED" else
                         "UNDISPATCHED" if status == "NOT_EXECUTED" else "DISPATCHED_UNKNOWN")
            return self._receipt(
                status=status, code=out.get("code") or ("OK" if status == "VERIFIED" else ""),
                error=str(out.get("error") or ""), route=decision.route,
                reason=decision.reason, reason_code=decision.reason_code,
                mode=mode, capability=decision.capability, lifecycle=lifecycle,
                action=action, action_id=action_id, token=after_payload["token"],
                frame=after_payload.get("frame"), image=after_payload.get("image"),
                observation={k: v for k, v in after_payload.items() if k != "image"},
                details={"receipt": out, "pending": pending.action_id},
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
        for index, step in enumerate(steps):
            if self._cancel_check():
                break
            obs = self.observe(scope, ObservationRequest(), target=step.get("semantic_target"))
            matches = (obs.observation or {}).get("ui_elements") or []
            if len(matches) != 1:
                return self._receipt(status="FAILED" if receipts else "NOT_EXECUTED",
                                     code="STALE_OBSERVATION",
                                     error="Target missing or ambiguous",
                                     details={"steps": receipts, "stopped_at": index})
            request = {k: step[k] for k in ("action", "value", "clicks", "expectation",
                                            "include_image") if k in step}
            request.update(element_id=matches[0].get("id"),
                           observation_token=obs.token, action_id=f"batch:{index}")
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
               previous_action_id: str = "", verifier: str = "internal_observation") -> UnifiedReceipt:
        started = time.monotonic()
        obs = self.observe(scope, ObservationRequest())
        if obs.status != "VERIFIED":
            return obs
        check = self._check_expectation(obs.observation, expectation or {})
        status = "VERIFIED" if check is True else "FAILED" if check is False else "UNKNOWN"
        if check is True and previous_action_id:
            rec = self.recovery.recover(
                scope, previous_action_id, fresh_observation=obs.observation,
                expectation=expectation or {}, verifier=verifier,
                window_identity=self._identity(self._fresh_window(scope)))
            status = "VERIFIED" if rec.get("status") == "VERIFIED" else status
        return self._receipt(status=status,
                             code="OK" if status == "VERIFIED" else "VERIFICATION_FAILED",
                             route=obs.route, reason=obs.reason,
                             reason_code=obs.reason_code, mode=obs.mode,
                             capability=obs.capability, token=obs.token,
                             frame=obs.frame, observation=obs.observation,
                             details={"expectation": check},
                             elapsed_ms=round((time.monotonic() - started) * 1000.0, 3),
                             metrics=self._metrics[-1] if self._metrics else None)

    def wait(self, scope: HostScope, *, timeout_s: float = 5.0,
             threshold: float = 0.01, region: Optional[dict] = None) -> UnifiedReceipt:
        started = time.monotonic()
        try:
            window = self._fresh_window(scope)
            out = self.observation.wait_for_change(
                scope, window, timeout_s=timeout_s, threshold=threshold,
                request=ObservationRequest(mode="region" if region else "full",
                                           include_image=False,
                                           visual_localization=True, region=region),
                cancelled=self._cancel_check)
            payload = out.get("observation") or {}
            return self._receipt(
                status=out["status"], code=out.get("code", "OK"),
                route=payload.get("mode", "full"), capability=payload.get("mode", "full"),
                mode=payload.get("mode", "full"), reason_code="OK",
                token=payload.get("token"), frame=payload.get("frame"),
                observation={k: v for k, v in payload.items() if k != "image"},
                details={"changed": out["changed"], "diff": out["diff"]},
                elapsed_ms=round((time.monotonic() - started) * 1000.0, 3))
        except CoreError as exc:
            return self._receipt(status="NOT_EXECUTED", code=exc.code, error=exc.message,
                                 reason_code=exc.code)

    def pause(self) -> dict:
        if self.lease is not None:
            return {"lease": self.lease.pause(self.authorization.scope.key, "USER_INPUT")}
        return {"paused": True}

    def resume(self, scope: HostScope, window: Optional[dict] = None) -> dict:
        target_window = window or self._windows.get(self._scope_key(scope))
        if target_window is not None and not self.authorization.is_authorized(target_window):
            raise CoreError("FOREGROUND_AUTHORIZATION_REQUIRED",
                            "Re-authorize the window before resuming", status="BLOCKED")
        if self.lease is not None:
            return {"lease": self.lease.resume(self.authorization.scope.key)}
        return {"paused": False}

    def cancel(self, *, reason: str = "user_cancel") -> dict:
        self._cancel_check = lambda: True
        return {"cancelled": True, "reason": reason}

    def route_info(self, *, target: Optional[dict] = None,
                   action: Optional[dict] = None, scope: Optional[HostScope] = None) -> dict:
        window = (self._windows.get(self._scope_key(scope)) if scope else None) or {}
        decision = self._decide(scope or HostScope(), window, target=target, action=action)
        return decision.to_dict()

    def close(self) -> None:
        self.recovery.close()
        self.authorization.release()
