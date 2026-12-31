"""Shared UNKNOWN recovery and modal-window verification (Task T4).

Action outcomes are strictly separated into three lifecycles:
  * ``UNDISPATCHED``       — no input was sent; safe to re-ground and retry.
  * ``DISPATCHED_UNKNOWN`` — input may have landed; NEVER auto-replay.
  * ``VERIFIED``           — an explicit trusted postcondition succeeded.

Only trusted internal verifiers can resolve ``DISPATCHED_UNKNOWN``. Model
self-reports, free-text descriptions of success and experiment oracles are
never accepted as verification evidence.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable, Optional

from rivulet.integrations.hybrid.authorization import atomic_json_transaction, controlled_state_dir
from rivulet.integrations.hybrid.contracts import HostScope, PendingReceipt, _strip_secrets

__all__ = [
    "TrustedVerifierRegistry", "RecoveryController", "file_state_verifier",
    "window_dismissed_verifier",
]

_FORBIDDEN_VERIFIERS = frozenset(("oracle", "model", "self_report", "llm", "heuristic"))
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_MAX_SECONDS = 60.0


def file_state_verifier(expectation: dict, *, base_dir: Optional[Path] = None) -> Optional[bool]:
    """Verify real, accessible file state; never infer success from a dialog closing."""
    path_value = expectation.get("path") or expectation.get("file_path")
    if not path_value:
        return None
    path = Path(str(path_value))
    if not path.is_absolute():
        path = (base_dir or Path.cwd()) / path
    try:
        exists = path.is_file()
        if expectation.get("exists") is True:
            return exists
        if expectation.get("exists") is False:
            return not exists
        if not exists:
            return False
        content = path.read_text(encoding="utf-8")
        if "contains" in expectation:
            return str(expectation["contains"]) in content
        if "equals" in expectation:
            return content == str(expectation["equals"])
        if "min_bytes" in expectation:
            return len(content.encode("utf-8")) >= int(expectation["min_bytes"])
        return True  # genuine readable file state
    except OSError:
        return False


def window_dismissed_verifier(expectation: dict, *, window_api: Any = None,
                              hwnd: Any = None) -> Optional[bool]:
    """Verify a modal dialog genuinely closed with a trusted Win32 probe."""
    if expectation.get("window_dismissed") is not True and expectation.get("kind") != "window_dismissed":
        return None
    if window_api is None or hwnd is None:
        return None
    check = getattr(window_api, "is_window_dismissed", None)
    if not callable(check):
        return None
    return bool(check(hwnd))


class TrustedVerifierRegistry:
    """Named internal verifiers; external/model-supplied verifiers are rejected."""

    def __init__(self) -> None:
        self._verifiers: dict[str, Callable[..., Optional[bool]]] = {}

    def register(self, name: str, verifier: Callable[..., Optional[bool]]) -> None:
        key = str(name or "").strip().lower()
        if not key or key in _FORBIDDEN_VERIFIERS:
            raise ValueError(f"Untrusted verifier name: {name}")
        if not callable(verifier):
            raise TypeError("verifier must be callable")
        self._verifiers[key] = verifier

    def get(self, name: str) -> Optional[Callable[..., Optional[bool]]]:
        key = str(name or "").strip().lower()
        if key in _FORBIDDEN_VERIFIERS:
            return None
        return self._verifiers.get(key)

    def names(self) -> list[str]:
        return sorted(self._verifiers)


class RecoveryController:
    """Bounded, replay-free resolution of uncertain action receipts."""

    def __init__(self, *, state_dir: Optional[Path] = None,
                 verifiers: Optional[TrustedVerifierRegistry] = None,
                 max_attempts: int = DEFAULT_MAX_ATTEMPTS,
                 max_seconds: float = DEFAULT_MAX_SECONDS,
                 clock: Callable[[], float] = time.time):
        self.state_dir = Path(state_dir) if state_dir is not None else controlled_state_dir()
        self.verifiers = verifiers or TrustedVerifierRegistry()
        self.max_attempts = max(1, int(max_attempts))
        self.max_seconds = float(max_seconds)
        self.clock = clock
        self._pending: dict[str, PendingReceipt] = {}
        self._journal_path = self.state_dir / "pending_receipts.json"
        self._load_persisted()

    def _load_persisted(self) -> None:
        """Reload durable UNKNOWN receipts so a restart never forgets a
        possibly-dispatched action (which would otherwise allow a replay)."""
        try:
            raw = json.loads(self._journal_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for key, row in list(raw.items())[:200]:
            if not isinstance(row, dict):
                continue
            try:
                scope_row = row.get("scope") or {}
                scope = HostScope(host=str(scope_row.get("host") or ""),
                                  conversation_id=str(scope_row.get("conversation_id") or ""),
                                  run_id=str(scope_row.get("run_id") or ""))
                record = PendingReceipt(
                    action_id=str(row.get("action_id") or ""), scope=scope,
                    window_identity=list(row.get("window_identity") or []),
                    fingerprint=str(row.get("fingerprint") or ""),
                    lifecycle=str(row.get("lifecycle") or "UNDISPATCHED"),
                    dispatched=bool(row.get("dispatched")),
                    attempts=int(row.get("attempts") or 0),
                    created_at=float(row.get("created_at") or 0),
                    updated_at=float(row.get("updated_at") or 0),
                    route=str(row.get("route") or "unsupported"),
                    reason_code=str(row.get("reason_code") or ""),
                    verification=dict(row.get("verification") or {}),
                    recovery_count=int(row.get("recovery_count") or 0),
                    error=str(row.get("error") or ""))
            except (TypeError, ValueError):
                continue
            if record.action_id:
                self._pending[self._key(scope, record.action_id)] = record

    @staticmethod
    def _key(scope: HostScope, action_id: str) -> str:
        return _strip_secrets(scope.key) + "|" + _strip_secrets(str(action_id))

    def begin(self, action_id: str, scope: HostScope, *, window_identity: list[Any],
              fingerprint: str = "", route: str = "unsupported",
              reason_code: str = "") -> PendingReceipt:
        record = PendingReceipt(action_id=str(action_id), scope=scope,
                                window_identity=list(window_identity or []),
                                fingerprint=str(fingerprint or ""),
                                lifecycle="UNDISPATCHED", route=route,
                                reason_code=reason_code,
                                created_at=self.clock(), updated_at=self.clock())
        self._pending[self._key(scope, action_id)] = record
        self._persist()
        return record

    def mark_dispatched(self, scope: HostScope, action_id: str, *, route: str = "",
                        reason_code: str = "") -> Optional[PendingReceipt]:
        record = self.get(scope, action_id)
        if record is None:
            return None
        record.dispatched = True
        record.attempts += 1
        record.lifecycle = "DISPATCHED_UNKNOWN"
        if route:
            record.route = route
        if reason_code:
            record.reason_code = reason_code
        record.updated_at = self.clock()
        self._persist()
        return record

    def mark_verified(self, scope: HostScope, action_id: str, *,
                      verification: Optional[dict] = None) -> Optional[PendingReceipt]:
        record = self.get(scope, action_id)
        if record is None:
            return None
        record.lifecycle = "VERIFIED"
        record.dispatched = False
        record.verification = dict(verification or {"verifier": "internal_observation"})
        record.updated_at = self.clock()
        self._persist()
        return record

    def get(self, scope: HostScope, action_id: str) -> Optional[PendingReceipt]:
        return self._pending.get(self._key(scope, action_id))

    def unresolved(self, scope: HostScope, window_identity: Optional[list[Any]] = None
                   ) -> list[PendingReceipt]:
        prefix = _strip_secrets(scope.key) + "|"
        out = []
        for key, record in self._pending.items():
            if not key.startswith(prefix) or record.lifecycle != "DISPATCHED_UNKNOWN":
                continue
            if window_identity is not None and record.window_identity != list(window_identity):
                continue
            out.append(record)
        return out

    def recover(self, scope: HostScope, action_id: str, *,
                fresh_observation: Any, expectation: dict,
                verifier: str = "internal_observation",
                window_identity: Optional[list[Any]] = None,
                reauth_required: bool = False,
                verifier_context: Optional[dict] = None) -> dict:
        """Attempt to verify a dispatched action without replaying input.

        Returns ``{"status": "VERIFIED"|"UNKNOWN"|"BLOCKED", "code": ...,
        "reason": ..., "record": ...}``.
        """
        record = self.get(scope, action_id)
        if record is None:
            return {"status": "UNKNOWN", "code": "NO_PENDING_RECEIPT",
                    "reason": "No pending action for this conversation"}
        if record.lifecycle == "VERIFIED":
            return {"status": "VERIFIED", "code": "OK", "reason": "Already verified",
                    "record": record.to_log_dict()}
        if record.lifecycle != "DISPATCHED_UNKNOWN" or not record.dispatched:
            return {"status": "BLOCKED", "code": "UNKNOWN_REQUIRES_VERIFICATION",
                    "reason": "Action was never dispatched; re-ground before retrying",
                    "record": record.to_log_dict()}
        if window_identity is not None and record.window_identity != list(window_identity):
            return {"status": "BLOCKED", "code": "CROSS_APP_REAUTH_REQUIRED",
                    "reason": "Window identity changed; obtain fresh authorization before recovery",
                    "record": record.to_log_dict()}
        if reauth_required:
            return {"status": "BLOCKED", "code": "FOREGROUND_AUTHORIZATION_REQUIRED",
                    "reason": "Re-authorization is required before recovery",
                    "record": record.to_log_dict()}
        if fresh_observation is None:
            return {"status": "UNKNOWN", "code": "STALE_OBSERVATION",
                    "reason": "A fresh observation is required to resolve UNKNOWN",
                    "record": record.to_log_dict()}
        if record.recovery_count >= self.max_attempts or (
                self.clock() - record.created_at) > self.max_seconds:
            record.error = "Recovery attempt or time bound exceeded"
            self._persist()
            return {"status": "UNKNOWN", "code": "RECOVERY_BOUND_EXCEEDED",
                    "reason": "Unable to verify the previous action; ask the user to inspect the window. "
                              "No input was replayed.",
                    "record": record.to_log_dict()}

        record.recovery_count += 1
        record.updated_at = self.clock()
        result = self._verify(fresh_observation, expectation or {}, verifier,
                              verifier_context or {})
        if result is True:
            self.mark_verified(scope, action_id, verification={
                "verifier": verifier, "kind": "trusted_postcondition"})
            return {"status": "VERIFIED", "code": "OK",
                    "reason": "Verified by trusted internal postcondition",
                    "record": record.to_log_dict()}
        record.error = "Trusted postcondition did not hold"
        self._persist()
        return {"status": "UNKNOWN",
                "code": "UNKNOWN_REQUIRES_VERIFICATION" if result is None else "VERIFICATION_FAILED",
                "reason": "Cannot confirm the previous action; ask the user to check the window. "
                          "No input was replayed.",
                "record": record.to_log_dict()}

    def _verify(self, observation: Any, expectation: dict, verifier: str,
                context: dict) -> Optional[bool]:
        fn = self.verifiers.get(verifier)
        if fn is None:
            return None
        try:
            return fn(observation, expectation, context)
        except Exception:
            return False

    def _persist(self) -> None:
        rows = list(self._pending.values())[-200:]
        with atomic_json_transaction(self._journal_path, default={}) as box:
            box["data"] = {self._key(record.scope, record.action_id): record.to_log_dict()
                           for record in rows}
            box["dirty"] = True

    def close(self) -> None:
        self._pending.clear()
