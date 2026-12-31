"""Shared CUA Core contracts (Rivulet 1.5.3).

This module is the single source of truth for runtime observation, target,
action, routing decision, receipt and redaction types used by both the native
agent loop and the DSH plugin. It is pure stdlib: it MUST NOT depend on Qt,
DSH, experiments, INTENTS, fixtures, LocalPlanner or oracle.

``to_log_dict()`` on every contract type is strictly redacted: it emits only
image byte counts / sha256 digests, hashed text values and lengths. Real input
text, credentials, screenshots and base64 image bytes never appear.
"""
from __future__ import annotations

import hashlib
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator, Optional

__all__ = [
    # Frozen Round 01 experiment-compatible contracts
    "TIMING_KEYS", "Observation", "Action", "Receipt", "TimingAccumulator",
    "hash_text", "hash_bytes", "redact_structure",
    # Shared 1.5.3 CUA Core contracts
    "CAPABILITIES", "REASON_CODES", "OBSERVATION_MODES", "RECEIPT_STATES",
    "DISPATCH_LIFECYCLES", "HostScope", "ObservationRequest", "GroundedTarget",
    "UnifiedReceipt", "PendingReceipt", "ObservationMetrics", "CoreError",
]

TIMING_KEYS: tuple[str, ...] = (
    "capture", "encode", "helper_spawn_ipc", "uia_walk", "dom_query",
    "model_request", "model_response", "dispatch", "verify", "approval",
    "recovery", "total",
)

# Explicit capability vocabulary used by router and host receipts.
CAPABILITIES: frozenset[str] = frozenset((
    "dom", "uia", "region", "full", "unsupported",
))
OBSERVATION_MODES: frozenset[str] = frozenset(("semantic", "region", "full"))
RECEIPT_STATES: frozenset[str] = frozenset((
    "NOT_EXECUTED", "DISPATCHED", "VERIFIED", "UNKNOWN", "FAILED",
))
# Distinguish undispatched / dispatched-unknown / verified lifecycles (T4).
DISPATCH_LIFECYCLES: frozenset[str] = frozenset((
    "UNDISPATCHED", "DISPATCHED_UNKNOWN", "VERIFIED",
))

# Stable, local rule reason codes. Model self-reported confidence is never a
# calibrated probability and never appears here.
REASON_CODES: frozenset[str] = frozenset((
    "OK",
    "UNIQUE_STRUCTURED_TARGET",
    "STRUCTURED_AMBIGUOUS_LOCAL_VISION",
    "LOCAL_VISION_INSUFFICIENT_FULL_VISION",
    "FULL_VISION_ONLY_STRATEGY",
    "STRUCTURED_ONLY_STRATEGY",
    "UIA_INCOMPLETE",
    "CAPABILITY_UNAVAILABLE",
    "FOREGROUND_AUTHORIZATION_REQUIRED",
    "CROSS_APP_REAUTH_REQUIRED",
    "ORIGIN_NOT_AUTHORIZED",
    "BROWSER_CDP_UNAVAILABLE",
    "STALE_OBSERVATION",
    "WINDOW_CHANGED",
    "TOKEN_REQUIRED_FOR_VISUAL_ACTION",
    "UNSUPPORTED_ROUTE",
    "RECOVERY_BOUND_EXCEEDED",
    "UNKNOWN_REQUIRES_VERIFICATION",
    "CANCELLED",
))

# Structural identifiers / machine codes that are safe to keep verbatim.
SAFE_STR_KEYS: frozenset[str] = frozenset((
    "run_id", "session_id", "action_id", "action", "mode", "route",
    "route_reason", "reason_code", "capability", "dispatch_status", "result",
    "error_code", "kind", "role", "app", "strategy", "task_id", "oracle_key",
    "unit", "status", "code", "pattern", "control_type", "automation_id", "id",
    "host", "conversation_id", "lifecycle", "verifier",
))

_SECRET_RE = re.compile(
    r"(?i)(?:api[_-]?key|token|secret|password|passwd|authorization|bearer)"
    r"\s*[:=]\s*\S+"
    r"|(?:sk-[A-Za-z0-9_\-]{8,})"
    r"|(?:Bearer\s+[A-Za-z0-9._\-]+)"
    r"|(?:://[^:/@\s]+:[^@/\s]+@)"
)


def hash_text(text: str) -> dict[str, Any]:
    """Return only the sha256 digest and length of a text value."""
    raw = str(text).encode("utf-8")
    return {"sha256": hashlib.sha256(raw).hexdigest(), "len": len(str(text))}


def hash_bytes(data: Optional[bytes]) -> dict[str, int | str]:
    """Return only the byte length and sha256 digest of binary/image data."""
    raw = bytes(data) if data is not None else b""
    return {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def _strip_secrets(text: str) -> str:
    return _SECRET_RE.sub("[REDACTED]", text)


def redact_structure(value: Any, *, key: Optional[str] = None, depth: int = 0) -> Any:
    """Recursively replace any text value with its sha256 digest and length."""
    if depth > 10:
        return {"sha256": hashlib.sha256(repr(value).encode("utf-8")).hexdigest(), "truncated": True}
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, bytes):
        return hash_bytes(value)
    if isinstance(value, str):
        if key in SAFE_STR_KEYS:
            return _strip_secrets(value)
        return hash_text(value)
    if isinstance(value, dict):
        return {str(k): redact_structure(v, key=str(k), depth=depth + 1)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_structure(item, key=key, depth=depth + 1) for item in value]
    return hash_text(repr(value))


def _zero_timings() -> dict[str, int]:
    return {key: 0 for key in TIMING_KEYS}


@dataclass
class Observation:
    """Structured / region / full observation handle (CONTRACT.md v1)."""

    run_id: str = ""
    session_id: str = ""
    window: dict[str, Any] = field(default_factory=dict)
    revision: int = 0
    timestamp_ns: int = 0
    monotonic_ns: int = 0
    mode: str = "semantic"
    dom_candidates: list[dict[str, Any]] = field(default_factory=list)
    uia_candidates: list[dict[str, Any]] = field(default_factory=list)
    image: Optional[bytes] = None
    image_width: int = 0
    image_height: int = 0
    phys_width: int = 0
    phys_height: int = 0
    crop: Optional[dict[str, Any]] = None
    uia_available: bool = False
    uia_complete: bool = False
    ambiguous: bool = False
    token: str = ""
    visual_available: bool = True
    timings_ns: dict[str, int] = field(default_factory=_zero_timings)

    def to_log_dict(self) -> dict[str, Any]:
        image_info = hash_bytes(self.image)
        return {
            "run_id": _strip_secrets(self.run_id),
            "session_id": _strip_secrets(self.session_id),
            "window": redact_structure(self.window),
            "revision": int(self.revision),
            "timestamp_ns": int(self.timestamp_ns),
            "monotonic_ns": int(self.monotonic_ns),
            "mode": _strip_secrets(self.mode),
            "dom_candidate_count": len(self.dom_candidates),
            "dom_candidates": [redact_structure(c) for c in self.dom_candidates],
            "uia_candidate_count": len(self.uia_candidates),
            "uia_candidates": [redact_structure(c) for c in self.uia_candidates],
            "image": None,
            "image_bytes": image_info["bytes"],
            "image_sha256": image_info["sha256"],
            "image_width": int(self.image_width),
            "image_height": int(self.image_height),
            "phys_width": int(self.phys_width),
            "phys_height": int(self.phys_height),
            "crop": redact_structure(self.crop) if self.crop is not None else None,
            "uia_available": bool(self.uia_available),
            "uia_complete": bool(self.uia_complete),
            "ambiguous": bool(self.ambiguous),
            "visual_available": bool(self.visual_available),
            "token": hash_text(self.token) if self.token else None,
            "timings_ns": {str(k): int(v) for k, v in self.timings_ns.items()},
        }


@dataclass
class Action:
    """Grounded action proposal (CONTRACT.md v1)."""

    action_id: str = ""
    run_id: str = ""
    session_id: str = ""
    action: str = ""
    target: dict[str, Any] = field(default_factory=dict)
    route: str = "unsupported"
    args: dict[str, Any] = field(default_factory=dict)
    precondition: dict[str, Any] = field(default_factory=dict)
    postcondition: dict[str, Any] = field(default_factory=dict)
    created_ns: int = 0

    def to_log_dict(self) -> dict[str, Any]:
        return {
            "action_id": _strip_secrets(self.action_id),
            "run_id": _strip_secrets(self.run_id),
            "session_id": _strip_secrets(self.session_id),
            "action": _strip_secrets(self.action),
            "target": redact_structure(self.target),
            "route": _strip_secrets(self.route),
            "args": redact_structure(self.args),
            "precondition": redact_structure(self.precondition),
            "postcondition": redact_structure(self.postcondition),
            "created_ns": int(self.created_ns),
        }


@dataclass
class Receipt:
    """Durable action receipt (CONTRACT.md v1)."""

    action_id: str = ""
    run_id: str = ""
    session_id: str = ""
    revision: int = 0
    route: str = "unsupported"
    route_reason: str = ""
    dispatch_status: str = "NOT_EXECUTED"
    verification: dict[str, Any] = field(default_factory=dict)
    unknown: bool = False
    timings_ns: dict[str, int] = field(default_factory=_zero_timings)
    image_bytes: int = 0
    model_calls: int = 0
    tokens: dict[str, int] = field(default_factory=dict)
    result: str = "FAILED"
    error_code: str = ""

    def to_log_dict(self) -> dict[str, Any]:
        return {
            "action_id": _strip_secrets(self.action_id),
            "run_id": _strip_secrets(self.run_id),
            "session_id": _strip_secrets(self.session_id),
            "revision": int(self.revision),
            "route": _strip_secrets(self.route),
            "route_reason": _strip_secrets(self.route_reason),
            "dispatch_status": _strip_secrets(self.dispatch_status),
            "verification": redact_structure(self.verification),
            "unknown": bool(self.unknown),
            "timings_ns": {str(k): int(v) for k, v in self.timings_ns.items()},
            "image_bytes": int(self.image_bytes),
            "model_calls": int(self.model_calls),
            "tokens": {str(k): int(v) for k, v in self.tokens.items()},
            "result": _strip_secrets(self.result),
            "error_code": _strip_secrets(self.error_code),
        }


class TimingAccumulator:
    """Monotonic nanosecond segment timer for observation/dispatch/verification."""

    def __init__(self) -> None:
        self.timings_ns: dict[str, int] = _zero_timings()
        self._active: dict[str, int] = {}
        self._origin_ns: Optional[int] = None

    def start(self, segment: str = "total") -> None:
        now = time.monotonic_ns()
        if segment == "total" and self._origin_ns is None:
            self._origin_ns = now
        self._active.setdefault(segment, now)

    def stop(self, segment: str = "total") -> int:
        started = self._active.pop(segment, None)
        if started is None:
            return 0
        elapsed = max(0, time.monotonic_ns() - started)
        self.timings_ns[segment] = self.timings_ns.get(segment, 0) + elapsed
        return self.timings_ns[segment]

    def add(self, segment: str, ns: int) -> None:
        self.timings_ns[segment] = self.timings_ns.get(segment, 0) + max(0, int(ns))

    def elapsed_ns(self) -> int:
        if self._origin_ns is None:
            return sum(self.timings_ns.values())
        return max(0, time.monotonic_ns() - self._origin_ns)

    @contextmanager
    def measure(self, segment: str) -> Iterator[None]:
        self.start(segment)
        try:
            yield
        finally:
            self.stop(segment)

    def snapshot(self) -> dict[str, int]:
        result = _zero_timings()
        result.update({str(k): int(v) for k, v in self.timings_ns.items()})
        return result


class CoreError(Exception):
    """Structured Core error carrying a stable machine-readable reason code."""

    def __init__(self, code: str, message: str, *, status: str = "NOT_EXECUTED",
                 details: Optional[dict] = None):
        super().__init__(message)
        self.code = code if code in REASON_CODES or code in {
            "INVALID_PARAMETERS", "UNSUPPORTED_ACTION", "LEASE_HELD", "LEASE_PAUSED",
            "BLOCKED_POLICY", "TIMEOUT", "VERIFICATION_FAILED", "DISPATCH_FAILED",
            "WORKER_ERROR", "NO_DESKTOP", "SKILL_INVALID", "RECORDING_ACTIVE",
            "FFMPEG_UNAVAILABLE", "RECOVERY_BOUND_EXCEEDED",
        } else "WORKER_ERROR"
        self.message = message
        self.status = status if status in RECEIPT_STATES else "NOT_EXECUTED"
        self.details = details or {}

    def to_dict(self) -> dict:
        return {"code": self.code, "error": self.message, "status": self.status,
                "details": self.details}


@dataclass(frozen=True)
class HostScope:
    """Isolation key for tokens, authorization and pending actions.

    Authorization is never shared across hosts or conversations.
    """

    host: str = "native"
    conversation_id: str = ""
    run_id: str = ""

    @property
    def key(self) -> str:
        return f"{_strip_secrets(self.host)}:{_strip_secrets(self.conversation_id)}:{_strip_secrets(self.run_id)}"

    def to_dict(self) -> dict:
        return {"host": _strip_secrets(self.host),
                "conversation_id": _strip_secrets(self.conversation_id),
                "run_id": _strip_secrets(self.run_id)}


@dataclass(frozen=True)
class ObservationRequest:
    """Explicit observation intent; images are only encoded when requested."""

    mode: str = "semantic"
    include_image: bool = False
    screenshot: bool = False
    visual_localization: bool = False
    region: Optional[dict] = None
    purpose: str = ""

    def __post_init__(self) -> None:
        if self.mode not in OBSERVATION_MODES:
            raise CoreError("INVALID_PARAMETERS", f"Invalid observation mode: {self.mode}")

    @property
    def requires_image(self) -> bool:
        return bool(self.include_image or self.screenshot or self.visual_localization
                    or self.mode in ("region", "full"))


@dataclass(frozen=True)
class GroundedTarget:
    """Stable semantic target with optional visual anchor and candidates."""

    kind: str = "unsupported"  # dom | uia | region | full | unsupported
    id: str = ""
    selector: str = ""
    name: str = ""
    role: str = ""
    automation_id: str = ""
    bounds: Optional[dict] = None
    roi: Optional[dict] = None
    coordinate_hint: Optional[dict] = None
    confidence: Optional[float] = None  # model-reported; never used as calibration
    requires_foreground: bool = False
    visual_unavailable: bool = False
    window_title: str = ""
    app: str = ""
    origin: str = ""
    url: str = ""

    def to_dict(self) -> dict:
        return redact_structure({
            "kind": self.kind, "id": self.id, "selector": self.selector,
            "name": self.name, "role": self.role, "automation_id": self.automation_id,
            "bounds": self.bounds, "roi": self.roi,
            "coordinate_hint": self.coordinate_hint,
            "requires_foreground": self.requires_foreground,
            "window_title": self.window_title, "app": self.app,
            "origin": self.origin, "url": self.url,
        })


@dataclass
class PendingReceipt:
    """Explicit lifecycle record for one dispatched action attempt."""

    action_id: str
    scope: HostScope
    window_identity: list[Any] = field(default_factory=list)
    fingerprint: str = ""
    lifecycle: str = "UNDISPATCHED"
    dispatched: bool = False
    attempts: int = 0
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    route: str = "unsupported"
    reason_code: str = ""
    verification: dict[str, Any] = field(default_factory=dict)
    recovery_count: int = 0
    error: str = ""

    def to_log_dict(self) -> dict:
        return {"action_id": _strip_secrets(self.action_id),
                "scope": self.scope.to_dict(),
                "window_identity": redact_structure(self.window_identity),
                "fingerprint": _strip_secrets(self.fingerprint),
                "lifecycle": _strip_secrets(self.lifecycle),
                "dispatched": bool(self.dispatched),
                "attempts": int(self.attempts),
                "created_at": float(self.created_at),
                "updated_at": float(self.updated_at),
                "route": _strip_secrets(self.route),
                "reason_code": _strip_secrets(self.reason_code),
                "verification": redact_structure(self.verification),
                "recovery_count": int(self.recovery_count),
                "error": _strip_secrets(self.error)}


@dataclass
class ObservationMetrics:
    """Single real observation record; never stores raw text or pixels."""

    total_ms: float = 0.0
    route: str = "unsupported"
    reason_code: str = ""
    mode: str = "semantic"
    capability: str = "unsupported"
    image_bytes: int = 0
    receipt_status: str = "NOT_EXECUTED"
    window_identity: list[Any] = field(default_factory=list)

    def to_log_dict(self) -> dict:
        return {"total_ms": round(float(self.total_ms), 3),
                "route": _strip_secrets(self.route),
                "reason_code": _strip_secrets(self.reason_code),
                "mode": _strip_secrets(self.mode),
                "capability": _strip_secrets(self.capability),
                "image_bytes": int(self.image_bytes),
                "receipt_status": _strip_secrets(self.receipt_status),
                "window_identity": redact_structure(self.window_identity)}


@dataclass
class UnifiedReceipt:
    """Host-independent receipt returned by the shared CUA Service.

    Never embeds image bytes in a pure semantic response.
    """

    status: str = "NOT_EXECUTED"
    code: str = "OK"
    error: str = ""
    route: str = "unsupported"
    reason: str = ""
    reason_code: str = ""
    mode: str = "semantic"
    capability: str = "unsupported"
    lifecycle: str = "UNDISPATCHED"
    action: str = ""
    action_id: str = ""
    token: str = ""
    frame: Optional[dict] = None
    image: Optional[str] = None
    observation: Optional[dict] = None
    details: dict[str, Any] = field(default_factory=dict)
    metrics: Optional[ObservationMetrics | dict] = None
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict:
        """Wire-safe representation (redacted metrics; no original image)."""
        out = {
            "status": self.status, "code": self.code, "error": self.error,
            "route": self.route, "reason": self.reason,
            "reason_code": self.reason_code, "mode": self.mode,
            "capability": self.capability, "lifecycle": self.lifecycle,
            "action": self.action, "action_id": self.action_id,
            "observation_token": self.token or None,
            "frame": self.frame, "observation": self.observation,
            "details": self.details, "elapsed_ms": round(float(self.elapsed_ms), 3),
        }
        if self.image is not None:
            out["image"] = self.image
        if self.metrics is not None:
            # The shared service keeps already-redacted metric snapshots.
            out["metrics"] = (self.metrics.to_log_dict() if isinstance(self.metrics, ObservationMetrics)
                              else dict(self.metrics))
        return out
