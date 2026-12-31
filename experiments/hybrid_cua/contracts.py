"""Compatibility shim: frozen Round 01 contracts now live in the shared CUA Core.

Imports ``rivulet.integrations.hybrid.contracts`` so experiment code and the
formal runtime use identical data structures. No experiment fixture, INTENTS,
LocalPlanner or oracle dependency is introduced into the Core.
"""
from rivulet.integrations.hybrid.contracts import (  # noqa: F401
    TIMING_KEYS, Observation, Action, Receipt, TimingAccumulator,
    hash_text, hash_bytes, redact_structure,
)

__all__ = [
    "TIMING_KEYS", "Observation", "Action", "Receipt", "TimingAccumulator",
    "hash_text", "hash_bytes", "redact_structure",
]
