"""Window-scoped DSH execution with host consent and durable action receipts.

The desktop provider owns native input and geometry checks. This layer owns
session selection, observation handles, leases, and dispatch lifecycle.
"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Optional

from rivulet.integrations.cua_schema import (
    INPUT_ACTIONS, OBSERVATION_TTL_S, CuaError, validate_action_params,
)
from rivulet.integrations.hybrid.authorization import HostAuthorization, controlled_state_dir
from rivulet.integrations.hybrid.contracts import HostScope, _strip_secrets
from rivulet.integrations.hybrid.recovery import RecoveryController
from rivulet.integrations.hybrid.router import CapabilityRouter
from rivulet.integrations.hybrid.service import SharedCuaService
from rivulet.stream.screen import visual_diff_ratio

SEMANTIC_ACTIONS = frozenset(("invoke", "set_value", "expand", "toggle", "select"))
BACKGROUND_INPUTS = INPUT_ACTIONS | SEMANTIC_ACTIONS
_TRUSTED_RECOVERY_VERIFIERS = frozenset((
    "internal_observation", "uia_property", "value_matches",
    "file_state", "application_state", "window_dismissed",
))


class _LazyWindowProvider:
    """Defer persistent helper creation until the first real observation."""

    def __init__(self, sessions: "BackgroundSessions"):
        self.sessions = sessions

    def __getattr__(self, name: str):
        return getattr(self.sessions.provider(), name)


def request_desktop_consent(window: dict, purpose: str = "control") -> bool:
    """Honor the shared live CUA setting before requesting a Windows prompt."""
    from rivulet.cua_preferences import is_cua_preapproved
    if is_cua_preapproved(purpose):
        return True
    return _prompt_desktop_consent(window, purpose)


def _prompt_desktop_consent(window: dict, purpose: str = "control") -> bool:
    """Ask the signed-in Windows user when the purpose is not preapproved."""
    if os.name != "nt":
        return False
    title = str(window.get("title") or "Untitled window")
    description = {
        "control": "operate this window in the background",
        "record": "record input and screenshots from this window for Teach",
        "trial": "run the selected Teach skill in this window",
        "video": "import this video for Teach",
        "register": "register this validated Teach skill",
        "visual_capture": "share screenshots of this window with the configured AI model provider when sensitive-control masking is incomplete. Known sensitive controls are masked, but unrecognized private content may remain. Screenshots may also be recorded in local diagnostic history",
    }.get(purpose, "access this resource")
    message = (
        f"Allow Rivulet to {description}?\n\n"
        f"Window: {title}\nProcess ID: {window.get('pid', '')}\n\n"
        "You can stop the task from Rivulet at any time."
    )
    # A default No prevents accidental approval by pressing Enter.
    return ctypes.windll.user32.MessageBoxW(None, message, "Rivulet permission", 0x00000004 | 0x00000020 | 0x00000100) == 6


@dataclass
class WindowSession:
    window: dict
    observation: Any = None
    token: str = ""
    captured_at: float = 0
    recording_allowed: bool = False


class BackgroundSessions:
    """Each host conversation gets an independent selected window and token."""

    def __init__(self, context, desktop=None, consent: Callable = request_desktop_consent):
        self.context = context
        self.desktop = desktop
        self._owns_desktop = desktop is None
        self.consent = consent
        self.sessions: dict[str, WindowSession] = {}
        self.denied: set[tuple[str, int, str]] = set()
        self.owner_prefix = context.owner
        self.recovery = RecoveryController(state_dir=controlled_state_dir(),
                                           clock=context.clock)
        self.recovery.verifiers.register(
            "internal_observation",
            lambda obs, exp, _ctx: self.context_check_expectation(obs, exp))
        self.recovery.verifiers.register(
            "file_state",
            lambda _obs, exp, ctx: __import__(
                "rivulet.integrations.hybrid.recovery", fromlist=["file_state_verifier"]
            ).file_state_verifier(exp, base_dir=ctx.get("base_dir")))
        auth = HostAuthorization(
            HostScope(host="dsh", conversation_id=context.owner),
            state_dir=controlled_state_dir(), consent=self.consent,
            lease=context.lease, clock=context.clock)
        self.core = SharedCuaService(
            provider=_LazyWindowProvider(self),
            authorization=auth,
            router=CapabilityRouter(
                capabilities={"dom": False, "uia": True, "region": True, "full": True},
                authorization=auth,
                cancel=context.request_cancelled),
            recovery=self.recovery,
            lease=context.lease,
            consent=self.consent,
            state_dir=controlled_state_dir(),
            clock=context.clock,
            cancel=context.request_cancelled,
        )

    def context_check_expectation(self, observation, expectation):
        if observation is None or not isinstance(expectation, dict) or not expectation:
            return None
        try:
            return self.provider().check_expectation(observation, expectation,
                                                     cancelled=self.context.request_cancelled)
        except Exception:
            return None

    def provider(self):
        if self.desktop is None:
            from rivulet.vision.background import BackgroundDesktop
            self.desktop = BackgroundDesktop(persistent_helper=True)
        return self.desktop

    def session(self, session_id: str) -> WindowSession:
        session = self.sessions.get(session_id)
        if not session:
            raise CuaError("NO_DESKTOP", "Select an authorized window with rivulet_cua_window first",
                           status="NOT_EXECUTED")
        return session

    def select(self, session_id: str, hwnd: Any) -> dict:
        if type(hwnd) is not int or hwnd <= 0:
            raise CuaError("INVALID_PARAMETERS", "A positive window handle is required")
        window = self.provider().select_window(hwnd)
        key = (session_id, hwnd, "control")
        previous = self.sessions.get(session_id)
        same = previous and all(previous.window.get(k) == window.get(k)
                                for k in ("hwnd", "pid", "process_started"))
        if not same:
            if key in self.denied or not self.consent(window, "control"):
                self.denied.add(key)
                raise CuaError("BLOCKED_POLICY", "Window access was not approved", status="NOT_EXECUTED")
            self.sessions[session_id] = WindowSession(window)
        return {"window": dict(window), "selected": True}

    def allow_recording(self, session_id: str, hwnd: Any) -> dict:
        session = self.session(session_id)
        if hwnd != session.window.get("hwnd"):
            raise CuaError("BLOCKED_POLICY", "Recording requires the selected window", status="NOT_EXECUTED")
        current = self.provider().select_window(hwnd)
        if any(current.get(k) != session.window.get(k) for k in ("hwnd", "pid", "process_started")):
            raise CuaError("STALE_OBSERVATION", "Selected window changed", status="NOT_EXECUTED")
        key = (session_id, hwnd, "record")
        if key in self.denied or not self.consent(current, "record"):
            self.denied.add(key)
            raise CuaError("BLOCKED_POLICY", "Recording was not approved", status="NOT_EXECUTED")
        session.recording_allowed = True
        return current

    def resolve_by_oracle(self, session_id: str, action_id: str,
                          source: str = "independent_oracle", *,
                          trusted_verifier: str = "") -> bool:
        """Experiment-only helper; NEVER exposed as a model tool or formal path.

        Formal recovery uses ``RecoveryController`` and trusted internal
        verifiers only. This compatibility method remains for the archived
        experiment harness and never replays input.
        """
        if trusted_verifier and trusted_verifier not in _TRUSTED_RECOVERY_VERIFIERS:
            return False
        journal = self.context.state.load(session_id) or {}
        record = next((entry for entry in journal.get("pending_actions", [])
                       if entry.get("action_id") == action_id
                       and entry.get("status") in ("UNKNOWN", "DISPATCHED")), None)
        if record is None:
            return False
        record = dict(record)
        record["status"] = "VERIFIED"
        record["receipt"] = {"status": "VERIFIED", "route": "observation",
                             "dispatched": True, "verifier": trusted_verifier}
        record["verification_evidence"] = {"verifier": trusted_verifier,
                                           "source": _strip_secrets(str(source))}
        self.context.state.record_action(session_id, record)
        self.context.state.append_verified(session_id, record)
        return True

    def observe(self, session_id: str, *, image: bool = False, elements: bool = True,
                mode: str = "semantic", region: Optional[dict] = None) -> dict:
        """Semantic by default; pixels are captured only when explicitly requested."""
        session = self.session(session_id)
        started = time.monotonic_ns()
        effective_mode = mode
        if image and effective_mode == "semantic":
            effective_mode = "region" if region else "full"
        if effective_mode not in ("semantic", "region", "full"):
            raise CuaError("INVALID_PARAMETERS", "mode must be semantic, region or full")
        observation = self.provider().observe(
            session.window, max_edge=1600, quality=75, include_uia=True,
            mode=effective_mode, region=region, cancelled=self.context.request_cancelled)
        elapsed_ms = round((time.monotonic_ns() - started) / 1e6, 3)
        return self.publish(session_id, observation, image=image, elements=elements,
                            mode=effective_mode,
                            elapsed_ms=elapsed_ms,
                            receipt_status="VERIFIED")

    def publish(self, session_id: str, observation, *, image: bool = False,
                elements: bool = True, mode: str = "",
                route: str = "", reason_code: str = "OK",
                elapsed_ms: float = 0.0, receipt_status: str = "VERIFIED") -> dict:
        """Issue a new scoped token for an already captured native observation."""
        session = self.session(session_id)
        frame = observation.frame
        now = float(self.context.clock())
        effective_mode = mode or str(getattr(observation, "mode", "semantic") or "semantic")
        if image and effective_mode == "semantic":
            effective_mode = "region" if getattr(observation, "crop", None) else "full"
        # Every mode transition or new observation mints a fresh token.
        token = "obs1." + uuid.uuid4().hex
        session.observation, session.token, session.captured_at = observation, token, now
        crop = getattr(observation, "crop", None)
        if frame is None:
            bounds = observation.window.get("bounds") or {}
            metadata = {"width": 0, "height": 0,
                        "phys_width": bounds.get("right", 0) - bounds.get("left", 0),
                        "phys_height": bounds.get("bottom", 0) - bounds.get("top", 0),
                        "label": "semantic"}
        else:
            metadata = frame.meta()
        payload = {
            "token": token, "frame": metadata, "window": dict(observation.window),
            "display": {"dpi": observation.window.get("dpi")},
            "region": ({k: crop[k] for k in ("left", "top", "width", "height")}
                       if crop else {}),
            "mode": effective_mode, "ts": now,
            "route": route or effective_mode,
            "reason_code": reason_code,
            "capability": effective_mode,
        }
        if elements:
            payload["ui_elements"] = [dict(e) for e in observation.elements
                                      if not e.get("sensitive") and not e.get("is_password")][:80]
        # Never encode JPEG when there is no frame, and never attach an image to
        # a pure semantic response.
        if frame is not None and image and effective_mode != "semantic":
            payload["image"] = base64.b64encode(frame.jpeg).decode("ascii")
        image_bytes = len(frame.jpeg) if frame is not None and "image" in payload else 0
        payload["metrics"] = {
            "total_ms": round(float(elapsed_ms), 3),
            "route": payload["route"], "reason_code": reason_code,
            "mode": effective_mode, "capability": payload["capability"],
            "image_bytes": image_bytes, "receipt_status": receipt_status,
        }
        return payload

    def execute(self, session_id: str, params: dict) -> dict:
        action = params.get("action")
        action_id = str(params.get("action_id") or uuid.uuid4().hex)
        result = {"action_id": action_id, "action": action, "status": "NOT_EXECUTED",
                  "code": "", "error": "", "details": {}, "observation": None}

        def failure(code, message, status="NOT_EXECUTED"):
            return {**result, "code": code, "error": str(message), "status": status}

        try:
            session = self.session(session_id)
            if self.context.request_cancelled():
                return failure("CANCELLED", "Cancelled")
            if action == "batch":
                return self.execute_batch(session_id, params, result)
            if action in ("screenshot", "observe", "find_element", "verify", "wait_for_change"):
                if action == "wait_for_change":
                    validated = validate_action_params(action, params)["args"]
                    token = validated.get("baseline_token") or session.token
                    if not session.observation or token != session.token:
                        return failure("STALE_OBSERVATION", "A current baseline observation is required")
                    baseline = session.observation.frame
                    if baseline is None:
                        # Explicitly capture a same-scope visual baseline; never diff None.
                        baseline_payload = self.observe(
                            session_id, image=False, elements=False, mode="full")
                        baseline = session.observation.frame
                        if baseline is None:
                            return failure("STALE_OBSERVATION",
                                           "A visual baseline frame could not be captured")
                        token = baseline_payload["token"]
                    deadline = time.monotonic() + validated["timeout_s"]
                    diff = 0.0
                    payload = None
                    while time.monotonic() < deadline:
                        if self.context.request_cancelled():
                            return failure("CANCELLED", "Cancelled")
                        payload = self.observe(session_id, image=params.get("include_image") is True,
                                               elements=False, mode="full")
                        current = session.observation.frame
                        diff = visual_diff_ratio(baseline, current) if current is not None else 0.0
                        if diff >= validated["threshold"] and diff > 0:
                            return {**result, "status": "VERIFIED", "route": "full",
                                    "mode": "full", "capability": "full",
                                    "reason_code": "OK", "observation": payload,
                                    "details": {"changed": True, "diff": diff}}
                        time.sleep(min(0.2, max(0, deadline - time.monotonic())))
                    return {**result, "status": "UNKNOWN", "code": "TIMEOUT",
                            "route": "full", "mode": "full", "capability": "full",
                            "reason_code": "OK", "observation": payload,
                            "details": {"changed": False, "diff": diff, "baseline_token": token}}
                wants_image = action == "screenshot" or params.get("include_image") is True
                requested_mode = params.get("mode") or (
                    "semantic" if action in ("observe", "find_element") else "full")
                payload = self.observe(session_id, image=wants_image,
                                       elements=action == "observe",
                                       mode=requested_mode, region=params.get("region"))
                if action == "find_element":
                    target = params.get("semantic_target") or {}
                    payload["ui_elements"] = self.match_elements(session_id, target)
                status = "VERIFIED"
                if action == "verify":
                    check = self.provider().check_expectation(
                        session.observation, params.get("expectation"), cancelled=self.context.request_cancelled)
                    status = "VERIFIED" if check is True else "FAILED" if check is False else "UNKNOWN"
                    result["details"]["expectation"] = check
                    previous = params.get("previous_action_id")
                    if check is True and previous:
                        journal = self.context.state.load(session_id) or {}
                        record = next((entry for entry in journal.get("pending_actions", [])
                                       if entry.get("action_id") == previous), None)
                        identity = [session.window.get(k) for k in ("hwnd", "pid", "process_started", "exe")]
                        if record and record.get("window_identity") == identity and record.get("status") in ("UNKNOWN", "DISPATCHED"):
                            record["status"] = "VERIFIED"
                            record["receipt"] = {"status": "VERIFIED", "route": "observation",
                                                 "dispatched": True}
                            self.context.state.record_action(session_id, record)
                            self.context.state.append_verified(session_id, record)
                result.update(status=status, observation=payload,
                              route=payload.get("route") or payload.get("mode"),
                              reason=payload.get("reason_code", "OK"),
                              reason_code=payload.get("reason_code", "OK"),
                              mode=payload.get("mode", "semantic"),
                              capability=payload.get("capability", "unsupported"))
                return result
            if action not in BACKGROUND_INPUTS:
                return failure("UNSUPPORTED_ACTION", "This action is unavailable in background mode")
            token = params.get("observation_token") or params.get("frame_id")
            if token != session.token or not session.observation or (
                float(self.context.clock()) - session.captured_at > OBSERVATION_TTL_S
            ):
                return failure("STALE_OBSERVATION", "Observe the selected window again")
            frame = (session.observation.frame.meta()
                     if session.observation.frame is not None else
                     {"width": 0, "height": 0, "phys_width": 0, "phys_height": 0})
            visual_coord_action = action in ("click", "right_click", "double_click", "move", "drag", "scroll") \
                and not params.get("element_id")
            if visual_coord_action and int(frame.get("width") or 0) <= 0:
                return failure("TOKEN_REQUIRED_FOR_VISUAL_ACTION",
                               "Visual coordinate actions require a current region/full image token")
            if action in SEMANTIC_ACTIONS or (
                action in ("click", "right_click", "double_click", "move") and params.get("element_id")
            ):
                args = {}
            elif action == "scroll" and params.get("element_id"):
                clicks = params.get("clicks")
                if type(clicks) is not int or not -20 <= clicks <= 20 or clicks == 0:
                    return failure("INVALID_PARAMETERS", "Scroll amount must be a nonzero integer in -20..20")
                args = {"clicks": clicks}
            elif action in ("type", "key") and params.get("element_id") and action == "type":
                validated = validate_action_params(action, params, frame, blocked_combos=self.context.blocked_combos)
                args = validated["args"]
            else:
                validated = validate_action_params(action, params, frame, blocked_combos=self.context.blocked_combos)
                args = validated["args"]
            if action == "key":
                return failure("BLOCKED_POLICY", "System keyboard input is unavailable in background mode")
            if action == "type" and not params.get("element_id"):
                return failure("BLOCKED_POLICY", "Background text entry requires a writable element_id")
            if action == "type":
                from rivulet.vision.desktop_actions import _SENSITIVE_RE
                if _SENSITIVE_RE.search(str(args.get("text") or "")):
                    return failure("BLOCKED_POLICY", "Sensitive input is blocked")
            if action in SEMANTIC_ACTIONS and not params.get("element_id"):
                return failure("INVALID_PARAMETERS", "A current element_id is required")
            if params.get("element_id") is not None:
                args["element_id"] = str(params["element_id"])
            if action == "set_value":
                value = params.get("value")
                if not isinstance(value, (str, int, float, bool)) or len(str(value)) > 10000:
                    return failure("INVALID_PARAMETERS", "A bounded scalar value is required")
                args["value"] = value
            expectation = params.get("expectation")
            if expectation is not None and not isinstance(expectation, dict):
                return failure("INVALID_PARAMETERS", "expectation must be an object")
            owner = self.owner_prefix + ":" + session_id
            lease = self.context.lease
            fingerprint = hashlib.sha256(json.dumps(
                [action, args, token, expectation], ensure_ascii=False, sort_keys=True,
            ).encode("utf-8")).hexdigest()
            state = self.context.state
            journal = state.load(session_id) or {}
            unresolved = next((entry for entry in journal.get("pending_actions", [])
                               if entry.get("status") in ("UNKNOWN", "DISPATCHED")), None)
            if unresolved is not None:
                return failure("BLOCKED_POLICY", "Verify the previous uncertain action before sending input")
            identity = [session.window.get(k) for k in ("hwnd", "pid", "process_started", "exe")]
            for other in state.list_runs():
                if other.get("run_id") == session_id:
                    continue
                if any(entry.get("status") in ("UNKNOWN", "DISPATCHED") and
                       entry.get("window_identity") == identity for entry in other.get("pending_actions", [])):
                    return failure("BLOCKED_POLICY", "This window has an unresolved action in another conversation")
            prior = next((entry for entry in journal.get("pending_actions", [])
                          if entry.get("action_id") == action_id), None)
            if prior is not None:
                return failure("BLOCKED_POLICY", "Action ID has already been used; inspect its receipt")
            lease_state = lease.status()
            if not lease_state.get("held"):
                lease.acquire(owner, session_id, session_id, ttl_s=120, mode="background")
                lease_state = lease.status()
            if lease_state.get("owner") != owner:
                return failure("LEASE_HELD", "Desktop lease belongs to another task")
            if lease_state.get("paused") or lease._emergency_paused():
                return failure("LEASE_PAUSED", "Desktop lease is paused")
            lease.renew(owner, ttl_s=120)
            if self.context.request_cancelled():
                return failure("CANCELLED", "Cancelled")
            if expectation:
                expectation = dict(expectation)
                if args.get("element_id") and "value_matches" in expectation:
                    expectation.setdefault("element_id", args["element_id"])
            record = {"action_id": action_id, "action": action, "fingerprint": fingerprint,
                      "status": "DISPATCHED", "ts": float(self.context.clock()),
                      "window_identity": identity}
            state.record_action(session_id, record)
            pending = self.recovery.begin(
                action_id, HostScope(host="dsh", conversation_id=session_id),
                window_identity=identity, fingerprint=fingerprint,
                route="uia" if params.get("element_id") or action in SEMANTIC_ACTIONS else "window_message")
            # Consume the handle before entering native code, including on errors.
            session.token = ""
            try:
                receipt = self.provider().dispatch(session.window, action, args,
                                                   observation=session.observation, expectation=expectation,
                                                   cancelled=self.context.request_cancelled,
                                                   return_observation=True)
            except Exception as exc:
                receipt = {"status": "UNKNOWN", "dispatched": None, "error": str(exc)}
            after = receipt.pop("_observation", None)
            status = receipt.get("status", "UNKNOWN")
            if status not in ("NOT_EXECUTED", "VERIFIED", "UNKNOWN", "FAILED"):
                status = "UNKNOWN"
            if status == "NOT_EXECUTED":
                self.recovery.mark_verified(
                    HostScope(host="dsh", conversation_id=session_id), action_id,
                    verification={"undispatched": True})
            else:
                self.recovery.mark_dispatched(
                    HostScope(host="dsh", conversation_id=session_id), action_id,
                    route=pending.route)
            route = str(receipt.get("route") or pending.route or "uia")
            mode = str(getattr(session.observation, "mode", "semantic") or "semantic")
            result.update(status=status, details={"receipt": receipt},
                          route=route, capability=route, mode=mode,
                          reason="OK" if status == "VERIFIED" else "UNKNOWN_REQUIRES_VERIFICATION",
                          reason_code="OK" if status == "VERIFIED" else "UNKNOWN_REQUIRES_VERIFICATION")
            result["error"] = str(receipt.get("error") or "")
            if status == "NOT_EXECUTED":
                result["code"] = receipt.get("code") if receipt.get("code") in (
                    "STALE_OBSERVATION", "BLOCKED_POLICY", "CANCELLED", "UNSUPPORTED_ACTION"
                ) else "DISPATCH_FAILED"
            if status == "FAILED":
                result["code"] = "VERIFICATION_FAILED"
            record.update(status=status, receipt={
                key: receipt[key] for key in ("status", "route", "dispatched", "code")
                if key in receipt
            })
            try:
                state.record_action(session_id, record)
                if status == "VERIFIED":
                    state.append_verified(session_id, record)
            except Exception as exc:
                result.update(status="UNKNOWN", code="WORKER_ERROR",
                              error="Action receipt could not be saved")
                result["details"]["journal_error"] = str(exc)
                return result
            try:
                payload = (self.publish(session_id, after, image=params.get("include_image") is True,
                                        elements=False, mode=mode, route=route,
                                        receipt_status=status)
                           if after is not None else
                           self.observe(session_id, image=params.get("include_image") is True,
                                        elements=False, mode=mode))
                result["observation"] = payload
            except Exception as exc:
                result["details"]["observation_error"] = str(exc)
            if status == "UNKNOWN" and expectation:
                verifier = params.get("verifier") or "internal_observation"
                if verifier not in _TRUSTED_RECOVERY_VERIFIERS:
                    verifier = "internal_observation"
                recovery = self.recovery.recover(
                    HostScope(host="dsh", conversation_id=session_id), action_id,
                    fresh_observation=result.get("observation"), expectation=expectation,
                    verifier=verifier, window_identity=identity)
                if recovery.get("status") == "VERIFIED":
                    status = "VERIFIED"
                    result.update(status="VERIFIED", reason="OK",
                                  reason_code="OK", code="OK")
                    record["status"] = "VERIFIED"
                    state.record_action(session_id, record)
                    state.append_verified(session_id, record)
                    self.recovery.mark_verified(
                        HostScope(host="dsh", conversation_id=session_id), action_id)
                elif recovery.get("code") == "RECOVERY_BOUND_EXCEEDED":
                    result["code"] = "RECOVERY_BOUND_EXCEEDED"
                    result["details"]["recovery_hint"] = recovery.get("reason")
            return result
        except CuaError as exc:
            return failure(exc.code, exc.message, exc.status)
        except Exception as exc:
            return failure("WORKER_ERROR", exc)

    def execute_batch(self, session_id: str, params: dict, result: dict) -> dict:
        """Execute at most five independently grounded, verifiable actions."""
        steps = params.get("steps")
        allowed = {"invoke", "set_value", "scroll", "click"}
        if not isinstance(steps, list) or not 1 <= len(steps) <= 5:
            return {**result, "code": "INVALID_PARAMETERS", "error": "Batch requires 1 to 5 steps"}
        for step in steps:
            if not isinstance(step, dict) or step.get("action") not in allowed or (
                not isinstance(step.get("semantic_target"), dict)
                or not isinstance(step.get("expectation"), dict) or not step["expectation"]
            ):
                return {**result, "code": "INVALID_PARAMETERS", "error": "Every step requires a semantic target and expectation"}
        session = self.session(session_id)
        token = params.get("observation_token") or params.get("frame_id")
        if not token or token != session.token:
            return {**result, "code": "STALE_OBSERVATION", "error": "Observe before starting a batch"}
        receipts = []
        observation = None
        for index, step in enumerate(steps):
            if self.context.request_cancelled():
                break
            if index:
                token = session.token
                if not token:
                    return {**result, "status": "UNKNOWN", "code": "STALE_OBSERVATION",
                            "error": "No fresh observation after previous step", "details": {"steps": receipts}}
            matches = self.match_elements(session_id, step["semantic_target"])
            if len(matches) != 1:
                return {**result, "status": "FAILED" if receipts else "NOT_EXECUTED",
                        "code": "STALE_OBSERVATION", "error": "Target is missing or ambiguous",
                        "details": {"steps": receipts, "stopped_at": index}}
            request = {key: step[key] for key in ("action", "value", "clicks", "expectation") if key in step}
            request.update(element_id=matches[0]["id"], observation_token=token,
                           action_id=f'{result["action_id"]}:{index}')
            receipt = self.execute(session_id, request)
            observation = receipt.get("observation")
            receipts.append({key: receipt.get(key) for key in ("action_id", "status", "code", "error")})
            if receipt["status"] != "VERIFIED":
                return {**result, "status": "UNKNOWN" if receipt["status"] == "UNKNOWN" else "FAILED",
                        "code": receipt["code"], "error": receipt["error"],
                        "details": {"steps": receipts, "stopped_at": index},
                        "observation": receipt.get("observation")}
        status = "VERIFIED" if len(receipts) == len(steps) else "UNKNOWN" if receipts else "NOT_EXECUTED"
        return {**result, "status": status, "details": {"steps": receipts}, "observation": observation}

    def match_elements(self, session_id: str, target: dict) -> list[dict]:
        if not isinstance(target, dict):
            return []
        session = self.session(session_id)
        if not session.observation:
            return []
        keys = {
            "automation_id": ("automation_id",),
            "name": ("name",),
            "control_type": ("control_type", "role"),
            "role": ("role",),
        }
        window = session.observation.window
        title = target.get("window_title")
        if title and str(title).casefold() != str(window.get("title") or "").casefold():
            return []
        app = target.get("app")
        if app:
            exe = str(window.get("exe") or "").replace("\\", "/").casefold()
            desired = str(app).replace("\\", "/").casefold()
            if not exe or (exe != desired and exe.rsplit("/", 1)[-1] != desired):
                return []
        criteria = [(names, str(target[key])) for key, names in keys.items() if target.get(key)]
        if not criteria:
            return []
        return [dict(element) for element in session.observation.elements
                if not element.get("sensitive") and not element.get("is_password")
                if all(any(str(element.get(name) or "") == expected for name in names)
                       for names, expected in criteria)]

    def skill_resolver(self, session_id: str):
        def resolve(target, **_kwargs):
            payload = self.observe(session_id, elements=False)
            matches = self.match_elements(session_id, target)
            if len(matches) != 1:
                return {"resolved": False, "reason": "Semantic target is missing or ambiguous"}
            element = matches[0]
            element_id = element.get("id") or element.get("element_id")
            if not element_id:
                return {"resolved": False, "reason": "Semantic target has no current ID"}
            return {"resolved": True, "element_id": str(element_id),
                    "observation_token": payload["token"], "element": element}
        return resolve

    def close(self):
        for session_id in self.sessions:
            self.context.lease.release(self.owner_prefix + ":" + session_id)
        self.sessions.clear()
        self.recovery.close()
        self.core.close()
        if self._owns_desktop and self.desktop is not None:
            self.desktop.close()
            self.desktop = None
