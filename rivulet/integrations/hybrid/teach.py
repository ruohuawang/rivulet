"""Shared Teach lifecycle and DemonstrationInterpreter (Tasks 5.2–5.4, 5.8).

Builds on the existing native recorder and FFmpeg video importer while adding
a host-independent service layer, explicit capture/import limits, a structured
``DemonstrationInterpreter`` interface and honest ``needs_review`` marking for
steps that cannot be inferred from pixels alone.
"""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from rivulet.integrations.hybrid.authorization import atomic_json_transaction, controlled_state_dir
from rivulet.integrations.hybrid.contracts import CoreError, HostScope, _strip_secrets

__all__ = [
    "CAPTURE_LIMITS", "DemonstrationInterpreter", "ModelProviderInterpreter",
    "HostAgentInterpreter", "TeachService",
]

CAPTURE_LIMITS = {
    "max_duration_s": 600.0,
    "max_events": 2000,
    "max_frames": 240,
    "max_frame_bytes": 2 * 1024 * 1024,
    "max_video_bytes": 256 * 1024 * 1024,
    "max_video_seconds": 600.0,
    "max_samples": 120,
    "min_frame_interval_s": 0.2,
}


class DemonstrationInterpreter:
    """Structured understanding of ordered frame groups.

    Implementations return a list of step dicts with ``action``, ``target``,
    ``visible_before``, ``visible_after``, ``parameter_candidates``,
    ``time_range``, ``confidence`` (informational only) and ``needs_review``.
    Video evidence can never supply real UIA IDs, key contents or raw input
    events; uncertain steps must be marked ``needs_review=True``.
    """

    def interpret(self, ordered_frames: list[dict], events: Optional[list[dict]] = None,
                  *, goal: str = "", cancel: Optional[Callable[[], bool]] = None) -> dict:
        raise NotImplementedError


class ModelProviderInterpreter(DemonstrationInterpreter):
    """Native host model provider adapter (injected, never called directly)."""

    def __init__(self, provider: Callable[[dict], Any]):
        self.provider = provider

    def interpret(self, ordered_frames: list[dict], events: Optional[list[dict]] = None,
                  *, goal: str = "", cancel: Optional[Callable[[], bool]] = None) -> dict:
        if cancel and cancel():
            raise CoreError("CANCELLED", "Cancelled")
        payload = {"goal": goal, "frames": ordered_frames,
                   "events": list(events or []), "source": "ordered_frame_groups"}
        out = self.provider(payload)
        return self._normalize(out)

    @staticmethod
    def _normalize(out: Any) -> dict:
        if not isinstance(out, dict):
            return {"steps": [], "needs_review": True,
                    "reason": "Interpreter returned no structured steps"}
        steps = list(out.get("steps") or [])
        for step in steps:
            if isinstance(step, dict):
                step.setdefault("needs_review", True)
                step.setdefault("evidence", "video_frame_group")
        return {"steps": steps, "needs_review": bool(out.get("needs_review", True)),
                "reason": out.get("reason", "")}


class HostAgentInterpreter(DemonstrationInterpreter):
    """DSH host Agent adapter for structured ordered-frame understanding."""

    def __init__(self, agent_callback: Callable[[dict], Any]):
        self.agent_callback = agent_callback

    def interpret(self, ordered_frames: list[dict], events: Optional[list[dict]] = None,
                  *, goal: str = "", cancel: Optional[Callable[[], bool]] = None) -> dict:
        if cancel and cancel():
            raise CoreError("CANCELLED", "Cancelled")
        return ModelProviderInterpreter._normalize(self.agent_callback({
            "goal": goal, "ordered_frames": ordered_frames,
            "events": list(events or []), "allow_model_transfer": False,
        }))


class TeachService:
    """Single Teach backend shared by native UI and DSH tools."""

    def __init__(self, *, base_dir: Optional[Path] = None,
                 interpreter: Optional[DemonstrationInterpreter] = None,
                 open_native_panel: Optional[Callable[[], Any]] = None,
                 consent: Optional[Callable[[dict, str], bool]] = None,
                 limits: Optional[dict] = None,
                 clock: Callable[[], float] = time.time):
        self.base_dir = Path(base_dir) if base_dir is not None else controlled_state_dir()
        self.interpreter = interpreter
        self.open_native_panel = open_native_panel
        self.consent = consent or (lambda _r, _p: False)
        self.limits = {**CAPTURE_LIMITS, **(limits or {})}
        self.clock = clock
        self._operations_path = self.base_dir / "teach_operations.json"

    def _teach(self):
        from rivulet.integrations import dsh_teach
        return dsh_teach

    def _operation(self, op: str, *, scope: HostScope, progress: float = 0.0,
                   status: str = "RUNNING", details: Optional[dict] = None) -> dict:
        operation_id = uuid.uuid4().hex
        record = {"operation_id": operation_id, "op": op, "status": status,
                  "progress": progress, "scope": scope.to_dict(),
                  "ts": self.clock(), "details": dict(details or {})}

        def _save(box_data: dict) -> dict:
            rows = box_data.setdefault("operations", [])
            rows.append(record)
            box_data["operations"] = rows[-200:]
            return box_data

        with atomic_json_transaction(self._operations_path, default={}, mutate=_save):
            pass
        return record

    def operation_status(self, operation_id: str) -> dict:
        with atomic_json_transaction(self._operations_path, default={}) as box:
            for row in (box["data"] or {}).get("operations", []):
                if row.get("operation_id") == operation_id:
                    return dict(row)
        return {"operation_id": operation_id, "status": "NOT_FOUND"}

    def start(self, scope: HostScope, *, goal: str, window: dict,
              provider: Any = None, capture: Optional[Callable] = None,
              native_window: Optional[int] = None) -> dict:
        """Start an authorized recording with explicit scope and limits."""
        if not self.consent(window, "record"):
            raise CoreError("BLOCKED_POLICY", "Recording was not approved", status="BLOCKED")
        operation = self._operation("teach_start", scope=scope, status="RUNNING")
        teach = self._teach()
        recording = teach.start_recording(
            str(_strip_secrets(scope.conversation_id or scope.run_id or "dsh")),
            str(goal or ""), sensitive_redaction=True, capture=capture,
            base_dir=self.base_dir, provider=provider, native_window=native_window)
        recording["scope"] = scope.to_dict()
        recording["limits"] = dict(self.limits)
        recording["operation_id"] = operation["operation_id"]
        return recording

    def pause(self, paused: bool = True) -> dict:
        self._teach().pause_recording(bool(paused))
        return {"paused": bool(paused), "code": "OK"}

    def resume(self) -> dict:
        return self.pause(False)

    def record_event(self, event: dict) -> dict:
        teach = self._teach()
        active = getattr(teach._recorder(), "_active", None)
        if not active:
            raise CoreError("RECORDING_ACTIVE", "No active recording")
        count = len((active.get("recording") or {}).get("events") or [])
        if count >= self.limits["max_events"]:
            raise CoreError("RECORDING_ACTIVE", "Recording event limit reached")
        started = float((active.get("recording") or {}).get("started_monotonic") or 0)
        if self.clock() - started > self.limits["max_duration_s"]:
            raise CoreError("RECORDING_ACTIVE", "Recording duration limit reached")
        return {"event": teach.record_event(event), "code": "OK"}

    def stop(self, scope: HostScope) -> dict:
        recording = self._teach().stop_recording()
        if isinstance(recording, dict):
            recording["scope"] = scope.to_dict()
        self._operation("teach_stop", scope=scope, progress=1.0, status="DONE")
        return recording

    def cancel(self, scope: HostScope) -> dict:
        self._teach().cancel_recording()
        self._operation("teach_cancel", scope=scope, status="CANCELLED")
        return {"cancelled": True, "code": "OK"}

    def import_video(self, scope: HostScope, *, video_path: str,
                     allow_model_transfer: bool = False,
                     inferred_events: Optional[list[dict]] = None,
                     ffmpeg: Optional[str] = None) -> dict:
        """Import user-selected local video with size/duration/sample limits."""
        path = Path(str(video_path or "")).expanduser()
        if not path.is_file():
            raise CoreError("INVALID_PARAMETERS", "Video file does not exist")
        if path.stat().st_size > self.limits["max_video_bytes"]:
            raise CoreError("INVALID_PARAMETERS", "Video file exceeds size limit")
        if not self.consent({"title": str(path.name)}, "video"):
            raise CoreError("BLOCKED_POLICY", "Video import was not approved", status="BLOCKED")
        operation = self._operation("teach_import_video", scope=scope, status="RUNNING")
        teach = self._teach()
        result = teach.import_video(
            str(path), ffmpeg=ffmpeg, native_events=None,
            inferred_events=inferred_events, output_dir=str(self.base_dir / "video_frames"))
        frames = list(result.get("frames") or [])
        if len(frames) > self.limits["max_samples"]:
            frames = frames[:self.limits["max_samples"]]
            result["frames"] = frames
            result["truncated"] = True
        result["allow_model_transfer"] = bool(allow_model_transfer)
        result["operation_id"] = operation["operation_id"]
        result["needs_review"] = True
        return result

    def get_frames(self, trajectory: dict, *, offset: int = 0, limit: int = 3,
                   allow_model_transfer: bool = False) -> dict:
        """Return an ordered frame group; model transfer requires explicit consent."""
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 3:
            raise CoreError("INVALID_PARAMETERS", "offset >= 0 and 1 <= limit <= 3 required")
        teach = self._teach()
        frames = sorted(trajectory.get("frames") or trajectory.get("ordered_frames") or [],
                        key=lambda f: float(f.get("source_ts", f.get("ts", 0))))
        batch = teach.ordered_image_batch({"frames": frames[offset:offset + limit]})
        return {"batch": batch, "total": len(frames), "offset": offset,
                "allow_model_transfer": bool(allow_model_transfer),
                "needs_review": True, "code": "OK"}

    def annotate(self, trajectory: dict, annotations: list[dict],
                 *, scope: HostScope) -> dict:
        if not isinstance(annotations, list) or len(annotations) > 100:
            raise CoreError("INVALID_PARAMETERS", "At most 100 annotations are allowed")
        out = dict(trajectory or {})
        out["annotations"] = list(annotations)
        self._operation("teach_annotate", scope=scope, status="DONE")
        return out

    def interpret(self, ordered_frames: list[dict], *, events: Optional[list[dict]] = None,
                  goal: str = "", allow_model_transfer: bool = False,
                  cancel: Optional[Callable[[], bool]] = None) -> dict:
        """Interpret ordered frame groups only when the user permits model transfer."""
        if not allow_model_transfer or self.interpreter is None:
            return {"steps": [], "needs_review": True, "status": "MANUAL_ANNOTATION_REQUIRED",
                    "reason": "No model transfer consent or no interpreter; annotate manually"}
        return self.interpreter.interpret(ordered_frames, events, goal=goal, cancel=cancel)

    def extract(self, trajectory: dict, *, skill_id: str, goal: str,
                parameters: Optional[dict] = None, version: int = 1) -> dict:
        teach = self._teach()
        skill = teach.extract_skill(trajectory or {}, skill_id=skill_id, goal=goal,
                                    parameters=parameters, version=version)
        # Steps inferred purely from video frames are never auto-verified.
        from rivulet.integrations.hybrid.skills import migrate_skill
        doc = migrate_skill(skill)
        if trajectory.get("source") == "video":
            doc["status"] = "needs_review"
            doc["needs_review"] = True
            for step in doc["steps"]:
                step.setdefault("needs_review", True)
        return doc

    def edit(self, skill: dict, *, expected_revision: Optional[int] = None) -> dict:
        from rivulet.integrations.hybrid.skills import SkillRegistry
        return SkillRegistry(base_dir=self.base_dir).save_draft(
            skill, expected_revision=expected_revision)

    def register(self, skill_id: str, *, revision: Optional[int] = None,
                 consent: bool = False) -> dict:
        if not consent:
            raise CoreError("BLOCKED_POLICY", "User confirmation is required for registration",
                            status="BLOCKED")
        from rivulet.integrations.hybrid.skills import SkillRegistry
        return SkillRegistry(base_dir=self.base_dir).register(skill_id, revision=revision)

    def history(self) -> list[dict]:
        with atomic_json_transaction(self._operations_path, default={}) as box:
            return list((box["data"] or {}).get("operations", []))

    def open_panel(self) -> dict:
        """DSH can open the same native Teach panel for local authorization/edit."""
        if self.open_native_panel is None:
            return {"opened": False, "reason": "Native Teach panel is unavailable in this host"}
        result = self.open_native_panel()
        return {"opened": True, "result": result}
