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
    "HostAgentInterpreter", "TeachService", "sanitize_interpreted_steps",
    "steps_to_annotations", "INTERPRET_ACTIONS",
]

INTERPRET_ACTIONS = frozenset(("click", "right_click", "double_click", "type",
                               "scroll", "key", "verify"))
# Fields a video interpreter may never supply as real control identity/input.
_FORBIDDEN_STEP_KEYS = frozenset((
    "automation_id", "automationId", "element_id", "element_ref", "hwnd", "pid",
    "window_handle", "x", "y", "x1", "y1", "x2", "y2", "coordinates", "point",
    "mouse_x", "mouse_y", "cursor", "raw_text", "typed_text", "input_value",
))
_TARGET_KEYS = ("name", "role", "control_type", "text", "tag", "description")
_MAX_TEXT = 200
_MAX_STEPS_PER_BATCH = 20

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


def _clean_text(value: Any) -> str:
    return str(value if value is not None else "").strip()[:_MAX_TEXT]


def _clean_target(raw: Any) -> dict:
    """Keep only semantic target candidates; never UIA IDs, handles or coordinates."""
    out: dict = {}
    if isinstance(raw, str):
        text = _clean_text(raw)
        return {"name": text} if text else {}
    if not isinstance(raw, dict):
        return {}
    for key in _TARGET_KEYS:
        value = raw.get(key)
        if isinstance(value, (str, int, float)) and str(value).strip():
            out[key] = _clean_text(value)
    return out


def _clean_target_list(raw: Any) -> list[dict]:
    items = raw if isinstance(raw, list) else []
    cleaned = []
    for item in items[:_MAX_STEPS_PER_BATCH]:
        target = _clean_target(item)
        if target:
            cleaned.append(target)
    return cleaned


def _clean_str_list(raw: Any) -> list[str]:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    return [_clean_text(x) for x in raw[:10] if _clean_text(x)]


def sanitize_interpreted_steps(steps: Any, *, frame_indices: Optional[list[int]] = None,
                               source: str = "video_interpreter") -> list[dict]:
    """Normalize model/agent steps for video demonstrations.

    Guarantees: no fabricated UIA AutomationId/window handles/coordinates or
    literal input text; every step keeps ``needs_review=True``; text/keys the
    model suggests become ``parameter_candidates`` rather than real input.
    """
    result: list[dict] = []
    default_indices = [i for i in (frame_indices or []) if isinstance(i, int)]
    for raw in (steps if isinstance(steps, list) else [])[:_MAX_STEPS_PER_BATCH]:
        if not isinstance(raw, dict):
            continue
        action = str(raw.get("action") or "").strip().lower()
        if action not in INTERPRET_ACTIONS:
            continue
        params: dict = {}
        candidates: dict = {}
        raw_params = raw.get("params") if isinstance(raw.get("params"), dict) else {}
        if action in ("click", "right_click", "double_click", "scroll"):
            clicks = raw_params.get("clicks")
            if isinstance(clicks, (int, float)) and not isinstance(clicks, bool):
                clicks = int(max(-20, min(20, clicks)))
                if clicks:
                    params["clicks"] = clicks
            button = str(raw_params.get("button") or "").strip().lower()
            if button in ("left", "right", "middle"):
                params["button"] = button
        if action == "type":
            # Real typed content can never be read from pixels; require a parameter.
            params["text"] = "{input_value}"
            for key in ("text", "value", "input_text", "raw_text"):
                value = raw_params.get(key) or raw.get(key)
                if value not in (None, ""):
                    candidates["text"] = _clean_text(value)
        if action == "key":
            keys = raw_params.get("keys") or raw.get("keys")
            if keys not in (None, "", []):
                candidates["keys"] = keys if isinstance(keys, list) else [_clean_text(keys)]
        raw_candidates = raw.get("parameter_candidates")
        if isinstance(raw_candidates, dict):
            for key, value in raw_candidates.items():
                if str(key) in _FORBIDDEN_STEP_KEYS:
                    continue
                if isinstance(value, (str, int, float, bool)):
                    candidates[str(key)[:64]] = (_clean_text(value)
                                                 if isinstance(value, str) else value)
        target = _clean_target(raw.get("target") or raw.get("semantic_target"))
        target_candidates = _clean_target_list(
            raw.get("target_candidates") or raw.get("alternatives"))
        if target and not target_candidates:
            target_candidates = [dict(target)]
        evidence = raw.get("evidence_frames") or raw.get("evidence") or []
        indices: list[int] = []
        for item in evidence if isinstance(evidence, list) else []:
            if isinstance(item, int) and not isinstance(item, bool):
                indices.append(item)
            elif isinstance(item, dict) and isinstance(item.get("frame_index"), int):
                indices.append(item["frame_index"])
        if not indices:
            indices = list(default_indices)
        time_range = raw.get("time_range")
        if not (isinstance(time_range, list) and len(time_range) == 2
                and all(isinstance(v, (int, float)) and not isinstance(v, bool)
                        for v in time_range)):
            time_range = [float(i) for i in indices[:1]] * 2 if indices else []
        try:
            confidence = float(raw.get("confidence", 0.5))
        except (TypeError, ValueError):
            confidence = 0.5
        confidence = max(0.0, min(1.0, confidence))
        result.append({
            "action": action,
            "target": target,
            "target_candidates": target_candidates,
            "params": params,
            "parameter_candidates": candidates,
            "preconditions": _clean_str_list(raw.get("preconditions")),
            "postconditions": _clean_str_list(raw.get("postconditions")),
            "time_range": time_range,
            "evidence_frames": indices,
            "confidence": confidence,
            "needs_review": True,
            "source": source,
            "observed": False,
        })
    return result


def steps_to_annotations(steps: list[dict]) -> list[dict]:
    """Convert sanitized interpreted steps into editable draft annotations."""
    annotations: list[dict] = []
    for step in steps if isinstance(steps, list) else []:
        if not isinstance(step, dict):
            continue
        target = step.get("target") if isinstance(step.get("target"), dict) else {}
        frames = step.get("evidence_frames") or []
        ts = float(frames[0]) if frames else float((step.get("time_range") or [0])[0] or 0)
        evidence = [{"kind": "video_frame", "frame_index": i, "ts": float(i)}
                    for i in frames if isinstance(i, (int, float))]
        annotations.append({
            "action": step.get("action", "click"),
            "ts": ts,
            "params": dict(step.get("params") or {}),
            "uia": {"name": str(target.get("name") or ""), "automation_id": "",
                    "control_type": str(target.get("role") or target.get("control_type") or "")},
            "window": {"window_title": ""},
            "observed": False,
            "confidence": float(step.get("confidence", 0.5) or 0.5),
            "evidence": evidence or [{"kind": "video_frame", "ts": ts}],
            "needs_review": True,
            "inferred": True,
            "parameter_candidates": dict(step.get("parameter_candidates") or {}),
            "target_candidates": list(step.get("target_candidates") or []),
            "preconditions": list(step.get("preconditions") or []),
            "postconditions": list(step.get("postconditions") or []),
            "source": str(step.get("source") or "video_interpreter"),
        })
    return annotations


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
        steps = sanitize_interpreted_steps(out.get("steps"), source="model_provider")
        reason = str(out.get("reason") or "")
        if not steps and not reason:
            reason = "Interpreter returned no usable steps"
        return {"steps": steps, "needs_review": True, "reason": reason}


class HostAgentInterpreter(DemonstrationInterpreter):
    """DSH host Agent adapter for structured ordered-frame understanding."""

    def __init__(self, agent_callback: Callable[[dict], Any]):
        self.agent_callback = agent_callback

    def interpret(self, ordered_frames: list[dict], events: Optional[list[dict]] = None,
                  *, goal: str = "", cancel: Optional[Callable[[], bool]] = None) -> dict:
        if cancel and cancel():
            raise CoreError("CANCELLED", "Cancelled")
        normalized = ModelProviderInterpreter._normalize(self.agent_callback({
            "goal": goal, "ordered_frames": ordered_frames,
            "frames": ordered_frames,
            "events": list(events or []), "allow_model_transfer": False,
        }))
        for step in normalized.get("steps") or []:
            if isinstance(step, dict):
                step["source"] = "host_agent"
                step["needs_review"] = True
        return normalized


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

    @staticmethod
    def _ordered_frames(ordered_frames: Any) -> list[dict]:
        frames = [dict(f) for f in (ordered_frames or []) if isinstance(f, dict)]
        return sorted(frames, key=lambda f: float(
            f.get("source_ts", f.get("ts", 0.0)) or 0.0))

    @staticmethod
    def _frame_index(frame: dict, position: int) -> int:
        value = frame.get("frame_index", frame.get("index"))
        return int(value) if isinstance(value, int) and not isinstance(value, bool) else position

    def interpret(self, ordered_frames: list[dict], *, events: Optional[list[dict]] = None,
                  goal: str = "", allow_model_transfer: bool = False,
                  cancel: Optional[Callable[[], bool]] = None,
                  batch_size: int = 3, scope: Optional[HostScope] = None) -> dict:
        """Interpret ordered frame groups in chronological batches.

        Only runs when the user permits model transfer and an interpreter is
        injected; otherwise returns ``MANUAL_ANNOTATION_REQUIRED`` so the
        manual annotation path stays available. Results are always editable
        draft steps with ``needs_review=True`` and never contain fabricated
        UIA IDs, input text or desktop coordinates.
        """
        if not allow_model_transfer or self.interpreter is None:
            return {"steps": [], "needs_review": True, "status": "MANUAL_ANNOTATION_REQUIRED",
                    "reason": "No model transfer consent or no interpreter; annotate manually"}
        frames = self._ordered_frames(ordered_frames)
        if not frames:
            return {"steps": [], "needs_review": True, "status": "MANUAL_ANNOTATION_REQUIRED",
                    "reason": "No ordered frames are available for interpretation"}
        size = max(1, min(3, int(batch_size or 3)))
        all_steps: list[dict] = []
        batch_count = 0
        reason = ""
        for offset in range(0, len(frames), size):
            if cancel and cancel():
                raise CoreError("CANCELLED", "Cancelled")
            batch = frames[offset:offset + size]
            indices = [self._frame_index(f, offset + i) for i, f in enumerate(batch)]
            batch_count += 1
            try:
                result = self.interpreter.interpret(batch, events, goal=goal, cancel=cancel)
            except CoreError as exc:
                if exc.code == "CANCELLED":
                    raise
                reason = f"batch {batch_count} failed: {exc.message}"
                return {"steps": all_steps, "needs_review": True,
                        "status": "MANUAL_ANNOTATION_REQUIRED", "reason": reason,
                        "batches": batch_count, "frame_count": len(frames)}
            except Exception as exc:
                reason = f"batch {batch_count} failed: {exc}"
                return {"steps": all_steps, "needs_review": True,
                        "status": "MANUAL_ANNOTATION_REQUIRED", "reason": reason,
                        "batches": batch_count, "frame_count": len(frames)}
            raw_steps = result.get("steps") if isinstance(result, dict) else []
            source = "video_interpreter"
            if isinstance(raw_steps, list) and raw_steps and isinstance(raw_steps[0], dict):
                source = str(raw_steps[0].get("source") or "video_interpreter")
            cleaned = sanitize_interpreted_steps(raw_steps, frame_indices=indices, source=source)
            for step in cleaned:
                step["batch"] = batch_count
                step["frame_indices"] = indices
                if not step.get("time_range") and indices:
                    ts = [float(f.get("source_ts", f.get("ts", 0.0)) or 0.0) for f in batch]
                    step["time_range"] = [min(ts), max(ts)]
            all_steps.extend(cleaned)
            if isinstance(result, dict) and result.get("reason"):
                reason = str(result.get("reason"))
        status = "INTERPRETED_DRAFT" if all_steps else "MANUAL_ANNOTATION_REQUIRED"
        if not all_steps and not reason:
            reason = "Interpreter returned no usable steps; annotate manually"
        out = {"steps": all_steps, "needs_review": True, "status": status,
               "reason": reason, "batches": batch_count, "frame_count": len(frames),
               "goal": str(goal or "")}
        if scope is not None:
            self._operation("teach_interpret", scope=scope, progress=1.0,
                            status="DONE" if all_steps else "NEEDS_REVIEW",
                            details={"steps": len(all_steps), "batches": batch_count})
        return out

    def interpret_trajectory(self, trajectory: dict, *, scope: HostScope, goal: str = "",
                             allow_model_transfer: bool = False,
                             cancel: Optional[Callable[[], bool]] = None) -> dict:
        """Interpret a video trajectory and return draft-ready annotations."""
        teach = self._teach()
        trajectory = dict(trajectory or {})
        frames = teach.ordered_image_batch(trajectory)
        result = self.interpret(frames, goal=goal or str(trajectory.get("goal") or ""),
                                allow_model_transfer=allow_model_transfer,
                                cancel=cancel, scope=scope)
        annotations = steps_to_annotations(result.get("steps") or [])
        result["annotations"] = annotations
        return result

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
