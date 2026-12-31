"""Shared contracts for the Rivulet CUA v1.1.1 worker protocol.

The JS bridge and the local Python worker both speak this schema. It is pure
stdlib so that unit tests can import it without a Windows desktop session.

Observation token
-----------------
``obs1.<base64url(json)>`` carries capture time, foreground window identity,
display layout and target region state. The local driver validates it immediately
before dispatch; expired or re-grounded tokens yield ``STALE_OBSERVATION`` with
a fresh observation attached (never a blind replay).

Action statuses
---------------
``NOT_EXECUTED`` -> ``DISPATCHED`` -> ``VERIFIED`` / ``UNKNOWN`` / ``FAILED``.
Returning a screenshot is never sufficient to claim ``VERIFIED``.
"""
from __future__ import annotations

import base64
import json
import math
import time
from dataclasses import dataclass
from typing import Any, Optional

PROTOCOL_VERSION = 1
SCHEMA_VERSION = "1.2.0"
CORE_VERSION = "1.5.3"
TOKEN_PREFIX = "obs1."

# Shared hybrid capability / routing vocabulary (mirrors
# rivulet.integrations.hybrid.contracts).
CAPABILITIES = frozenset(("dom", "uia", "region", "full", "unsupported"))
REASON_CODES = frozenset((
    "OK", "UNIQUE_STRUCTURED_TARGET", "STRUCTURED_AMBIGUOUS_LOCAL_VISION",
    "LOCAL_VISION_INSUFFICIENT_FULL_VISION", "FULL_VISION_ONLY_STRATEGY",
    "STRUCTURED_ONLY_STRATEGY", "UIA_INCOMPLETE", "CAPABILITY_UNAVAILABLE",
    "FOREGROUND_AUTHORIZATION_REQUIRED", "CROSS_APP_REAUTH_REQUIRED",
    "ORIGIN_NOT_AUTHORIZED", "BROWSER_CDP_UNAVAILABLE", "STALE_OBSERVATION",
    "WINDOW_CHANGED", "TOKEN_REQUIRED_FOR_VISUAL_ACTION", "UNSUPPORTED_ROUTE",
    "RECOVERY_BOUND_EXCEEDED", "UNKNOWN_REQUIRES_VERIFICATION", "CANCELLED",
))
OBSERVATION_MODES = frozenset(("semantic", "region", "full"))

LEGACY_ACTIONS = frozenset((
    "screenshot", "click", "right_click", "double_click", "move",
    "drag", "scroll", "type", "key",
))
INPUT_ACTIONS = LEGACY_ACTIONS - {"screenshot"}
OBSERVATION_ACTIONS = frozenset(("observe", "wait_for_change", "verify"))
ALL_ACTIONS = LEGACY_ACTIONS | OBSERVATION_ACTIONS

ACTION_STATUSES = frozenset(("NOT_EXECUTED", "DISPATCHED", "VERIFIED", "UNKNOWN", "FAILED"))
TERMINAL_STATUSES = frozenset(("VERIFIED", "UNKNOWN", "FAILED", "NOT_EXECUTED"))

ERROR_CODES = frozenset((
    "STALE_OBSERVATION", "INVALID_PARAMETERS", "UNSUPPORTED_ACTION",
    "LEASE_HELD", "LEASE_PAUSED", "BLOCKED_POLICY", "CANCELLED",
    "TIMEOUT", "VERIFICATION_FAILED", "DISPATCH_FAILED", "WORKER_ERROR",
    "ATTACHMENT_FAILED", "SKILL_INVALID", "RECORDING_ACTIVE",
    "FFMPEG_UNAVAILABLE", "NO_DESKTOP", "UNSUPPORTED_ROUTE",
    "FOREGROUND_AUTHORIZATION_REQUIRED", "CROSS_APP_REAUTH_REQUIRED",
    "ORIGIN_NOT_AUTHORIZED", "BROWSER_CDP_UNAVAILABLE",
    "CAPABILITY_UNAVAILABLE", "TOKEN_REQUIRED_FOR_VISUAL_ACTION",
    "UNKNOWN_REQUIRES_VERIFICATION", "RECOVERY_BOUND_EXCEEDED",
    "VERSION_MISMATCH",
))

OBSERVATION_TTL_S = 15.0
DEFAULT_HEARTBEAT_S = 5.0
DEFAULT_REQUEST_TIMEOUT_S = 60.0
MAX_TEXT_LENGTH = 10000
MAX_SCROLL_CLICKS = 20
MAX_FRAME_BYTES = 16 * 1024 * 1024


class CuaError(Exception):
    """Structured error with a stable machine-readable code."""

    def __init__(self, code: str, message: str, *, details: Optional[dict] = None,
                 status: str = "FAILED"):
        if code not in ERROR_CODES:
            code = "WORKER_ERROR"
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.status = status if status in ACTION_STATUSES else "FAILED"

    def to_dict(self) -> dict:
        return {"code": self.code, "error": self.message, "status": self.status,
                "details": self.details}


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def make_observation_token(*, window: Optional[dict] = None,
                           display: Optional[dict] = None,
                           region: Optional[dict] = None,
                           seq: int = 0,
                           ts: Optional[float] = None) -> str:
    """Encode an observation token describing the exact grounding context."""
    payload = {
        "v": PROTOCOL_VERSION,
        "id": f"obs_{int((ts or time.time()) * 1000)}_{seq}",
        "ts": round(float(ts if ts is not None else time.time()), 6),
        "win": dict(window or {}),
        "disp": dict(display or {}),
        "region": dict(region or {}),
        "seq": int(seq),
    }
    return TOKEN_PREFIX + _b64url_encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True,
                   ensure_ascii=False).encode("utf-8"))


def decode_observation_token(token: Any) -> Optional[dict]:
    """Decode an observation token, returning ``None`` when malformed."""
    if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX):
        return None
    try:
        data = json.loads(_b64url_decode(token[len(TOKEN_PREFIX):]).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("v") != PROTOCOL_VERSION:
        return None
    if not isinstance(data.get("ts"), (int, float)) or not isinstance(data.get("id"), str):
        return None
    return data


def verify_observation_token(token: Any, current: dict, *,
                             ttl_s: float = OBSERVATION_TTL_S,
                             now: Optional[float] = None) -> tuple[bool, str]:
    """Validate freshness, window identity, display layout and target region.

    ``current`` accepts the same keys as the token payload (``win``, ``disp``,
    ``region``). An unverifiable current context fails closed.
    """
    decoded = decode_observation_token(token)
    if decoded is None:
        return False, "INVALID_OBSERVATION_TOKEN"
    now = float(now if now is not None else time.time())
    age = now - float(decoded["ts"])
    if age < -1.0 or age > ttl_s:
        return False, "STALE_OBSERVATION"
    win, cur_win = decoded.get("win") or {}, current.get("win") or {}
    if cur_win:
        for key in ("hwnd", "pid", "created", "exe"):
            if win.get(key) not in (None, "") and cur_win.get(key) not in (None, ""):
                if win.get(key) != cur_win.get(key):
                    return False, "WINDOW_CHANGED"
    disp, cur_disp = decoded.get("disp") or {}, current.get("disp") or {}
    if cur_disp:
        for key in ("phys_width", "phys_height", "monitors", "left", "top"):
            if disp.get(key) is not None and cur_disp.get(key) is not None:
                if disp.get(key) != cur_disp.get(key):
                    return False, "DISPLAY_CHANGED"
    region, cur_region = decoded.get("region") or {}, current.get("region") or {}
    if cur_region:
        for key in ("width", "height", "phys_width", "phys_height"):
            if region.get(key) is not None and cur_region.get(key) is not None:
                if region.get(key) != cur_region.get(key):
                    return False, "TARGET_REGION_CHANGED"
    return True, "OK"


def _finite_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CuaError("INVALID_PARAMETERS", f"{name} 必须为有限数字")
    number = float(value)
    if not math.isfinite(number):
        raise CuaError("INVALID_PARAMETERS", f"{name} 必须为有限数字")
    return number


def _coordinate(value: Any, name: str, limit: int, space: str = "frame") -> float:
    number = _finite_number(value, name)
    if space == "norm1000":
        if not 0 <= number <= 1000:
            raise CuaError("INVALID_PARAMETERS", f"{name} must be in 0..1000")
        return number * max(0, limit - 1) / 1000
    if space != "frame":
        raise CuaError("INVALID_PARAMETERS", "coord_space must be frame or norm1000")
    if not 0 <= number < limit:
        raise CuaError("INVALID_PARAMETERS", f"{name} 超出最近截图范围 (0..{limit - 1})")
    return number


def validate_action_params(action: str, params: dict,
                           frame: Optional[dict] = None, *,
                           blocked_combos=None) -> dict:
    """Validate runtime parameters per action and normalize to executor args.

    Returns ``{"action": canonical_action, "args": {...}}``.
    """
    if action not in ALL_ACTIONS:
        raise CuaError("UNSUPPORTED_ACTION", f"不支持的桌面动作: {action}")
    params = dict(params or {})
    if action in OBSERVATION_ACTIONS:
        if action == "wait_for_change":
            timeout = params.get("timeout_s", 5.0)
            if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) \
                    or not math.isfinite(timeout) or not 0.1 <= float(timeout) <= 60.0:
                raise CuaError("INVALID_PARAMETERS", "timeout_s 必须在 0.1 到 60 秒之间")
            threshold = params.get("threshold", 0.01)
            if not isinstance(threshold, (int, float)) or isinstance(threshold, bool) \
                    or not math.isfinite(threshold) or not 0.0 <= float(threshold) <= 1.0:
                raise CuaError("INVALID_PARAMETERS", "threshold 必须在 0 到 1 之间")
            return {"action": action, "args": {"timeout_s": float(timeout),
                                               "threshold": float(threshold),
                                               "baseline_token": params.get("baseline_token")}}
        if action == "verify":
            expectation = params.get("expectation")
            if expectation is not None and not isinstance(expectation, dict):
                raise CuaError("INVALID_PARAMETERS", "expectation 必须是对象")
            return {"action": action, "args": {"expectation": expectation or {}}}
        mode = params.get("mode", "semantic" if action == "observe" else "full"
                          if action == "screenshot" else "region" if params.get("region") else "full")
        if mode not in OBSERVATION_MODES:
            raise CuaError("INVALID_PARAMETERS", "mode must be semantic, region or full")
        region = params.get("region")
        wants_image = bool(params.get("include_image") or params.get("visual_localization")
                           or action == "screenshot" or mode in ("region", "full"))
        if mode == "region" and not region:
            raise CuaError("INVALID_PARAMETERS", "region mode requires a region")
        if mode == "semantic" and wants_image:
            mode = "region" if region else "full"
        return {"action": action, "args": {
            "region": region, "mode": mode, "include_image": wants_image,
            "screenshot": bool(params.get("screenshot") or action == "screenshot"),
            "visual_localization": bool(params.get("visual_localization")),
        }}

    if action == "screenshot":
        return {"action": action, "args": {"mode": "full", "include_image": True}}

    frame = frame or {}
    width, height = int(frame.get("width") or 0), int(frame.get("height") or 0)
    phys_width, phys_height = int(frame.get("phys_width") or 0), int(frame.get("phys_height") or 0)
    if min(width, height, phys_width, phys_height) <= 0:
        raise CuaError("INVALID_PARAMETERS", "缺少有效的截图尺寸，请先观察桌面")

    args: dict[str, Any] = {}
    if action in {"click", "right_click", "double_click", "move", "scroll"}:
        args["x"] = _coordinate(params.get("x"), "x", width, params.get("coord_space", "frame"))
        args["y"] = _coordinate(params.get("y"), "y", height, params.get("coord_space", "frame"))
    elif action == "drag":
        for key, limit in (("x1", width), ("y1", height), ("x2", width), ("y2", height)):
            args[key] = _coordinate(params.get(key), key, limit, params.get("coord_space", "frame"))
    if action in {"right_click", "double_click"}:
        args.update(button="right" if action == "right_click" else "left",
                    clicks=2 if action == "double_click" else 1)
        action = "click"
    if action == "scroll":
        clicks = params.get("clicks")
        if type(clicks) is not int or clicks == 0 or not -MAX_SCROLL_CLICKS <= clicks <= MAX_SCROLL_CLICKS:
            raise CuaError("INVALID_PARAMETERS",
                           f"滚动量必须为 -{MAX_SCROLL_CLICKS} 到 {MAX_SCROLL_CLICKS} 的非零整数")
        args["clicks"] = clicks
    if action in {"type", "key"}:
        key = "text" if action == "type" else "keys"
        value = params.get(key)
        if not isinstance(value, str) or not value or len(value) > MAX_TEXT_LENGTH:
            raise CuaError("INVALID_PARAMETERS", f"{key} 为空或超过 {MAX_TEXT_LENGTH} 字符")
        if action == "type" and any(ord(c) < 32 and c not in "\t" for c in value):
            raise CuaError("INVALID_PARAMETERS", "text 包含不允许的控制字符")
        if action == "key":
            from rivulet.vision.key_policy import check_combo
            chord, reason = check_combo(value, blocked_combos)
            if reason:
                raise CuaError("BLOCKED_POLICY", reason, status="NOT_EXECUTED")
            args["keys"] = chord
        else:
            args["text"] = value
    return {"action": action, "args": args}


@dataclass(frozen=True)
class SkillStep:
    """A semantic step in a validated Rivulet Teach skill."""
    action: str
    target: dict
    precondition: list[str]
    postcondition: list[str]
    evidence: list[dict]
    confidence: float
    observed: bool = True
    parameters: dict | None = None


def validate_skill(skill: dict) -> list[str]:
    """Validate a Teach skill document; return a list of problems (empty = valid)."""
    problems: list[str] = []
    if not isinstance(skill, dict):
        return ["skill must be an object"]
    for field in ("id", "version", "parameters", "preconditions", "steps",
                  "postconditions", "recovery", "evidence", "status"):
        if field not in skill:
            problems.append(f"missing field: {field}")
    if not isinstance(skill.get("id"), str) or not skill["id"].strip():
        problems.append("id must be a non-empty string")
    if isinstance(skill.get("version"), int) and skill["version"] >= 1:
        pass
    else:
        problems.append("version must be a positive integer")
    if skill.get("status") not in {"draft", "validated", "disabled"}:
        problems.append("status must be draft, validated or disabled")
    steps = skill.get("steps")
    if not isinstance(steps, list) or not steps:
        problems.append("steps must be a non-empty list")
    else:
        for index, step in enumerate(steps):
            if not isinstance(step, dict):
                problems.append(f"step {index} must be an object")
                continue
            if step.get("action") not in {"click", "right_click", "double_click",
                                          "move", "drag", "scroll", "type", "key", "verify"}:
                problems.append(f"step {index} has unsupported action")
            if not isinstance(step.get("target"), dict):
                problems.append(f"step {index} needs a semantic target")
            if not isinstance(step.get("confidence"), (int, float)) or not 0 <= float(step["confidence"]) <= 1:
                problems.append(f"step {index} confidence must be in 0..1")
            if not isinstance(step.get("evidence"), list):
                problems.append(f"step {index} needs an evidence list")
    for field in ("parameters", "preconditions", "postconditions", "recovery", "evidence"):
        if field in skill and not isinstance(skill[field], (dict, list)):
            problems.append(f"{field} must be an object or list")
    return problems
