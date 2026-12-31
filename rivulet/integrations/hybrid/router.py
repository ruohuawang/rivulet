"""Shared local-rule hybrid router (Rivulet 1.5.3 CUA Core, Task T1).

Every decision is a pure function of deterministic local signals: strategy,
authorization state, candidate counts, pattern support, UIA completeness,
available capabilities and observation freshness. Model self-reported
confidence is never read or interpreted as a calibrated probability.

Authorization is delegated to the supplied ``authorization`` object:
    is_authorized(window) -> bool
    bind_page(origin, url) -> bool | dict
    require_cross_app() -> bool        (alias: authorize_cross_app())

No imports from Qt, DSH, experiments, INTENTS, fixtures, LocalPlanner or oracle.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional

try:
    from rivulet.kernel.task_grants import normalize_origin
except ImportError:  # pragma: no cover - pure fallback for isolated imports
    from urllib.parse import urlsplit

    def normalize_origin(raw: str) -> str:
        text = str(raw or "").strip()
        if not text:
            return ""
        parts = urlsplit(text if "://" in text else "http://" + text)
        if not parts.netloc:
            return ""
        return f"{parts.scheme.lower()}://{parts.netloc.lower()}"

__all__ = [
    "HybridRouter", "RouteDecision", "UnsupportedRoute",
    "CapabilityRouter", "select_capability",
    "ROUTES", "STRATEGIES", "REASON_CODE_MAP",
]

ROUTES = frozenset({"dom", "uia", "region", "full", "unsupported"})
STRATEGIES = frozenset({"V", "S", "H", "A"})

BACKGROUND_ROUTES = frozenset({"dom", "uia", "region", "full"})
BROWSER_DOMAIN = "browser"
DESKTOP_DOMAIN = "desktop"

_ACTION_PATTERNS = {
    "click": "InvokePattern",
    "invoke": "InvokePattern",
    "set_value": "ValuePattern",
    "fill": "ValuePattern",
    "scroll": "ScrollPattern",
}


class UnsupportedRoute(Exception):
    """Explicit failure when no supported background route exists.

    Never silently fall back to another route when the target does not support
    background execution; request foreground authorization instead.
    """

    def __init__(self, decision: "RouteDecision", message: str = ""):
        self.decision = decision
        self.route = "unsupported"
        self.code = decision.error_code or "UNSUPPORTED_ROUTE"
        self.requires_foreground_authorization = bool(decision.request_foreground_authorization)
        super().__init__(message or decision.reason or self.code)


@dataclass(frozen=True)
class RouteDecision:
    route: str
    strategy: str
    reason: str
    requires_reauth: bool = False
    dispatch_allowed: bool = True
    uncertain: bool = False
    request_foreground_authorization: bool = False
    error_code: str = ""
    result: str = "OK"
    roi: Optional[dict] = None
    include_image: bool = False
    structured_candidates: bool = False
    details: dict = field(default_factory=dict)

    @property
    def route_reason(self) -> str:
        return self.reason

    @property
    def capability(self) -> str:
        return self.route if self.route in ROUTES else "unsupported"

    @property
    def reason_code(self) -> str:
        """:class:`~rivulet.integrations.hybrid.contracts.REASON_CODES` member."""
        if self.error_code in REASON_CODE_MAP:
            return REASON_CODE_MAP[self.error_code]
        if self.result == "BLOCKED":
            return "STALE_OBSERVATION" if self.error_code == "STALE_OBSERVATION" else "CROSS_APP_REAUTH_REQUIRED"
        if self.result == "CANCELLED":
            return "CANCELLED"
        return "OK" if self.route != "unsupported" else "CAPABILITY_UNAVAILABLE"

    @property
    def unsupported(self) -> bool:
        return self.route == "unsupported"

    def raise_if_unsupported(self) -> "RouteDecision":
        if self.route == "unsupported":
            raise UnsupportedRoute(self)
        return self

    def to_dict(self) -> dict:
        return {
            "route": self.route,
            "route_reason": self.reason,
            "strategy": self.strategy,
            "requires_reauth": self.requires_reauth,
            "dispatch_allowed": self.dispatch_allowed,
            "uncertain": self.uncertain,
            "request_foreground_authorization": self.request_foreground_authorization,
            "error_code": self.error_code,
            "result": self.result,
            "roi": dict(self.roi) if self.roi else None,
            "include_image": self.include_image,
            "structured_candidates": self.structured_candidates,
            "details": dict(self.details),
        }


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _normalized_origin(raw: Any) -> str:
    try:
        return normalize_origin(str(raw or ""))
    except (TypeError, ValueError):
        return ""


def _roi_from(bounds: Any) -> Optional[dict]:
    """Normalize a bounding box to ``{left, top, width, height}``."""
    if isinstance(bounds, dict):
        left = bounds.get("left", bounds.get("x", bounds.get("x1")))
        top = bounds.get("top", bounds.get("y", bounds.get("y1")))
        width = bounds.get("width")
        height = bounds.get("height")
        if width is None and bounds.get("right") is not None and left is not None:
            width = bounds["right"] - left
        if height is None and bounds.get("bottom") is not None and top is not None:
            height = bounds["bottom"] - top
    elif isinstance(bounds, (tuple, list)) and len(bounds) == 4:
        try:
            left, top, right, bottom = (float(v) for v in bounds)
        except (TypeError, ValueError):
            return None
        width, height = right - left, bottom - top
    else:
        return None
    try:
        left, top, width, height = float(left), float(top), float(width), float(height)
    except (TypeError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None
    return {"left": left, "top": top, "width": width, "height": height}


def _roi_key(roi: Optional[dict]) -> tuple:
    if not roi:
        return ()
    return (roi["left"], roi["top"], roi["width"], roi["height"])


def _match_candidates(candidates: list[dict], target: dict, kind: str) -> list[dict]:
    """Deterministic candidate counting; no model confidence or heuristics."""
    if not isinstance(target, dict):
        target = {}
    wanted = {
        "id": target.get("id"),
        "selector": target.get("selector"),
        "name": target.get("name"),
        "automation_id": target.get("automation_id"),
    }
    if kind == "dom":
        wanted["role"] = target.get("role")
    else:
        wanted["role"] = target.get("role") or target.get("control_type")
    criteria = {k: str(v) for k, v in wanted.items() if v is not None and str(v) != ""}
    if not criteria:
        return [dict(c) for c in candidates if isinstance(c, dict)]
    out = []
    for cand in candidates:
        if not isinstance(cand, dict):
            continue
        if all(str(cand.get(k) or "") == v for k, v in criteria.items()):
            out.append(cand)
    return out


def _usable_dom(cand: dict) -> bool:
    return cand.get("enabled", True) is not False and cand.get("visible", True) is not False


def _usable_uia(cand: dict) -> bool:
    return (cand.get("enabled", True) is not False
            and not cand.get("restricted", False)
            and not cand.get("is_password", False))


def _supports_pattern(cand: dict, required: str) -> bool:
    if not required:
        return True
    patterns = cand.get("patterns") or []
    if isinstance(patterns, str):
        patterns = [patterns]
    want = required.strip().lower()
    if not want.endswith("pattern"):
        want += "pattern"
    return any(str(p).strip().lower() == want for p in patterns)


def _required_pattern(target: dict, action: Optional[dict]) -> str:
    if isinstance(target, dict):
        for key in ("required_pattern", "pattern"):
            if target.get(key):
                return str(target[key])
    if isinstance(action, dict) and action.get("action"):
        return _ACTION_PATTERNS.get(str(action["action"]).strip().lower(), "")
    return ""


class HybridRouter:
    """Deterministic local-rule router (V / S / H / A)."""

    def __init__(
        self,
        *,
        authorization: Any = None,
        allowed_origins: tuple[str, ...] = (),
        cancel: Optional[Callable[[], bool]] = None,
        enforce_token: bool = False,
    ) -> None:
        self.authorization = authorization
        self.allowed_origins = tuple(_normalized_origin(o) for o in allowed_origins if _normalized_origin(o))
        self.cancel = cancel
        self.enforce_token = bool(enforce_token)
        self._last_domain: Optional[str] = None
        self._last_revision: Optional[int] = None
        self._last_token: str = ""
        self._pending_cross_app: bool = False
        self._pending_domain: Optional[str] = None
        self._pending_revision: int = 0
        self._cross_app_requested: bool = False
        self._cross_app_granted: bool = False

    def reset(self) -> None:
        self._last_domain = None
        self._last_revision = None
        self._last_token = ""
        self._pending_cross_app = False
        self._pending_domain = None
        self._pending_revision = 0
        self._cross_app_requested = False
        self._cross_app_granted = False

    def _call_hook(self, name: str, *args) -> tuple[bool, Any]:
        fn = getattr(self.authorization, name, None) if self.authorization is not None else None
        if not callable(fn):
            return (False, None)
        try:
            return (True, fn(*args))
        except Exception:
            return (False, None)

    def authorize_cross_app(self) -> bool:
        """Request cross-app authorization through the authorization hook."""
        found, result = self._call_hook("require_cross_app")
        if not found:
            found, result = self._call_hook("authorize_cross_app")
        self._cross_app_granted = bool(found and result)
        return self._cross_app_granted

    def _decision(
        self,
        *,
        strategy: str,
        route: str,
        reason: str,
        **kwargs,
    ) -> RouteDecision:
        if route not in ROUTES:
            raise ValueError(f"unknown route: {route}")
        return RouteDecision(route=route, strategy=strategy, reason=reason, **kwargs)

    def _unsupported(self, strategy: str, reason: str, *, code: str = "UNSUPPORTED_ROUTE",
                     foreground: bool = True, result: str = "UNSUPPORTED",
                     uncertain: bool = False) -> RouteDecision:
        return self._decision(
            strategy=strategy, route="unsupported", reason=reason,
            dispatch_allowed=False, uncertain=uncertain,
            request_foreground_authorization=foreground,
            error_code=code, result=result,
        )

    def decide(
        self,
        observation: Any,
        *,
        strategy: str = "H",
        target: Optional[dict] = None,
        action: Optional[dict] = None,
        roi: Optional[dict] = None,
        origin: Optional[str] = None,
        url: Optional[str] = None,
        expected_origin: Optional[str] = None,
        fresh_observation: bool = False,
        raise_on_unsupported: bool = False,
    ) -> RouteDecision:
        strat = str(strategy or "H").strip().upper()
        if strat not in STRATEGIES:
            raise ValueError(f"unknown strategy: {strategy}")
        target = target if isinstance(target, dict) else {}
        action = action if isinstance(action, dict) else {}
        if "target" in action and isinstance(action["target"], dict):
            target = {**action["target"], **target}

        if self.cancel is not None:
            try:
                if self.cancel():
                    decision = self._unsupported(strat, "Task cancelled", code="CANCELLED",
                                                 foreground=False, result="CANCELLED")
                    return decision.raise_if_unsupported() if raise_on_unsupported else decision

            except Exception:
                pass

        window = _field(observation, "window", {}) or {}

        # Authorization is never bypassed: is_authorized gates every background route.
        if self.authorization is not None:
            found, authorized = self._call_hook("is_authorized", window)
            if not found or not authorized:
                decision = self._unsupported(
                    strat, "Window is not authorized for background execution; "
                           "request foreground authorization",
                    code="FOREGROUND_AUTHORIZATION_REQUIRED", foreground=True,
                )
                return decision.raise_if_unsupported() if raise_on_unsupported else decision

        if target.get("requires_foreground") or _field(observation, "requires_foreground", False):
            decision = self._unsupported(
                strat, "Target does not support background execution; "
                       "request foreground authorization",
                code="UNSUPPORTED_ROUTE", foreground=True,
            )
            return decision.raise_if_unsupported() if raise_on_unsupported else decision

        # Bind the browser page explicitly before any DOM route may be chosen.
        obs_page = _field(observation, "page", {}) or {}
        origin = origin or _field(observation, "origin") or _field(obs_page, "origin")
        url = url or _field(observation, "url") or _field(obs_page, "url")
        origin_norm = _normalized_origin(origin)
        dom_bound = False
        bind_detail = "no trusted origin/url or bind_page hook"
        if origin_norm and url and self.authorization is not None:
            allowed = (not self.allowed_origins) or (origin_norm in self.allowed_origins)
            expected = _normalized_origin(expected_origin) if expected_origin else ""
            if not allowed or (expected and origin_norm != expected):
                bind_detail = "origin rejected by allowlist / expected origin"
            else:
                found, bound = self._call_hook("bind_page", origin_norm, str(url))
                if found and bound:
                    if isinstance(bound, dict):
                        ret_origin = _normalized_origin(bound.get("origin") or origin_norm)
                        ret_url = str(bound.get("url") or url)
                        dom_bound = bool(ret_origin == origin_norm and ret_url == str(url))
                        bind_detail = "page bound" if dom_bound else "bind_page returned mismatched page"
                    else:
                        dom_bound = True
                        bind_detail = "page bound"
                else:
                    bind_detail = "bind_page denied or unavailable"

        dom_candidates = list(_field(observation, "dom_candidates", []) or [])
        uia_candidates = list(_field(observation, "uia_candidates", []) or [])
        ambiguous = bool(_field(observation, "ambiguous", False))
        uia_available = bool(_field(observation, "uia_available", False))
        uia_complete = bool(_field(observation, "uia_complete", False))
        can_visual = bool(_field(observation, "visual_available", True)) and not bool(
            _field(observation, "visual_unavailable", False))
        can_visual = can_visual and not bool(target.get("visual_unavailable"))

        matched_dom = _match_candidates(dom_candidates, target, "dom")
        matched_uia = _match_candidates(uia_candidates, target, "uia")
        unique_dom = (
            not ambiguous and dom_bound and len(matched_dom) == 1
            and _usable_dom(matched_dom[0])
        )
        required_pattern = _required_pattern(target, action)
        uia_incomplete = uia_available and not uia_complete
        unique_uia = (
            uia_available and uia_complete and not ambiguous
            and len(matched_uia) == 1 and _usable_uia(matched_uia[0])
            and _supports_pattern(matched_uia[0], required_pattern)
        )
        structured_uncertain = ambiguous or uia_incomplete or not unique_uia

        decision: RouteDecision
        if strat == "V":
            # Visual only: structured candidates are never sent to the model.
            if not can_visual:
                decision = self._unsupported(strat, "Visual capture unavailable for strategy V")
            else:
                decision = self._decision(
                    strategy=strat, route="full",
                    reason="strategy V: full-window visual only (no structured candidates)",
                    include_image=True, structured_candidates=False,
                    details={"candidates_sent": 0},
                )
        elif strat == "S":
            if dom_bound and unique_dom:
                decision = self._decision(
                    strategy=strat, route="dom",
                    reason="strategy S: authorized/bound browser with unique DOM target",
                    structured_candidates=True,
                    details={"bind_detail": bind_detail, "dom_matches": len(matched_dom)},
                )
            elif uia_incomplete:
                decision = self._decision(
                    strategy=strat, route="uia",
                    reason="strategy S: UIA tree incomplete; target presence is unknown, not absent",
                    uncertain=True, error_code="UIA_INCOMPLETE",
                    structured_candidates=True,
                    details={"uia_available": uia_available, "uia_complete": uia_complete},
                )
            elif uia_available:
                decision = self._decision(
                    strategy=strat, route="uia",
                    reason="strategy S: structured desktop target; DOM unavailable or unbound",
                    uncertain=not unique_uia, structured_candidates=True,
                    details={"bind_detail": bind_detail, "uia_matches": len(matched_uia),
                             "required_pattern": required_pattern},
                )
            else:
                decision = self._unsupported(
                    strat, "strategy S requires structured DOM or UIA; neither is available",
                )
        elif strat == "H":
            if unique_dom:
                decision = self._decision(
                    strategy=strat, route="dom",
                    reason="strategy H priority 1: authorized/bound browser with unique DOM target",
                    structured_candidates=True,
                    details={"bind_detail": bind_detail},
                )
            elif unique_uia:
                decision = self._decision(
                    strategy=strat, route="uia",
                    reason="strategy H priority 2: unique UIA target with required pattern support",
                    structured_candidates=True,
                    details={"required_pattern": required_pattern},
                )
            elif can_visual:
                reason = "strategy H priority 3: structured target not uniquely resolved; full visual"
                if uia_incomplete:
                    reason += " (UIA tree incomplete; target presence unknown, not absent)"
                decision = self._decision(
                    strategy=strat, route="full",
                    reason=reason,
                    include_image=True, uncertain=structured_uncertain,
                    error_code="UIA_INCOMPLETE" if uia_incomplete else "",
                    details={"ambiguous": ambiguous, "uia_incomplete": uia_incomplete,
                             "dom_bound": dom_bound},
                )
            else:
                decision = self._unsupported(
                    strat, "strategy H: no supported background route (visual unavailable)",
                    uncertain=structured_uncertain,
                )
        else:  # "A": adaptive ROI
            if unique_dom:
                decision = self._decision(
                    strategy=strat, route="dom",
                    reason="strategy A priority 1: authorized/bound browser with unique DOM target",
                    structured_candidates=True,
                    details={"bind_detail": bind_detail},
                )
            elif unique_uia:
                decision = self._decision(
                    strategy=strat, route="uia",
                    reason="strategy A priority 2: unique UIA target with required pattern support",
                    structured_candidates=True,
                    details={"required_pattern": required_pattern},
                )
            else:
                reliable = self._reliable_roi(
                    observation, target=target, roi=roi,
                    matched_dom=matched_dom, matched_uia=matched_uia,
                )
                incomplete_note = (" (UIA tree incomplete; target presence unknown, not absent)"
                                   if uia_incomplete else "")
                if structured_uncertain and reliable and can_visual:
                    decision = self._decision(
                        strategy=strat, route="region", roi=reliable,
                        reason="strategy A: structured info ambiguous / UIA incomplete; reliable ROI available"
                               + incomplete_note,
                        include_image=True, uncertain=True,
                        error_code="UIA_INCOMPLETE" if uia_incomplete else "",
                        details={"ambiguous": ambiguous, "uia_incomplete": uia_incomplete},
                    )
                elif can_visual:
                    decision = self._decision(
                        strategy=strat, route="full",
                        reason="strategy A: no reliable ROI; full visual fallback" + incomplete_note,
                        include_image=True, uncertain=structured_uncertain,
                        error_code="UIA_INCOMPLETE" if uia_incomplete else "",
                        details={"ambiguous": ambiguous, "uia_incomplete": uia_incomplete},
                    )
                else:
                    decision = self._unsupported(
                        strat, "strategy A: no supported background route (visual unavailable)",
                        uncertain=structured_uncertain,
                    )

        decision = self._apply_cross_app_and_freshness(observation, decision, fresh_observation)
        return decision.raise_if_unsupported() if raise_on_unsupported else decision

    route = decide

    @staticmethod
    def _reliable_roi(observation, *, target, roi, matched_dom, matched_uia) -> Optional[dict]:
        explicit = roi if roi is not None else target.get("roi")
        if explicit is not None:
            normalized = _roi_from(explicit)
            if normalized:
                return normalized
        boxes = set()
        for cand in [*matched_dom, *matched_uia]:
            box = _roi_from(cand.get("bounds"))
            if box:
                boxes.add(_roi_key(box))
        if len(boxes) == 1:
            key = next(iter(boxes))
            return {"left": key[0], "top": key[1], "width": key[2], "height": key[3]}
        return None

    def _apply_cross_app_and_freshness(
        self, observation: Any, decision: RouteDecision, fresh_observation: bool,
    ) -> RouteDecision:
        if decision.route == "unsupported":
            return decision
        domain = BROWSER_DOMAIN if decision.route == "dom" else DESKTOP_DOMAIN
        revision = _field(observation, "revision", 0)
        token = str(_field(observation, "token", "") or "")
        try:
            revision = int(revision)
        except (TypeError, ValueError):
            revision = 0
        stale_revision = (
            self._last_revision is not None and revision <= self._last_revision
            and not fresh_observation
        )
        stale_token = self.enforce_token and self._last_token and token == self._last_token

        cross_app = self._last_domain is not None and self._last_domain != domain
        if cross_app and not self._pending_cross_app:
            self._pending_cross_app = True
            self._pending_domain = domain
            self._pending_revision = revision
            self._cross_app_requested = False

        if self._pending_cross_app:
            # Re-request through the authorization hook on every pending decision.
            self.authorize_cross_app()
            first_transition = not self._cross_app_requested
            self._cross_app_requested = True
            fresh_cross_app = fresh_observation or revision > self._pending_revision
            if (not first_transition and self._cross_app_granted and fresh_cross_app
                    and domain == self._pending_domain and not stale_token):
                self._pending_cross_app = False
                self._pending_domain = None
                self._cross_app_requested = False
                self._cross_app_granted = False
                self._last_domain = domain
                self._last_revision = revision
                self._last_token = token
                return decision
            reason = ("cross-app transition requires authorize_cross_app() and a fresh "
                      "observation; dispatch refused until authorization is granted")
            code = "CROSS_APP_REAUTH_REQUIRED"
            return RouteDecision(
                route=decision.route, strategy=decision.strategy, reason=reason,
                requires_reauth=True, dispatch_allowed=False,
                uncertain=decision.uncertain, request_foreground_authorization=True,
                error_code=code, result="BLOCKED",
                roi=decision.roi, include_image=decision.include_image,
                structured_candidates=decision.structured_candidates,
                details={**decision.details, "previous_domain": self._last_domain,
                         "target_domain": domain, "cross_app_granted": self._cross_app_granted,
                         "stale_revision": stale_revision},
            )

        if (self.enforce_token and stale_revision) or stale_token:
            return RouteDecision(
                route=decision.route, strategy=decision.strategy,
                reason="observation is stale; a fresh observation is required before dispatch",
                requires_reauth=False, dispatch_allowed=False,
                uncertain=decision.uncertain, request_foreground_authorization=False,
                error_code="STALE_OBSERVATION", result="BLOCKED",
                roi=decision.roi, include_image=decision.include_image,
                structured_candidates=decision.structured_candidates,
                details=decision.details,
            )

        self._last_domain = domain
        self._last_revision = revision
        self._last_token = token
        return decision


# Stable mapping from experiment error codes to shared reason codes.
REASON_CODE_MAP: dict[str, str] = {
    "FOREGROUND_AUTHORIZATION_REQUIRED": "FOREGROUND_AUTHORIZATION_REQUIRED",
    "CROSS_APP_REAUTH_REQUIRED": "CROSS_APP_REAUTH_REQUIRED",
    "UNSUPPORTED_ROUTE": "UNSUPPORTED_ROUTE",
    "STALE_OBSERVATION": "STALE_OBSERVATION",
    "UIA_INCOMPLETE": "UIA_INCOMPLETE",
    "CANCELLED": "CANCELLED",
}


class CapabilityRouter:
    """Explicit capability selection over DOM, UIA, local vision and full vision.

    Deterministic priority (T1):
      1. unique structured target (DOM if bound, else UIA with required pattern)
      2. ambiguous / incomplete structured target with reliable ROI -> region
      3. otherwise full vision
      4. missing required capability -> explicit ``unsupported`` with reason code

    The supplied ``capabilities`` mapping declares which of ``dom``, ``uia``,
    ``region`` and ``full`` are actually available in this host session.
    """

    CAPABILITY_ORDER = ("dom", "uia", "region", "full")

    def __init__(self, *, capabilities: Optional[dict[str, bool]] = None,
                 authorization: Any = None, allowed_origins: tuple[str, ...] = (),
                 cancel: Optional[Callable[[], bool]] = None,
                 enforce_token: bool = False):
        self.capabilities = {name: bool((capabilities or {}).get(name, False))
                             for name in self.CAPABILITY_ORDER}
        self.authorization = authorization
        self.allowed_origins = allowed_origins
        self.cancel = cancel
        self.enforce_token = enforce_token
        self._router = HybridRouter(
            authorization=authorization, allowed_origins=allowed_origins,
            cancel=cancel, enforce_token=enforce_token,
        )

    def reset(self) -> None:
        self._router.reset()

    def _filtered_observation(self, observation: Any) -> dict:
        data = dict(observation) if isinstance(observation, dict) else {
            key: _field(observation, key)
            for key in ("window", "revision", "token", "dom_candidates",
                        "uia_candidates", "ambiguous", "uia_available",
                        "uia_complete", "page", "origin", "url",
                        "visual_available", "visual_unavailable",
                        "requires_foreground")
        }
        if not self.capabilities["dom"]:
            data["dom_candidates"] = []
            data["page"] = {}
            data["origin"] = None
            data["url"] = None
        if not self.capabilities["uia"]:
            data["uia_candidates"] = []
            data["uia_available"] = False
            data["uia_complete"] = False
        visual = self.capabilities["region"] or self.capabilities["full"]
        data["visual_available"] = visual and not bool(data.get("visual_unavailable", False))
        return data

    def decide(self, observation: Any, *, target: Optional[dict] = None,
               action: Optional[dict] = None, roi: Optional[dict] = None,
               origin: Optional[str] = None, url: Optional[str] = None,
               expected_origin: Optional[str] = None,
               fresh_observation: bool = False,
               raise_on_unsupported: bool = False,
               strategy: str = "A") -> RouteDecision:
        filtered = self._filtered_observation(observation)
        effective_strategy = strategy
        if effective_strategy == "A" and not self.capabilities["region"]:
            effective_strategy = "H"
        decision = self._router.decide(
            filtered, strategy=effective_strategy, target=target, action=action,
            roi=roi, origin=origin, url=url, expected_origin=expected_origin,
            fresh_observation=fresh_observation, raise_on_unsupported=False,
        )
        if decision.route != "unsupported" and not self.capabilities.get(decision.route, False):
            decision = RouteDecision(
                route="unsupported", strategy=decision.strategy,
                reason=f"required capability '{decision.route}' is unavailable",
                dispatch_allowed=False, request_foreground_authorization=True,
                error_code="CAPABILITY_UNAVAILABLE", result="UNSUPPORTED",
                details={**decision.details, "requested_route": decision.route},
            )
        return decision.raise_if_unsupported() if raise_on_unsupported else decision

    route = decide


def select_capability(*, capabilities: Optional[dict[str, bool]] = None,
                      observation: Any = None, target: Optional[dict] = None,
                      action: Optional[dict] = None, roi: Optional[dict] = None,
                      authorization: Any = None, origin: Optional[str] = None,
                      url: Optional[str] = None, expected_origin: Optional[str] = None,
                      fresh_observation: bool = False,
                      strategy: str = "A") -> RouteDecision:
    """Pure capability selection entry point for both hosts (T1)."""
    router = CapabilityRouter(capabilities=capabilities, authorization=authorization)
    return router.decide(
        observation or {}, target=target, action=action, roi=roi,
        origin=origin, url=url, expected_origin=expected_origin,
        fresh_observation=fresh_observation, strategy=strategy,
    )
