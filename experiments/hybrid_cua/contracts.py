"""Frozen Round 01 CUA experiment data contracts.

Field names and types follow ``experiments/hybrid_cua/CONTRACT.md`` exactly.
``to_log_dict()`` on every contract type is strictly redacted: it emits only
image byte counts / image sha256 digests, hashed text values, and lengths.
Real input text, credentials, screenshots and base64 image bytes never appear.
"""
from __future__ import annotations

import hashlib
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator

__all__ = [
    "TIMING_KEYS", "Observation", "Action", "Receipt", "TimingAccumulator",
    "hash_text", "hash_bytes", "redact_structure",
]

TIMING_KEYS: tuple[str, ...] = (
    "capture", "encode", "helper_spawn_ipc", "uia_walk", "dom_query",
    "model_request", "model_response", "dispatch", "verify", "approval",
    "recovery", "total",
)

# Structural identifiers / machine codes that are safe to keep verbatim.
SAFE_STR_KEYS: frozenset[str] = frozenset((
    "run_id", "session_id", "action_id", "action", "mode", "route",
    "route_reason", "dispatch_status", "result", "error_code", "kind",
    "role", "app", "strategy", "task_id", "oracle_key", "unit", "status",
    "code", "pattern", "control_type", "automation_id", "id",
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


def hash_bytes(data: bytes | None) -> dict[str, int | str]:
    """Return only the byte length and sha256 digest of binary/image data."""
    raw = bytes(data) if data is not None else b""
    return {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def _strip_secrets(text: str) -> str:
    return _SECRET_RE.sub("[REDACTED]", text)


def redact_structure(value: Any, *, key: str | None = None, depth: int = 0) -> Any:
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
    image: bytes | None = None
    image_width: int = 0
    image_height: int = 0
    phys_width: int = 0
    phys_height: int = 0
    crop: dict[str, Any] | None = None
    uia_available: bool = False
    uia_complete: bool = False
    ambiguous: bool = False
    token: str = ""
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
        self._origin_ns: int | None = None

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
