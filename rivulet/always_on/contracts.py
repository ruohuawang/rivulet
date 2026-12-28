"""V3 持久化领域模型的公共契约（第04章）。

- 所有 ID 使用 UUID4；时间 UTC ISO 8601；调度计算使用注入 Clock；持续时间使用 monotonic。
- JSON 为 UTF-8、排序键、禁止 NaN；摘要 SHA256。
- 每表包含 created_at；可变实体包含 updated_at、version 整数。
"""
from __future__ import annotations

import hashlib
import json
import math
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

# ── 状态枚举 ───────────────────────────────────────────────────────────
TASK_QUEUED = "QUEUED"
TASK_RUNNING = "RUNNING"
TASK_WAITING_EVENT = "WAITING_EVENT"
TASK_WAITING_APPROVAL = "WAITING_APPROVAL"
TASK_PAUSED = "PAUSED"
TASK_COMPLETED = "COMPLETED"
TASK_FAILED = "FAILED"
TASK_CANCELLED = "CANCELLED"
TASK_STATES = (TASK_QUEUED, TASK_RUNNING, TASK_WAITING_EVENT,
               TASK_WAITING_APPROVAL, TASK_PAUSED,
               TASK_COMPLETED, TASK_FAILED, TASK_CANCELLED)
TASK_TERMINAL = frozenset({TASK_COMPLETED, TASK_FAILED, TASK_CANCELLED})
TASK_NON_TERMINAL = frozenset(TASK_STATES) - TASK_TERMINAL

RUN_CREATED = "CREATED"
RUN_RUNNING = "RUNNING"
RUN_SUCCEEDED = "SUCCEEDED"
RUN_SUSPENDED = "SUSPENDED"
RUN_FAILED = "FAILED"
RUN_CANCELLED = "CANCELLED"
RUN_INTERRUPTED = "INTERRUPTED"
RUN_STATES = (RUN_CREATED, RUN_RUNNING, RUN_SUCCEEDED, RUN_SUSPENDED,
              RUN_FAILED, RUN_CANCELLED, RUN_INTERRUPTED)
RUN_TERMINAL = frozenset({RUN_SUCCEEDED, RUN_SUSPENDED, RUN_FAILED,
                          RUN_CANCELLED, RUN_INTERRUPTED})

INBOX_PENDING = "PENDING"
INBOX_CLAIMED = "CLAIMED"
INBOX_ACKED = "ACKED"
INBOX_EXPIRED = "EXPIRED"
INBOX_DEAD = "DEAD"

PRIORITY_USER = 0
PRIORITY_AUTHORIZED = 1
PRIORITY_OBSERVATION = 2

ADMISSION_IGNORE = "IGNORE"
ADMISSION_SUGGEST = "SUGGEST"
ADMISSION_ACCEPT = "ACCEPT"
ADMISSION_STOP = "STOP"
ADMISSION_UNAVAILABLE = "UNAVAILABLE"

# ── 时间、ID、序列化 ───────────────────────────────────────────────────
def new_id() -> str:
    return str(uuid.uuid4())


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def iso_from_epoch(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), timezone.utc).isoformat(timespec="microseconds")


def epoch_from_iso(text: str) -> float:
    if not text:
        return 0.0
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


class Clock:
    """注入时钟：UTC ISO 8601 时间 + monotonic 持续时间（禁止伪造墙钟长测）。"""

    def __init__(self, *, now_fn=None, monotonic_fn=None):
        self._now_fn = now_fn or utc_now_iso
        self._mono_fn = monotonic_fn or time.monotonic

    def iso(self) -> str:
        v = self._now_fn()
        if isinstance(v, str) and "T" in v:
            return iso_from_epoch(epoch_from_iso(v))  # 统一微秒精度，保证字符串可比
        return iso_from_epoch(float(v))

    def epoch(self) -> float:
        return epoch_from_iso(self.iso())

    def monotonic(self) -> float:
        return float(self._mono_fn())


class ConflictError(RuntimeError):
    """CAS version 冲突（HTTP 409）。"""


class ValidationError(ValueError):
    """输入校验失败（HTTP 400/422）。"""


def canonical_json(obj: Any) -> str:
    """UTF-8、排序键、禁止 NaN 的确定性 JSON。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False, default=str)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest_json(obj: Any) -> str:
    return sha256_bytes(canonical_json(obj).encode("utf-8"))


def check_version(expected: int, current: int) -> None:
    if int(expected) != int(current):
        raise ConflictError(f"版本冲突: expected={expected}, current={current}")


@dataclass
class Mandate:
    """Task 创建时不可变授权快照（第06章）。"""
    allowed_sources: Tuple[str, ...] = ()
    allowed_tools: Tuple[str, ...] = ()
    read_roots: Tuple[str, ...] = ()
    write_roots: Tuple[str, ...] = ()
    allowed_destinations: Tuple[str, ...] = ()
    max_runs_per_day: int = 10
    max_model_calls_per_day: int = 40
    max_tokens_per_day: int = 40000
    expires_at: str = ""
    notification_policy: str = "local_quiet"
    policy_version: int = 1

    def to_dict(self) -> dict:
        return {
            "allowed_sources": list(self.allowed_sources),
            "allowed_tools": list(self.allowed_tools),
            "read_roots": list(self.read_roots),
            "write_roots": list(self.write_roots),
            "allowed_destinations": list(self.allowed_destinations),
            "max_runs_per_day": self.max_runs_per_day,
            "max_model_calls_per_day": self.max_model_calls_per_day,
            "max_tokens_per_day": self.max_tokens_per_day,
            "expires_at": self.expires_at,
            "notification_policy": self.notification_policy,
            "policy_version": self.policy_version,
        }

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> "Mandate":
        d = dict(d or {})
        return cls(
            allowed_sources=tuple(d.get("allowed_sources", ())),
            allowed_tools=tuple(d.get("allowed_tools", ())),
            read_roots=tuple(d.get("read_roots", ())),
            write_roots=tuple(d.get("write_roots", ())),
            allowed_destinations=tuple(d.get("allowed_destinations", ())),
            max_runs_per_day=int(d.get("max_runs_per_day", 10)),
            max_model_calls_per_day=int(d.get("max_model_calls_per_day", 40)),
            max_tokens_per_day=int(d.get("max_tokens_per_day", 40000)),
            expires_at=str(d.get("expires_at", "")),
            notification_policy=str(d.get("notification_policy", "local_quiet")),
            policy_version=int(d.get("policy_version", 1)),
        )


@dataclass
class Budget:
    """Run 与每日预算（第06章默认 120s / 8 模型调用 / 20 工具调用 / 16000 tokens）。"""
    max_duration_s: float = 120.0
    max_model_calls: int = 8
    max_tool_calls: int = 20
    max_tokens: int = 16000

    def to_dict(self) -> dict:
        return {"max_duration_s": self.max_duration_s,
                "max_model_calls": self.max_model_calls,
                "max_tool_calls": self.max_tool_calls,
                "max_tokens": self.max_tokens}

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> "Budget":
        d = dict(d or {})
        return cls(float(d.get("max_duration_s", 120.0)),
                   int(d.get("max_model_calls", 8)),
                   int(d.get("max_tool_calls", 20)),
                   int(d.get("max_tokens", 16000)))
