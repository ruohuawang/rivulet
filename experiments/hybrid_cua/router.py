"""Compatibility shim: local-rule hybrid router now lives in the shared CUA Core.

Preserves the Round 01 experiment interface (``HybridRouter``, ``RouteDecision``,
``UnsupportedRoute``, ``ROUTES``, ``STRATEGIES``) while pointing to the single
formal implementation in ``rivulet.integrations.hybrid.router``.
"""
from rivulet.integrations.hybrid.router import (  # noqa: F401
    HybridRouter, RouteDecision, UnsupportedRoute,
    CapabilityRouter, select_capability,
    ROUTES, STRATEGIES, REASON_CODE_MAP,
)

__all__ = [
    "HybridRouter", "RouteDecision", "UnsupportedRoute",
    "CapabilityRouter", "select_capability",
    "ROUTES", "STRATEGIES", "REASON_CODE_MAP",
]
