"""EffectSpec 与状态机：PREPARED → EXECUTING → VERIFYING → COMMITTED；异常 → UNKNOWN → RECONCILING → ..."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional

PREPARED = "PREPARED"
EXECUTING = "EXECUTING"
VERIFYING = "VERIFYING"
COMMITTED = "COMMITTED"
UNKNOWN = "UNKNOWN"
RECONCILING = "RECONCILING"
FAILED = "FAILED"

CANCELLED = "CANCELLED"
DENIED = "DENIED"
EXECUTED_UNVERIFIED = "EXECUTED_UNVERIFIED"

TERMINAL = (COMMITTED, FAILED, CANCELLED, DENIED)
RISKY_ACTIONS = ("send", "payment", "delete")

# 允许进入统一执行层的所有已知 action；未知 action 默认拒绝（A02 / R05）。
KNOWN_ACTIONS = frozenset({
    "read", "write", "delete", "send", "upload", "shell", "observe",
    "compute", "noop", "artifact_read", "artifact_egress", "gui_input",
    "screenshot", "shortcut",
})
ALL_KNOWN_ACTIONS = KNOWN_ACTIONS


@dataclass
class EffectSpec:
    read_only: bool = False
    idempotency: str = "none"       # none | idempotent | verify_before_retry
    reversibility: str = "none"     # none | compensable
    retry_policy: str = "none"      # none | verify | forbidden
    approval_required: bool = False
    verification_required: bool = True
    resource_keys: List[str] = field(default_factory=list)
    action: str = ""
    target: str = ""

    @property
    def risky(self) -> bool:
        return self.action in RISKY_ACTIONS


@dataclass
class EffectRecord:
    command_id: str
    task_id: str
    spec: EffectSpec
    state: str = PREPARED
    evidence: str = ""
    retries: int = 0
    error: str = ""
    payload_hash: str = ""
    version: int = 0
    attempt: int = 0


def can_transition(src: str, dst: str) -> bool:
    allowed = {
        PREPARED: {EXECUTING, UNKNOWN, FAILED, CANCELLED, DENIED},
        EXECUTING: {VERIFYING, COMMITTED, UNKNOWN, FAILED, CANCELLED, EXECUTED_UNVERIFIED},
        VERIFYING: {COMMITTED, UNKNOWN, FAILED, EXECUTED_UNVERIFIED},
        UNKNOWN: {RECONCILING, COMMITTED, FAILED},
        RECONCILING: {COMMITTED, FAILED, UNKNOWN},
        EXECUTED_UNVERIFIED: {RECONCILING, COMMITTED, FAILED, UNKNOWN},
    }
    return dst in allowed.get(src, set())
