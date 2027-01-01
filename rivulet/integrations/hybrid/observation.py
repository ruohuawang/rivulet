"""Shared observation service: explicit modes, tokens, baselines and metrics.

Rules enforced here (Tasks T2 and T5):
  * ``observe`` defaults to ``semantic``; ``screenshot``, ``include_image`` and
    visual localization requests must explicitly obtain a region or full frame.
  * A new token is minted on every mode transition; tokens bind window identity,
    display layout, scope and TTL.
  * No JPEG is encoded when the provider returns no frame.
  * ``wait_for_change`` explicitly captures a same-scope visual baseline; it
    never computes a visual diff against ``None``.
  * Metrics record real observation elapsed time, route, mode, image bytes and
    receipt status without sensitive text or raw screenshots.
"""
from __future__ import annotations

import base64
import time
from typing import Any, Callable, Optional

from rivulet.integrations.cua_schema import OBSERVATION_TTL_S, make_observation_token
from rivulet.integrations.hybrid.contracts import (
    HostScope, ObservationMetrics, ObservationRequest, CoreError,
)
from rivulet.stream.screen import visual_diff_ratio

__all__ = ["ObservationService"]


class ObservationService:
    """Provider-injected observation and token service shared by both hosts."""

    def __init__(self, *, provider: Any = None,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep,
                 token_ttl_s: float = OBSERVATION_TTL_S,
                 max_elements: int = 80,
                 metrics_sink: Optional[Callable[[ObservationMetrics], None]] = None):
        self.provider = provider
        self.clock = clock
        self.sleep = sleep
        self.token_ttl_s = float(token_ttl_s)
        self.max_elements = max_elements
        self.metrics_sink = metrics_sink
        self._seq = 0

    def _mint(self, window: dict, *, mode: str, region: Optional[dict] = None,
              scope: Optional[HostScope] = None) -> str:
        self._seq += 1
        bounds = window.get("bounds") or {}
        payload_region = dict(region or {})
        payload_region["mode"] = mode
        if scope is not None:
            payload_region["scope"] = scope.key
        return make_observation_token(
            window={"hwnd": window.get("hwnd"), "pid": window.get("pid"),
                    "created": window.get("process_started"), "exe": window.get("exe"),
                    "title_hash": None},
            display={"dpi": window.get("dpi"),
                     "phys_width": bounds.get("right", 0) - bounds.get("left", 0),
                     "phys_height": bounds.get("bottom", 0) - bounds.get("top", 0)},
            region=payload_region, seq=self._seq, ts=self.clock())

    def _emit_metrics(self, *, total_ms: float, route: str, reason_code: str,
                      mode: str, capability: str, image_bytes: int,
                      receipt_status: str, window_identity: list[Any]) -> None:
        record = ObservationMetrics(
            total_ms=total_ms, route=route, reason_code=reason_code, mode=mode,
            capability=capability, image_bytes=image_bytes,
            receipt_status=receipt_status, window_identity=window_identity)
        if self.metrics_sink is not None:
            try:
                self.metrics_sink(record)
            except Exception:
                pass

    def publish(self, observation: Any, *, request: Optional[ObservationRequest] = None,
                scope: Optional[HostScope] = None,
                route: str = "unsupported", reason_code: str = "OK",
                receipt_status: str = "VERIFIED",
                elapsed_ms: float = 0.0,
                native_sink: Optional[Callable[[Any], None]] = None) -> dict:
        """Publish a provider observation as a scoped token + optional image.

        ``native_sink`` receives the provider-native observation object so
        postcondition verifiers never have to reconstruct it from the
        wire-safe payload dict.
        """
        started = time.monotonic_ns()
        request = request or ObservationRequest()
        if native_sink is not None and observation is not None:
            try:
                native_sink(observation)
            except Exception:
                pass
        frame = getattr(observation, "frame", None)
        window = dict(getattr(observation, "window", {}) or {})
        mode = str(getattr(observation, "mode", request.mode) or "semantic")
        crop = getattr(observation, "crop", None)
        if frame is None:
            bounds = window.get("bounds") or {}
            metadata = {"width": 0, "height": 0,
                        "phys_width": bounds.get("right", 0) - bounds.get("left", 0),
                        "phys_height": bounds.get("bottom", 0) - bounds.get("top", 0),
                        "label": "semantic"}
        else:
            metadata = dict(frame.meta())
        region = {"left": crop["left"], "top": crop["top"],
                  "width": crop["width"], "height": crop["height"]} if crop else None
        token = self._mint(window, mode=mode, region=region, scope=scope)
        payload: dict[str, Any] = {
            "token": token, "frame": metadata, "window": window,
            "display": {"dpi": window.get("dpi")},
            "region": region or {}, "mode": mode, "ts": self.clock(),
        }
        elements = list(getattr(observation, "elements", []) or [])
        payload["ui_elements"] = [
            dict(e) for e in elements
            if not e.get("sensitive") and not e.get("is_password")
        ][:self.max_elements]
        payload["dom_candidates"] = list(getattr(observation, "dom_candidates", []) or [])
        payload["uia_candidates"] = list(elements)
        payload["uia_available"] = bool(getattr(observation, "uia_available", False))
        payload["uia_complete"] = bool(getattr(observation, "uia_complete", False))
        # Never encode JPEG when there is no frame, and never attach an image to
        # a pure semantic response.
        if frame is not None and request.requires_image and mode != "semantic":
            payload["image"] = base64.b64encode(frame.jpeg).decode("ascii")
        image_bytes = len(frame.jpeg) if frame is not None and "image" in payload else 0
        capability = mode if mode != "semantic" else (
            "dom" if payload["dom_candidates"] else
            "uia" if payload["uia_candidates"] else "unsupported")
        elapsed = elapsed_ms or round((time.monotonic_ns() - started) / 1e6, 3)
        self._emit_metrics(
            total_ms=elapsed, route=route or capability, reason_code=reason_code,
            mode=mode, capability=capability, image_bytes=image_bytes,
            receipt_status=receipt_status,
            window_identity=[window.get(k) for k in ("hwnd", "pid", "process_started", "exe")],
        )
        return payload

    def observe(self, scope: HostScope, window: dict,
                request: ObservationRequest, *, route: str = "unsupported",
                reason_code: str = "OK", cancelled: Optional[Callable[[], bool]] = None,
                allow_partial_mask: bool = False,
                native_sink: Optional[Callable[[Any], None]] = None) -> dict:
        """Capture one observation using the explicitly requested mode."""
        if self.provider is None:
            raise CoreError("CAPABILITY_UNAVAILABLE", "No observation provider is configured")
        if cancelled is not None and cancelled():
            raise CoreError("CANCELLED", "Cancelled")
        mode = request.mode
        if request.requires_image and mode == "semantic":
            # Visual localization / screenshot / include_image explicitly asks
            # for pixels: choose region when a region is given, else full.
            mode = "region" if request.region else "full"
        kwargs: dict[str, Any] = {
            "max_edge": 1600, "quality": 75, "include_uia": True,
            "mode": mode, "region": request.region,
        }
        if cancelled is not None:
            kwargs["cancelled"] = cancelled
        if allow_partial_mask:
            kwargs["allow_partial_mask"] = True
        try:
            observation = self.provider.observe(window, **kwargs)
        except Exception as exc:
            self._emit_metrics(total_ms=0.0, route=route, reason_code="CAPABILITY_UNAVAILABLE",
                               mode=mode, capability="unsupported", image_bytes=0,
                               receipt_status="FAILED",
                               window_identity=[window.get(k) for k in ("hwnd", "pid", "process_started", "exe")])
            raise
        return self.publish(observation, request=ObservationRequest(
            mode=mode, include_image=request.include_image,
            screenshot=request.screenshot, visual_localization=request.visual_localization,
            region=request.region), scope=scope, route=route, reason_code=reason_code,
            receipt_status="VERIFIED", native_sink=native_sink)

    def wait_for_change(self, scope: HostScope, window: dict, *,
                        timeout_s: float = 5.0, threshold: float = 0.01,
                        baseline: Any = None, baseline_token: str = "",
                        request: Optional[ObservationRequest] = None,
                        cancelled: Optional[Callable[[], bool]] = None,
                        allow_partial_mask: bool = False,
                        native_sink: Optional[Callable[[Any], None]] = None) -> dict:
        """Compare against a real same-scope visual baseline; never diff None."""
        visual_request = ObservationRequest(
            mode="region" if (request and request.region) else "full",
            include_image=True, screenshot=False, visual_localization=True,
            region=request.region if request else None,
            purpose="wait_for_change_baseline")
        if baseline is None or getattr(baseline, "frame", None) is None:
            # Explicitly capture the visual baseline for the same scope/window.
            baseline = self.provider.observe(window, max_edge=1600, quality=75,
                                             include_uia=True, mode=visual_request.mode,
                                             region=visual_request.region, cancelled=cancelled,
                                             **({"allow_partial_mask": True} if allow_partial_mask else {}))
            baseline_payload = self.publish(
                baseline, request=visual_request, scope=scope,
                route="full" if visual_request.mode == "full" else "region",
                reason_code="OK", receipt_status="VERIFIED", native_sink=native_sink)
        else:
            baseline_payload = None
        base_frame = getattr(baseline, "frame", None)
        if base_frame is None:
            raise CoreError("STALE_OBSERVATION",
                            "A visual baseline frame is required for wait_for_change")
        from rivulet.vision.hybrid_visual import VisualScheduler, VisualTiming
        watch = getattr(self.provider, "change_events", None)
        events = watch(window) if callable(watch) else None
        def capture():
            return self.provider.observe(window, max_edge=1600, quality=75, include_uia=True,
                                         mode=visual_request.mode, region=visual_request.region,
                                         cancelled=cancelled,
                                         **({"allow_partial_mask": True} if allow_partial_mask else {}))
        try:
            observed, diff = VisualScheduler(VisualTiming(poll_s=0.75), sleep=self.sleep).wait_for_change(
                capture, lambda a, b: visual_diff_ratio(a.frame, b.frame), baseline,
                events=events, timeout_s=float(timeout_s), threshold=threshold, cancelled=cancelled)
        except Exception as exc:
            if getattr(exc, "code", "") == "CANCELLED":
                raise CoreError("CANCELLED", "Cancelled") from exc
            raise
        if observed is not None and diff >= threshold and diff > 0:
            payload = self.publish(observed, request=visual_request, scope=scope,
                                   route=visual_request.mode, reason_code="OK",
                                   receipt_status="VERIFIED", native_sink=native_sink)
            return {"status": "VERIFIED", "changed": True, "diff": diff,
                    "observation": payload, "baseline_token": baseline_token}
        return {"status": "UNKNOWN", "code": "TIMEOUT", "changed": False,
                "diff": diff, "observation": baseline_payload,
                "baseline_token": baseline_token}
