"""Persisted task state for DSH conversation compaction recovery.

Each run is stored as one JSON file so that a compacted DSH conversation can
resume with ``verified_steps``, ``pending_actions`` and ``recovery_point``
intact. Every write is atomic (temp file + ``os.replace``).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

__all__ = ["TaskStateStore", "default_state_dir"]


def default_state_dir() -> Path:
    root = os.environ.get("LOCALAPPDATA")
    base = Path(root) if root else Path.home() / "AppData" / "Local"
    return base / "Rivulet" / "dsh_runs"


class TaskStateStore:
    """Atomic JSON task-state store keyed by ``run_id``."""

    def __init__(self, path: Optional[str | Path] = None, *,
                 clock: Callable[[], float] = time.time):
        self.path = Path(path) if path is not None else default_state_dir()
        self.clock = clock
        self._lock = threading.RLock()

    def _file(self, run_id: str) -> Path:
        key = str(run_id or "")
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", key)[:48] or "run"
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]
        return self.path / f"{safe}_{digest}.json"

    def _read(self, run_id: str) -> Optional[dict]:
        try:
            data = json.loads(self._file(run_id).read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def _write(self, run_id: str, record: dict) -> dict:
        self.path.mkdir(parents=True, exist_ok=True)
        target = self._file(run_id)
        tmp = target.with_name(target.name + f".{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(json.dumps(record, ensure_ascii=False, sort_keys=True),
                           encoding="utf-8")
            os.replace(tmp, target)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return record

    def _blank(self, run_id: str, goal: str = "") -> dict:
        now = float(self.clock())
        return {
            "run_id": str(run_id),
            "goal": str(goal or ""),
            "verified_steps": [],
            "pending_actions": [],
            "recovery_point": None,
            "status": "active",
            "updated_at": now,
        }

    def create(self, run_id: str, goal: str = "", *, force: bool = False) -> dict:
        with self._lock:
            existing = self._read(run_id)
            if existing is not None and not force:
                if goal and not existing.get("goal"):
                    existing["goal"] = str(goal)
                    existing["updated_at"] = float(self.clock())
                    return self._write(run_id, existing)
                return existing
            record = self._blank(run_id, goal)
            return self._write(run_id, record)

    def load(self, run_id: str) -> Optional[dict]:
        with self._lock:
            return self._read(run_id)

    def set_status(self, run_id: str, status: str) -> dict:
        with self._lock:
            record = self.load(run_id) or self._blank(run_id)
            record["status"] = str(status)
            record["updated_at"] = float(self.clock())
            return self._write(run_id, record)

    def append_verified(self, run_id: str, step: dict) -> dict:
        with self._lock:
            record = self.load(run_id) or self._blank(run_id)
            steps = list(record.get("verified_steps") or [])
            steps.append(dict(step or {}))
            record["verified_steps"] = steps
            record["recovery_point"] = {
                "last_verified_index": len(steps) - 1,
                "last_action": (dict(step or {}).get("action") or ""),
                "updated_at": float(self.clock()),
            }
            record["updated_at"] = float(self.clock())
            return self._write(run_id, record)

    def set_pending(self, run_id: str, actions: list[dict]) -> dict:
        with self._lock:
            record = self.load(run_id) or self._blank(run_id)
            record["pending_actions"] = [dict(a) if isinstance(a, dict) else a
                                         for a in (actions or [])]
            record["updated_at"] = float(self.clock())
            return self._write(run_id, record)

    def set_recovery(self, run_id: str, point: Any) -> dict:
        with self._lock:
            record = self.load(run_id) or self._blank(run_id)
            record["recovery_point"] = point
            record["updated_at"] = float(self.clock())
            return self._write(run_id, record)

    def record_action(self, run_id: str, action_record: dict) -> dict:
        """Record an action lifecycle transition without claiming verification."""
        with self._lock:
            record = self.load(run_id) or self._blank(run_id)
            pending = list(record.get("pending_actions") or [])
            entry = dict(action_record or {})
            aid = entry.get("action_id")
            if aid:
                for idx, item in enumerate(pending):
                    if isinstance(item, dict) and item.get("action_id") == aid:
                        item.update(entry)
                        entry = item
                        pending[idx] = entry
                        break
                else:
                    pending.append(entry)
            else:
                pending.append(entry)
            record["pending_actions"] = pending
            record["updated_at"] = float(self.clock())
            return self._write(run_id, record)

    def resume(self, run_id: str) -> Optional[dict]:
        with self._lock:
            record = self._read(run_id)
            if record is None:
                return None
            record["status"] = "running"
            record["updated_at"] = float(self.clock())
            return self._write(run_id, record)

    def list_runs(self) -> list[dict]:
        with self._lock:
            if not self.path.exists():
                return []
            runs = []
            for item in self.path.glob("*.json"):
                try:
                    data = json.loads(item.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and data.get("run_id"):
                        runs.append(data)
                except (OSError, ValueError):
                    continue
            return sorted(runs, key=lambda r: float(r.get("updated_at") or 0.0), reverse=True)
