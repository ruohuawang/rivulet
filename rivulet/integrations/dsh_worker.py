"""Persistent JSONL stdio worker for DSH CUA v1.1.1.

The worker owns no Agent Loop: the DSH conversation plans, and this process
captures observations, validates grounding tokens, dispatches one desktop input
at a time and records verification evidence. All dependencies are injectable so
unit tests run headlessly on any OS.
"""
from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from rivulet import __version__ as RIVULET_VERSION
from rivulet.integrations.cua_schema import (
    ALL_ACTIONS,
    DEFAULT_HEARTBEAT_S,
    INPUT_ACTIONS,
    PROTOCOL_VERSION,
    CuaError,
    validate_action_params,
)
from rivulet.integrations.hybrid.contracts import CoreError
from rivulet.integrations.dsh_lease import DesktopLease
from rivulet.integrations.dsh_perception import ObservationRing
from rivulet.integrations.dsh_state import TaskStateStore
from rivulet.stream.actions import ActionCommand, CoordMapper
from rivulet.stream.executor import ActionExecutor
from rivulet.stream import screen as screen_module
from rivulet.stream.screen import ScreenFrame, capture_frame
from rivulet.vision.key_policy import check_combo

__all__ = ["WorkerContext", "DshWorker", "execute_action", "CAPABILITIES", "main"]

CAPABILITIES = (
    "screenshot", "observe", "wait_for_change", "verify",
    "click", "right_click", "double_click", "move", "drag", "scroll", "type", "key",
    "observation_tokens", "lease", "state", "ring", "heartbeat", "teach", "skill",
    "hybrid_core", "route", "capability_routing", "browser", "teach_full",
    "skill_runtime", "version_check",
)


class WorkerContext:
    """Injectable dependencies and lifecycle shared by the worker and dsh_tool."""

    def __init__(
        self,
        *,
        capture: Optional[Callable[[], ScreenFrame]] = None,
        executor: Optional[Any] = None,
        executor_factory: Optional[Callable[[], Any]] = None,
        lease: Optional[DesktopLease] = None,
        state: Optional[TaskStateStore] = None,
        perception: Optional[ObservationRing] = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        owner: str = "dsh-worker",
        session_id: str = "",
        run_id: str = "",
        path: Optional[str | Path] = None,
        blocked_combos: Optional[list[str]] = None,
        heartbeat_s: float = DEFAULT_HEARTBEAT_S,
        emit: Optional[Callable[[dict], None]] = None,
        background: bool = False,
        background_desktop=None,
        consent=None,
    ):
        self.clock = clock
        self.sleep = sleep
        self.owner = str(owner or "dsh-worker")
        self.session_id = str(session_id or "")
        self.run_id = str(run_id or "")
        self.blocked_combos = blocked_combos
        self.background = bool(background)
        self.cancelled = set()
        self.cancel_lock = threading.Lock()
        self.current_request_id = ""
        self.transport_closed = False
        self.cancel_callback = None
        self.recording_owner = None
        self.background_sessions = None
        if self.background:
            from rivulet.integrations.dsh_background import BackgroundSessions, request_desktop_consent
            self.background_sessions = BackgroundSessions(
                self, desktop=background_desktop, consent=consent or request_desktop_consent)
        self.heartbeat_s = float(heartbeat_s)
        self.capture = capture or (lambda: capture_frame(max_edge=1600, quality=75))
        self._executor = executor
        self.executor_factory = executor_factory or (lambda: ActionExecutor())
        base = Path(path) if path is not None else None
        self.path = base
        self.lease = lease or DesktopLease(base / "dsh_lease.json" if base else None,
                                          clock=self.clock, sleep=self.sleep)
        self.state = state or TaskStateStore(base / "dsh_runs" if base else None,
                                            clock=self.clock)
        self.perception = perception or ObservationRing(
            capture=self.capture, clock=self.clock, sleep=self.sleep)
        self.emit = emit or (lambda msg: None)
        self._stop_event = threading.Event()
        self._heartbeat_thread: Optional[threading.Thread] = None
        self._emit_lock = threading.RLock()

    def get_executor(self) -> Any:
        if self._executor is None:
            self._executor = self.executor_factory()
        return self._executor

    def request_cancelled(self) -> bool:
        with self.cancel_lock:
            cancelled = self.transport_closed or self.current_request_id in self.cancelled
        return cancelled or bool(self.cancel_callback and self.cancel_callback())

    def emit_line(self, message: dict) -> None:
        with self._emit_lock:
            self.emit(message)

    def start_heartbeat(self) -> None:
        if self._heartbeat_thread and self._heartbeat_thread.is_alive():
            return
        self._stop_event.clear()

        def beat():
            while not self._stop_event.wait(self.heartbeat_s):
                try:
                    if self.recording_owner:
                        self.lease.renew(self.recording_owner, ttl_s=120)
                    self.emit_line({"type": "heartbeat", "ts": self.clock()})
                except Exception:
                    pass

        self._heartbeat_thread = threading.Thread(
            target=beat, name="rivulet-dsh-heartbeat", daemon=True)
        self._heartbeat_thread.start()

    def stop_heartbeat(self) -> None:
        self._stop_event.set()
        thread, self._heartbeat_thread = self._heartbeat_thread, None
        if thread and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def shutdown(self) -> None:
        self.stop_heartbeat()
        if self.background:
            try:
                self.background_sessions.close()
            finally:
                self.perception.stop()
            return
        try:
            self.lease.cleanup_input_state()
        finally:
            try:
                self.lease.release(self.owner)
            finally:
                self.perception.stop()


def _frame_dict(frame: Any) -> dict:
    if isinstance(frame, dict):
        return frame
    if hasattr(frame, "meta"):
        return frame.meta()
    return {k: getattr(frame, k) for k in (
        "width", "height", "phys_width", "phys_height", "seq", "ts")
        if hasattr(frame, k)}


def _attach_observation(result: dict, obs: Any) -> dict:
    """Attach screenshot/token without ever changing the action status."""
    if obs is None:
        return result
    try:
        payload = obs.as_dict()
        result["observation"] = payload
        result["frame"] = payload["frame"]
        result["image"] = payload["image"]
        result["observation_token"] = payload["token"]
    except Exception as exc:  # pragma: no cover - defensive attachment isolation
        result["details"]["attachment_error"] = str(exc)
    return result


def execute_action(params: dict, context: WorkerContext, *,
                   enforce_lease: bool = True,
                   enforce_token: bool = True) -> dict:
    """Shared action/observation core used by both ``dsh_worker`` and ``dsh_tool``.

    Returns a dict with ``action_id``, ``status``, ``code``, ``error``, ``details``,
    ``observation``, ``elapsed_ms``, ``frame``, ``image`` and ``observation_token``.
    """
    params = dict(params or {})
    start = float(context.clock())
    action = params.get("action")
    action_id = str(params.get("action_id") or uuid.uuid4().hex)
    result: dict[str, Any] = {
        "action_id": action_id,
        "action": action,
        "status": "NOT_EXECUTED",
        "code": "OK",
        "error": "",
        "details": {},
        "observation": None,
        "elapsed_ms": 0.0,
    }
    run_id = str(params.get("run_id") or context.run_id or "")
    before_obs = None
    fresh_obs = None

    def finish(obs: Any = None) -> dict:
        try:
            _attach_observation(result, obs if obs is not None else fresh_obs)
        finally:
            result["elapsed_ms"] = round((float(context.clock()) - start) * 1000.0, 2)
        return result

    def fail(code: str, message: str, *, status: str = "FAILED",
             details: Optional[dict] = None, obs: Any = None) -> dict:
        if status == "FAILED" and code in {
                "INVALID_PARAMETERS", "UNSUPPORTED_ACTION", "STALE_OBSERVATION",
                "LEASE_HELD", "LEASE_PAUSED", "BLOCKED_POLICY"}:
            status = "NOT_EXECUTED"
        result["code"] = code
        result["error"] = message
        result["status"] = status
        if details:
            result["details"].update(details)
        try:
            attach = obs if obs is not None else context.perception.observe()
        except Exception as exc:
            result["details"]["observation_error"] = str(exc)
            attach = None
        return finish(attach)

    try:
        if action not in ALL_ACTIONS:
            raise CuaError("UNSUPPORTED_ACTION", f"不支持的桌面动作: {action}")
        if action in INPUT_ACTIONS:
            # Input actions require a grounded frame; validate after token check.
            validated = {"action": action, "args": {}}
        else:
            validated = validate_action_params(action, params,
                                               blocked_combos=context.blocked_combos)
    except CuaError as exc:
        return fail(exc.code, exc.message, status=exc.status, details=exc.details)
    except Exception as exc:
        return fail("WORKER_ERROR", str(exc), status="FAILED")

    canonical = validated["action"]
    args = validated["args"]
    result["action"] = canonical
    result["details"]["args"] = dict(args)

    if canonical in INPUT_ACTIONS:
        token = params.get("observation_token") or params.get("frame_id")
        if enforce_token:
            ok, reason, current = context.perception.verify_observation_token(token)
            fresh_obs = current
            if not ok:
                return fail("STALE_OBSERVATION",
                            f"observation token rejected: {reason}",
                            status="NOT_EXECUTED",
                            details={"token_reason": reason}, obs=current)
            before_obs = context.perception.resolve_token(token) or current
            frame = _frame_dict(before_obs.frame)
        else:
            frame_source = params.get("frame")
            if isinstance(frame_source, dict):
                frame = frame_source
            else:
                before_obs = context.perception.observe()
                fresh_obs = before_obs
                frame = _frame_dict(before_obs.frame)

        # Reject input when the physical display geometry changed.
        try:
            size = screen_module.screen_size()
            phys = (int(frame.get("phys_width") or 0), int(frame.get("phys_height") or 0))
            if size != (0, 0) and min(phys) > 0 and tuple(size) != phys:
                raise CuaError("STALE_OBSERVATION", "屏幕尺寸已变化，请重新截图",
                               status="NOT_EXECUTED")
        except CuaError as exc:
            return fail(exc.code, exc.message, status=exc.status)

        if frame.get("width") is None or frame.get("height") is None:
            return fail("INVALID_PARAMETERS", "缺少有效的截图尺寸，请先观察桌面",
                        status="NOT_EXECUTED")
        try:
            validated = validate_action_params(action, params, frame,
                                               blocked_combos=context.blocked_combos)
        except CuaError as exc:
            return fail(exc.code, exc.message, status=exc.status, details=exc.details)
        canonical, args = validated["action"], validated["args"]
        result["action"], result["details"]["args"] = canonical, dict(args)

        if canonical == "key":
            chord, reason = check_combo(str(args.get("keys") or ""), context.blocked_combos)
            if reason:
                return fail("BLOCKED_POLICY", reason, status="NOT_EXECUTED")
        if canonical == "type":
            from rivulet.vision.desktop_actions import _SENSITIVE_RE
            if _SENSITIVE_RE.search(str(args.get("text") or "")):
                return fail("BLOCKED_POLICY", "输入包含敏感操作信息", status="NOT_EXECUTED")

        if enforce_lease:
            lease_info = context.lease.status()
            if lease_info.get("owner") != context.owner:
                return fail("LEASE_HELD", "desktop lease is not held by this owner",
                            status="NOT_EXECUTED", details={"lease": lease_info})
            if lease_info.get("paused"):
                return fail("LEASE_PAUSED", "desktop lease is paused",
                            status="NOT_EXECUTED", details={"lease": lease_info})

        record: dict[str, Any] = {
            "action_id": action_id, "action": action, "canonical_action": canonical,
            "args": dict(args), "status": "NOT_EXECUTED", "ts": float(context.clock()),
        }
        if run_id:
            context.state.record_action(run_id, record)

        record["status"] = "DISPATCHED"
        if run_id:
            context.state.record_action(run_id, record)

        button = args.get("button", "left") if canonical == "click" else (
            "left" if canonical == "drag" else None)
        if enforce_lease:
            context.lease.mark_synthetic_input()
            if button:
                context.lease.mark_synthetic_button(str(button))
        try:
            mapper = CoordMapper(int(frame["width"]), int(frame["height"]),
                                 int(frame["phys_width"]), int(frame["phys_height"]),
                                 space=str(params.get("coord_space") or "pixel"))
            cmd = ActionCommand(canonical, args, frame_id=str(
                params.get("observation_token") or params.get("frame_id") or ""))
            dispatch = context.get_executor().execute(cmd, mapper)
        except Exception as exc:
            record["status"] = "UNKNOWN"
            if run_id:
                context.state.record_action(run_id, record)
            return fail("DISPATCH_FAILED", str(exc), status="UNKNOWN",
                        details={"dispatch_error": str(exc), "action_lifecycle": "DISPATCHED"})
        finally:
            if button and enforce_lease:
                context.lease.release_synthetic_button(str(button))

        result["details"]["dispatch"] = dispatch
        if not isinstance(dispatch, dict) or not dispatch.get("ok"):
            detail = str(dispatch.get("detail") or dispatch.get("error") or "desktop action failed") \
                if isinstance(dispatch, dict) else "desktop action failed"
            record["status"] = "FAILED"
            if run_id:
                context.state.record_action(run_id, record)
            return fail("DISPATCH_FAILED", detail, status="FAILED",
                        details={"dispatch": dispatch})

        try:
            after_obs = context.perception.observe()
            evaluation = context.perception.evaluate_postcondition(
                canonical, args, before_obs, after_obs,
                expectation=params.get("expectation"))
        except Exception as exc:
            record["status"] = "UNKNOWN"
            if run_id:
                context.state.record_action(run_id, record)
            return fail("WORKER_ERROR", str(exc), status="UNKNOWN",
                        details={"verification_error": str(exc), "action_lifecycle": "DISPATCHED"})

        status = evaluation.get("status", "UNKNOWN")
        result["status"] = status
        result["code"] = "VERIFICATION_FAILED" if status == "FAILED" else "OK"
        result["details"]["verification"] = evaluation
        record["status"] = status
        record["verification"] = evaluation
        if status == "VERIFIED" and run_id:
            context.state.append_verified(run_id, record)
        elif run_id:
            context.state.record_action(run_id, record)
        return finish(after_obs)

    # Observation actions: no input dispatched.
    try:
        if canonical == "wait_for_change":
            waited = context.perception.wait_for_change(
                timeout_s=args["timeout_s"], threshold=args["threshold"],
                baseline_token=args.get("baseline_token"))
            result["details"].update({
                "changed": bool(waited["changed"]), "diff": float(waited["diff"]),
                "timed_out": bool(waited["timed_out"]),
            })
            if not waited["changed"]:
                result["code"] = "TIMEOUT"
                result["status"] = "UNKNOWN"
            else:
                result["status"] = "VERIFIED"
            return finish(waited["observation"])
        if canonical == "verify":
            token = params.get("observation_token") or params.get("frame_id")
            before_obs = context.perception.resolve_token(token) or context.perception.latest()
            after_obs = context.perception.observe()
            evaluation = context.perception.evaluate_postcondition(
                "verify", {}, before_obs, after_obs, expectation=args.get("expectation"))
            result["status"] = evaluation.get("status", "UNKNOWN")
            result["code"] = "VERIFICATION_FAILED" if result["status"] == "FAILED" else "OK"
            result["details"]["verification"] = evaluation
            return finish(after_obs)
        obs = context.perception.observe(region=args.get("region"))
        result["status"] = "VERIFIED"
        return finish(obs)
    except Exception as exc:
        return fail("WORKER_ERROR", str(exc), status="FAILED")


class DshWorker:
    """JSONL stdio protocol driver."""

    def __init__(self, context: Optional[WorkerContext] = None, *,
                 input_stream=None, output_stream=None):
        self.context = context or WorkerContext()
        self.input_stream = input_stream if input_stream is not None else sys.stdin
        self.output_stream = output_stream if output_stream is not None else sys.stdout
        self.context.emit = self.emit
        self._shutdown = False
        self._recording_session = None
        self._recordings = {}
        self._trajectories = {}

    def emit(self, message: dict) -> None:
        with self.context._emit_lock:
            self.output_stream.write(json.dumps(message, ensure_ascii=False) + "\n")
            self.output_stream.flush()

    def _response(self, request: Any, *, start: Optional[float] = None, **fields) -> dict:
        rid = request.get("request_id") if isinstance(request, dict) else None
        response: dict[str, Any] = {
            "type": "response", "request_id": rid, "action_id": None,
            "status": "NOT_EXECUTED", "code": "OK", "error": "",
            "details": {}, "observation": None, "elapsed_ms": 0.0,
        }
        response.update(fields)
        if start is not None:
            response["elapsed_ms"] = round((float(self.context.clock()) - start) * 1000.0, 2)
        return response

    def handle_message(self, message: dict) -> dict:
        if message.get("type") == "hello":
            if message.get("protocol") != PROTOCOL_VERSION:
                return self._response(message, code="WORKER_ERROR",
                                      error="unsupported protocol",
                                      details={"protocol": message.get("protocol"),
                                               "supported": PROTOCOL_VERSION})
            peer_version = message.get("version")
            if peer_version is not None and str(peer_version) != str(RIVULET_VERSION):
                return self._response(message, code="VERSION_MISMATCH",
                                      error="Rivulet CUA Core version mismatch; explicit upgrade required",
                                      details={"host_version": peer_version,
                                               "core_version": RIVULET_VERSION})
            return self._response(message, code="OK",
                                  protocol=PROTOCOL_VERSION, version=RIVULET_VERSION)
        return self._response(message, code="WORKER_ERROR", error="unknown message type")

    def _handle_lease(self, params: dict) -> dict:
        op = str(params.get("op") or params.get("method") or params.get("action") or "status")
        lease = self.context.lease
        owner = (self.context.background_sessions.owner_prefix + ":" + str(params["_session_id"])
                 if self.context.background else str(params.get("owner") or self.context.owner))
        ttl = float(params.get("ttl_s", 30.0))
        if self.context.background:
            if not 1 <= ttl <= 120:
                raise CuaError("INVALID_PARAMETERS", "Lease duration must be between 1 and 120 seconds")
            if op == "resume":
                session = self.context.background_sessions.session(params["_session_id"])
                if not self.context.background_sessions.consent(session.window, "control"):
                    raise CuaError("BLOCKED_POLICY", "Resuming the lease was not approved")
        op_map = {
            "acquire": lambda: lease.acquire(
                owner, str(params.get("session_id") or self.context.session_id),
                str(params.get("run_id") or self.context.run_id),
                ttl_s=ttl,
                wait_s=0 if self.context.background else float(params.get("wait_s", 0.0)),
                mode="background" if self.context.background else "foreground"),
            "renew": lambda: lease.renew(owner, ttl_s=ttl),
            "pause": lambda: lease.pause(owner, str(params.get("reason") or "USER_INPUT")),
            "resume": lambda: lease.resume(owner),
            "release": lambda: lease.release(owner),
            "status": lambda: {"code": "OK"},
        }
        if op not in op_map:
            raise CuaError("INVALID_PARAMETERS", f"unsupported lease operation: {op}")
        outcome = op_map[op]()
        if op == "acquire" and outcome.get("acquired") and not self.context.background:
            self.context.owner = owner
            self.context.session_id = str(params.get("session_id") or self.context.session_id)
            self.context.run_id = str(params.get("run_id") or self.context.run_id)
        return {"lease": lease.status(), "outcome": outcome,
                "code": outcome.get("code", "OK")}

    def _handle_state(self, params: dict) -> dict:
        op = str(params.get("op") or params.get("method") or params.get("action") or "get")
        store = self.context.state
        run_id = str(params.get("run_id") or self.context.run_id)
        if op == "get":
            state = store.load(run_id) if run_id else None
        elif op == "update":
            if "goal" in params:
                state = store.create(run_id, str(params["goal"]))
            if "status" in params:
                state = store.set_status(run_id, str(params["status"]))
            if "pending_actions" in params:
                state = store.set_pending(run_id, list(params["pending_actions"] or []))
            if "recovery_point" in params:
                state = store.set_recovery(run_id, params["recovery_point"])
            if "verified_steps" in params:
                for step in params["verified_steps"] or []:
                    store.append_verified(run_id, step)
                state = store.load(run_id)
            if state is None:
                state = store.create(run_id, str(params.get("goal") or ""))
        elif op == "resume":
            state = store.resume(run_id)
        elif op == "list":
            state = store.list_runs()
        else:
            raise CuaError("INVALID_PARAMETERS", f"unsupported state operation: {op}")
        return {"state": state, "code": "OK"}

    def _handle_ring(self, params: dict) -> dict:
        op = str(params.get("op") or params.get("method") or params.get("action") or "latest")
        ring = self.context.perception
        if op == "start":
            ring.start(float(params.get("fps", 5)))
        elif op == "stop":
            ring.stop()
        elif op != "latest":
            raise CuaError("INVALID_PARAMETERS", f"unsupported ring operation: {op}")
        latest = ring.latest()
        return {"ring": {"running": ring.running, "fps": ring.fps,
                         "latest": latest.as_dict() if latest else None},
                "code": "OK"}

    def _handle_teach(self, params: dict) -> dict:
        from rivulet.integrations import dsh_teach as teach
        op = str(params.get("op") or params.get("method") or params.get("action") or "status")
        base_dir = params.get("base_dir") or (str(self.context.path) if getattr(self.context, "path", None) else None)
        if op == "prompt":
            return {"prompt": teach.DEMO_UNDERSTANDING_PROMPT, "code": "OK"}
        if op == "start":
            native_window = None
            if self.context.background:
                if self._recording_session:
                    raise CuaError("RECORDING_ACTIVE", "A recording is already active")
                window = self.context.background_sessions.allow_recording(
                    params["_session_id"], params.get("window_hwnd"))
                native_window = window["hwnd"]
                owner = self.context.background_sessions.owner_prefix + ":" + params["_session_id"]
                lease = self.context.lease.acquire(owner, params["_session_id"], params["_session_id"],
                                                   ttl_s=120, mode="background")
                if not lease.get("acquired") or lease.get("lease", {}).get("paused"):
                    raise CuaError("LEASE_HELD", "Desktop lease is unavailable")
                self.context.recording_owner = owner
            capture = getattr(self.context, "capture", None)

            def capture_keyframe(**_kwargs):
                return capture() if capture is not None else None

            options = {"native_window": native_window} if native_window is not None else {}
            try:
                recording = teach.start_recording(
                    str(params.get("session_id") or self.context.session_id or "dsh"),
                    str(params.get("goal") or ""),
                    sensitive_redaction=True if self.context.background else bool(params.get("sensitive_redaction", True)),
                    capture=capture_keyframe, base_dir=base_dir,
                    provider=self.context.perception.provider, **options)
            except Exception:
                self._release_recording_lease()
                raise
            if self.context.background:
                self._recording_session = params["_session_id"]
            from rivulet.integrations.hybrid.teach import CAPTURE_LIMITS
            recording["limits"] = dict(CAPTURE_LIMITS)
            return {"recording": self._recording_summary(recording) if self.context.background else recording, "code": "OK"}
        if self.context.background and op in ("record_input", "record_event"):
            raise CuaError("BLOCKED_POLICY", "Native recording accepts trusted input events only")
        if self.context.background and op in ("stop", "cancel") and self._recording_session != params["_session_id"]:
            raise CuaError("BLOCKED_POLICY", "This conversation does not own the recording")
        if op == "record_input":
            return {"event": teach.record_input(
                str(params.get("input_action") or params.get("action") or ""),
                params.get("params") or {},
                **{k: v for k, v in params.items()
                   if k not in {"op", "method", "action", "input_action", "params"}}), "code": "OK"}
        if op == "record_event":
            return {"event": teach.record_event(params.get("event") or {}), "code": "OK"}
        if op == "cancel":
            teach.cancel_recording()
            self._recording_session = None
            self._release_recording_lease()
            return {"code": "OK"}
        if op in ("pause", "resume") and self.context.background:
            if self._recording_session != params["_session_id"]:
                raise CuaError("BLOCKED_POLICY", "This conversation does not own the recording")
            teach.pause_recording(op == "pause")
            return {"code": "OK"}
        if op == "stop":
            try:
                recording = teach.stop_recording()
            finally:
                self._recording_session = None
                self._release_recording_lease()
            if self.context.background:
                self._recordings[params["_session_id"]] = recording
                recording = self._recording_summary(recording)
            return {"recording": recording, "code": "OK"}
        if op == "import_video":
            if self.context.background:
                path = Path(str(params.get("video_path") or "")).resolve()
                if not path.is_file() or not self.context.background_sessions.consent(
                    {"title": str(path)}, "video"
                ):
                    raise CuaError("BLOCKED_POLICY", "Video import was not approved")
            result = teach.import_video(
                str(params.get("video_path") or ""),
                ffmpeg=params.get("ffmpeg"), output_dir=params.get("output_dir"),
                native_events=params.get("native_events"),
                inferred_events=params.get("inferred_events"),
                scene_threshold=float(params.get("scene_threshold", 0.15)),
                fallback_fps=float(params.get("fallback_fps", 1.0)))
            if self.context.background:
                self._recordings[params["_session_id"]] = result
                result = {"source": "video", "frames": len(result.get("frames") or [])}
            return {"import": result, "code": "OK"}
        if op == "trajectory":
            source = (self._recordings.get(params.get("_session_id"), {}) if self.context.background
                      else params.get("data") or self._recordings.get(params.get("_session_id"), {}))
            if self.context.background and not source:
                raise CuaError("INVALID_PARAMETERS", "Record or import a demonstration first")
            if params.get("source") == "video" or source.get("source") == "video" or "observed_events" in source:
                trajectory = teach.build_video_trajectory(source)
            else:
                trajectory = teach.build_trajectory(source)
            if self.context.background:
                self._trajectories[params["_session_id"]] = trajectory
                trajectory = self._trajectory_summary(trajectory)
            return {"trajectory": trajectory, "code": "OK"}
        if op == "ordered_image_batch":
            if self.context.background:
                trajectory = self._trajectories.get(params.get("_session_id"), {})
                if not trajectory:
                    raise CuaError("INVALID_PARAMETERS", "Build a trajectory first")
                offset, limit = params.get("offset", 0), params.get("limit", 3)
                if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 3:
                    raise CuaError("INVALID_PARAMETERS", "Use a nonnegative offset and a limit from 1 to 3")
                frames = sorted(trajectory.get("frames") or trajectory.get("ordered_frames") or [],
                                key=lambda f: float(f.get("source_ts", f.get("ts", 0))))
                batch = teach.ordered_image_batch({"frames": frames[offset:offset + limit]})
                for frame in batch:
                    url = frame.pop("image_url")["url"]
                    if len(url) > 4 * 1024 * 1024 or not url.startswith("data:image/jpeg;base64,"):
                        raise CuaError("INVALID_PARAMETERS", "A demonstration image exceeds the attachment limit")
                    frame["image"] = url.split(",", 1)[1]
                return {"batch": batch, "total": len(frames), "offset": offset, "code": "OK"}
            trajectory = params.get("trajectory") or self._trajectories.get(params.get("_session_id"), {})
            batch = teach.ordered_image_batch(trajectory)
            return {"batch": batch, "code": "OK"}
        if op == "extract_skill":
            trajectory = (self._trajectories.get(params.get("_session_id")) if self.context.background
                          else params.get("trajectory") or self._trajectories.get(params.get("_session_id")))
            if self.context.background:
                if not trajectory:
                    raise CuaError("INVALID_PARAMETERS", "Build a trajectory first")
                annotations = params.get("annotations") or []
                if not isinstance(annotations, list) or len(annotations) > 100:
                    raise CuaError("INVALID_PARAMETERS", "At most 100 annotations are allowed")
                trajectory = {**trajectory, "annotations": annotations}
            if isinstance(trajectory, dict) and trajectory.get("source") == "video" and "state_transitions" not in trajectory:
                trajectory = teach.build_video_trajectory(trajectory)
            return {"skill": teach.extract_skill(
                trajectory or {}, skill_id=str(params.get("skill_id") or ""),
                goal=str(params.get("goal") or ""),
                parameters=params.get("parameters"),
                version=int(params.get("version") or 1)), "code": "OK"}
        if op == "status":
            active = bool(getattr(teach._recorder(), "_active", None))
            if self.context.background:
                active = active and self._recording_session == params["_session_id"]
            return {"active": active, "code": "OK"}
        raise CuaError("INVALID_PARAMETERS", f"unsupported teach operation: {op}")

    @staticmethod
    def _recording_summary(recording):
        return {key: recording.get(key) for key in ("session_id", "source", "path", "duration_s", "native_hooks", "native_error")} | {
            "event_count": len(recording.get("events") or [])}

    @staticmethod
    def _trajectory_summary(trajectory):
        return {key: trajectory.get(key) for key in ("source", "goal", "schema_version", "ambiguous_steps")} | {
            "observed_event_count": len(trajectory.get("observed_events") or []),
            "inferred_event_count": len(trajectory.get("inferred_events") or []),
            "frame_count": len(trajectory.get("ordered_frames") or trajectory.get("frames") or [])}

    def _release_recording_lease(self):
        owner, self.context.recording_owner = self.context.recording_owner, None
        if owner:
            self.context.lease.release(owner)

    def _live_skill_resolver(self, session_id=None):
        """Resolve step semantic targets against the live UIA/window context."""
        if self.context.background:
            return self.context.background_sessions.skill_resolver(session_id)
        perception = self.context.perception

        def resolve(target: dict, coordinate_hint=None, **_kwargs):
            hints = []
            for item in (coordinate_hint, (target or {}).get("coordinate_hint")):
                if isinstance(item, dict):
                    try:
                        hints.append((int(item.get("x", 0)), int(item.get("y", 0))))
                    except (TypeError, ValueError):
                        pass
            elements = perception.semantic_targets(tuple(hints))
            desired = {
                "automation_id": str((target or {}).get("automation_id") or ""),
                "name": str((target or {}).get("name") or ""),
                "control_type": str((target or {}).get("control_type") or ""),
            }
            for elem in elements:
                if desired["automation_id"] and elem.get("automation_id") == desired["automation_id"]:
                    matched = elem
                    break
                if desired["name"] and elem.get("name") == desired["name"]:
                    matched = elem
                    break
            else:
                matched = elements[0] if elements and not any(desired.values()) else None
            if matched is None:
                return {"resolved": False, "reason": "semantic target not present in live context",
                        "target": target}
            rect = matched.get("rect") or []
            hint = coordinate_hint or (target or {}).get("coordinate_hint") or {}
            x = hint.get("x") if isinstance(hint, dict) else None
            y = hint.get("y") if isinstance(hint, dict) else None
            if x is None or y is None:
                if len(rect) >= 4:
                    x, y = (int(rect[0]) + int(rect[2])) / 2, (int(rect[1]) + int(rect[3])) / 2
                else:
                    return {"resolved": False, "reason": "no live geometry for semantic target",
                            "target": target}
            # UIA/Win32 rects and coordinate_hint are physical pixels; map them
            # into the current observation frame used by execute_action.
            obs = perception.observe()
            frame = _frame_dict(obs.frame)
            fw, fh = int(frame.get("width") or 0), int(frame.get("height") or 0)
            pw, ph = int(frame.get("phys_width") or 0), int(frame.get("phys_height") or 0)
            if min(fw, fh, pw, ph) > 0:
                x = float(x) * fw / pw
                y = float(y) * fh / ph
            return {"resolved": True, "x": x, "y": y, "element": matched,
                    "coordinates_authoritative": False, "target": target}

        return resolve

    def _live_skill_executor(self, session_id=None):
        if self.context.background:
            def execute(action, params, **_kwargs):
                step = _kwargs.get("step") or {}
                request = dict(params or {})
                request.update(action=action, action_id=uuid.uuid4().hex)
                expectation = dict(step.get("expectation") or {})
                if not expectation:
                    return {"ok": False, "status": "NOT_EXECUTED", "error": "A verified postcondition is required"}
                for name, value in (request.get("parameters") or {}).items():
                    if isinstance(expectation.get("value_matches"), str):
                        expectation["value_matches"] = expectation["value_matches"].replace("{{" + name + "}}", str(value))
                if isinstance(expectation.get("value_matches"), str) and "{{" in expectation["value_matches"]:
                    expectation["value_matches"] = request.get("text", expectation["value_matches"])
                request["expectation"] = expectation
                out = self.context.background_sessions.execute(session_id, request)
                return {"ok": out.get("status") == "VERIFIED",
                        "postcondition_ok": out.get("status") == "VERIFIED",
                        "status": out.get("status"), "code": out.get("code"),
                        "error": out.get("error"), "action_id": out.get("action_id")}
            return execute
        def execute(action: str, params: dict, **_kwargs):
            request = dict(params or {})
            request["action"] = action
            request["run_id"] = self.context.run_id
            # A trial run re-grounds against the live environment: obtain a
            # fresh observation token rather than replaying a recorded one.
            if action in INPUT_ACTIONS:
                obs = self.context.perception.observe()
                frame = _frame_dict(obs.frame)
                request["observation_token"] = obs.token
                request["frame"] = frame
                fw, fh = int(frame.get("width") or 0), int(frame.get("height") or 0)
                pw, ph = int(frame.get("phys_width") or 0), int(frame.get("phys_height") or 0)
                if min(fw, fh, pw, ph) > 0:
                    for key, limit in (("x", fw), ("y", fh), ("x1", fw), ("y1", fh),
                                       ("x2", fw), ("y2", fh)):
                        if isinstance(request.get(key), (int, float)) and request[key] >= limit:
                            ratio = fw / pw if key.startswith("x") else fh / ph
                            request[key] = float(request[key]) * ratio
            out = execute_action(request, self.context, enforce_lease=False)
            status = out.get("status")
            return {"ok": status == "VERIFIED", "postcondition_ok": status == "VERIFIED",
                    "status": status, "code": out.get("code"), "error": out.get("error"),
                    "action_id": out.get("action_id"), "details": out.get("details")}
        return execute

    def _handle_skill(self, params: dict) -> dict:
        from rivulet.integrations import dsh_teach as teach
        op = str(params.get("op") or params.get("method") or params.get("action") or "list")
        base_dir = params.get("base_dir") or (str(self.context.path) if getattr(self.context, "path", None) else None)
        skill_id = str(params.get("skill_id") or "")
        version = params.get("version")
        if op == "validate":
            from rivulet.integrations.cua_schema import validate_skill
            return {"problems": validate_skill(params.get("skill") or {}), "code": "OK"}
        if op == "save":
            if self.context.background and (params.get("skill") or {}).get("status", "draft") != "draft":
                raise CuaError("BLOCKED_POLICY", "Only draft skills may be saved")
            return {"skill": teach.save_skill(params.get("skill") or {}, base_dir=base_dir), "code": "OK"}
        if op == "load":
            return {"skill": teach.load_skill(skill_id, int(version) if version else None,
                                              base_dir=base_dir), "code": "OK"}
        if op == "list":
            return {"skills": teach.list_skills(base_dir=base_dir), "code": "OK"}
        if op == "set_status":
            if self.context.background and params.get("status") != "disabled":
                raise CuaError("BLOCKED_POLICY", "Validation requires a successful trial")
            return {"skill": teach.set_status(skill_id, int(version or 0),
                                              str(params.get("status") or ""),
                                              base_dir=base_dir), "code": "OK"}
        if op == "next_version":
            return {"version": teach.next_version(skill_id, base_dir=base_dir), "code": "OK"}
        if op == "trial_run":
            if self.context.background:
                session = self.context.background_sessions.session(params["_session_id"])
                if not self.context.background_sessions.consent(session.window, "trial"):
                    raise CuaError("BLOCKED_POLICY", "Skill trial was not approved")
            return {"trial": teach.trial_run(
                skill_id, int(version or 0), executor=self._live_skill_executor(params.get("_session_id")),
                resolver=self._live_skill_resolver(params.get("_session_id")), base_dir=base_dir,
                parameters=params.get("parameters"), strict=self.context.background), "code": "OK"}
        if op == "register":
            if self.context.background and not self.context.background_sessions.consent(
                {"title": f"{skill_id} v{version}"}, "register"
            ):
                raise CuaError("BLOCKED_POLICY", "Skill registration was not approved")
            return {"registration": teach.register_validated_skill(
                skill_id, int(version or 0), base_dir=base_dir,
                skills_root=params.get("skills_root")), "code": "OK"}
        raise CuaError("INVALID_PARAMETERS", f"unsupported skill operation: {op}")

    def _handle_core(self, method: str, params: dict) -> dict:
        """Delegate extended Teach/skill/route operations to the shared Core."""
        core = self.context.background_sessions.core if self.context.background else None
        if core is None:
            from rivulet.integrations.hybrid.service import SharedCuaService
            core = SharedCuaService(lease=self.context.lease,
                                    clock=self.context.clock,
                                    cancel=self.context.request_cancelled)
        scope_key = str(params.get("_session_id") or self.context.session_id or "dsh")
        from rivulet.integrations.hybrid.contracts import HostScope
        scope = HostScope(host="dsh", conversation_id=scope_key, run_id=self.context.run_id)
        op = str(params.get("op") or params.get("action") or "")

        if method == "route":
            return {"route": core.route_info(target=params.get("semantic_target") or params.get("target"),
                                             action=params.get("action_spec"), scope=scope),
                    "core_version": core.authorization.core_version, "code": "OK"}

        if method == "teach":
            teach = core.teach
            if op in ("teach_start", "start"):
                return {"recording": teach.start(
                    scope, goal=str(params.get("goal") or ""),
                    window=params.get("window") or {},
                    native_window=params.get("window_hwnd"))}
            if op in ("teach_pause", "pause"):
                return teach.pause(True)
            if op in ("teach_resume", "resume"):
                return teach.resume()
            if op in ("teach_stop", "stop"):
                return {"recording": teach.stop(scope)}
            if op in ("teach_cancel", "cancel"):
                return teach.cancel(scope)
            if op in ("teach_import_video", "import_video"):
                return {"import": teach.import_video(
                    scope, video_path=str(params.get("video_path") or ""),
                    allow_model_transfer=params.get("allow_model_transfer") is True)}
            if op in ("teach_get_frames", "ordered_image_batch"):
                return teach.get_frames(
                    params.get("trajectory") or self._trajectories.get(scope_key, {}),
                    offset=int(params.get("offset") or 0),
                    limit=int(params.get("limit") or 3),
                    allow_model_transfer=params.get("allow_model_transfer") is True)
            if op in ("teach_interpret", "interpret_video", "teach_interpret_trajectory"):
                trajectory = params.get("trajectory") or self._trajectories.get(scope_key, {})
                return {"interpretation": teach.interpret_trajectory(
                    trajectory, scope=scope, goal=str(params.get("goal") or ""),
                    allow_model_transfer=params.get("allow_model_transfer") is True,
                    cancel=self.context.request_cancelled)}
            if op in ("teach_annotate", "annotate"):
                return {"trajectory": teach.annotate(
                    params.get("trajectory") or {}, params.get("annotations") or [],
                    scope=scope)}
            if op in ("teach_extract", "extract_skill"):
                return {"skill": teach.extract(
                    params.get("trajectory") or {},
                    skill_id=str(params.get("skill_id") or ""),
                    goal=str(params.get("goal") or ""),
                    parameters=params.get("parameters"),
                    version=int(params.get("version") or 1))}
            if op in ("teach_edit", "edit"):
                return {"skill": teach.edit(params.get("skill") or {})}
            if op in ("teach_register", "register"):
                return {"registration": teach.register(
                    str(params.get("skill_id") or ""),
                    revision=params.get("revision"),
                    consent=params.get("confirm") is True)}
            if op in ("teach_history", "history"):
                return {"operations": teach.history()}
            if op in ("teach_open_panel", "open_panel"):
                return teach.open_panel()
            raise CuaError("INVALID_PARAMETERS", f"unsupported core teach operation: {op}")

        if method == "skill":
            registry = core.registry
            skill_id = str(params.get("skill_id") or "")
            if op in ("skill_list", "list"):
                return {"skills": registry.list()}
            if op in ("skill_get", "load"):
                return {"skill": registry.get(skill_id, params.get("revision"))}
            if op in ("skill_update", "edit"):
                return {"skill": registry.edit(
                    skill_id, revision=params.get("revision"), patch=params.get("patch"),
                    rename=params.get("name"), expected_revision=params.get("expected_revision"))}
            if op in ("skill_disable", "disable"):
                return {"skill": registry.disable(skill_id, revision=params.get("revision"))}
            if op in ("skill_delete", "delete"):
                return registry.delete(skill_id, revision=params.get("revision"))
            if op in ("skill_export", "export"):
                return registry.export(skill_id, revision=params.get("revision"),
                                       include_media=params.get("include_media") is True)
            if op in ("skill_import", "import"):
                return {"skill": registry.import_document(params.get("payload") or {},
                                                          expected_revision=params.get("expected_revision"))}
            if op in ("skill_resolve_candidates", "candidates"):
                return {"candidates": registry.resolve_candidates(skill_id)}
            if op in ("skill_run", "trial_run"):
                return {"trial": core.executor.run(
                    skill_id, scope=scope, parameters=params.get("parameters"),
                    revision=params.get("revision"),
                    router=core.router, observe=lambda: core.observe(scope),
                    executor=lambda action, p, step=None: core.action(scope, {
                        **p, "action": action, "expectation": (step or {}).get("expectation")}),
                    cancel=self.context.request_cancelled)}
            if op in ("skill_pause", "skill_resume", "skill_cancel"):
                return {"status": op}
            raise CuaError("INVALID_PARAMETERS", f"unsupported core skill operation: {op}")
        raise CuaError("INVALID_PARAMETERS", f"unsupported core method: {method}")

    def _handle_browser(self, params: dict) -> dict:
        """Explicit instance/tab/origin-authorized browser operations (T2).

        Delegates to the same ``SharedCuaService`` browser state machine used by
        the native entry (open → observe/find → action → verify → release).
        """
        core = self.context.background_sessions.core if self.context.background else None
        if core is None:
            from rivulet.integrations.hybrid.service import SharedCuaService
            core = SharedCuaService(clock=self.context.clock,
                                    cancel=self.context.request_cancelled)
        from rivulet.integrations.hybrid.contracts import HostScope, ObservationRequest
        scope = HostScope(
            host="dsh",
            conversation_id=str(params.get("_session_id") or self.context.session_id or "dsh"),
            run_id=self.context.run_id)
        op = str(params.get("op") or params.get("action") or "observe")
        try:
            if op in ("guidance", "capabilities", "route"):
                return {"status": "VERIFIED", "code": "OK", "route": "dom",
                        "details": {"guidance": core.browser.guidance(),
                                    "capabilities": core.capability_summary()}}
            if op in ("open", "authorize"):
                launch = params.get("launch")
                if op == "authorize" and not isinstance(launch, bool):
                    # Legacy authorize binds an explicitly attached session/tab.
                    launch = bool(params.get("session_id") or params.get("cdp_endpoint"))
                return core.browser_open(
                    scope, url=str(params.get("url") or ""),
                    origin=str(params.get("origin") or ""),
                    engine=str(params.get("engine") or "firefox"),
                    instance_id=str(params.get("instance_id") or ""),
                    tab_id=str(params.get("tab_id") or ""),
                    cdp_endpoint=str(params.get("cdp_endpoint") or ""),
                    allowed_origins=tuple(params.get("allowed_origins") or ()),
                    session_id=str(params.get("session_id") or ""),
                    launch=launch if isinstance(launch, bool) else None,
                    goal=str(params.get("goal") or "")).to_dict()
            if op == "observe":
                return core.browser_observe(scope, ObservationRequest(
                    include_image=params.get("include_image") is True,
                    mode=str(params.get("mode") or "semantic"))).to_dict()
            if op in ("find", "target"):
                target = params.get("target") or params.get("semantic_target") or {}
                if not target and params.get("selector"):
                    target = {"selector": str(params.get("selector"))}
                return core.browser_find(scope, dict(target)).to_dict()
            if op in ("dispatch", "click", "fill", "navigate", "scroll", "set_value",
                      "right_click", "double_click", "invoke"):
                payload = dict(params)
                if op != "dispatch":
                    payload["action"] = op
                return core.browser_action(scope, payload).to_dict()
            if op == "verify":
                return core.browser_verify(
                    scope, params.get("expectation") or {},
                    previous_action_id=str(params.get("previous_action_id") or ""),
                    verifier=str(params.get("verifier") or "internal_observation")).to_dict()
            if op in ("release", "close"):
                return {"status": "VERIFIED", "code": "OK", "route": "dom",
                        "details": core.browser_release(scope)}
            raise CuaError("INVALID_PARAMETERS", f"unsupported browser operation: {op}")
        except CoreError as exc:
            return {"status": "BLOCKED", "code": exc.code, "error": exc.message,
                    "reason_code": exc.code, "details": exc.details}

    def handle_request(self, request: dict) -> dict:
        start = float(self.context.clock())
        method = str(request.get("method") or "")
        params = request.get("params") or {}
        if not isinstance(params, dict):
            return self._response(request, start=start, code="INVALID_PARAMETERS",
                                  error="params must be an object")
        try:
            if self.context.background:
                params = dict(params)
                session_id = params.get("_session_id")
                if not isinstance(session_id, str) or not session_id or len(session_id) > 128:
                    return self._response(request, start=start, code="BLOCKED_POLICY",
                                          error="A host conversation is required")
                # The bridge supplies this value after all model parameters.
                # Filesystem destinations and permission settings are host-owned.
                for key in ("base_dir", "skills_root", "output_dir", "ffmpeg", "owner"):
                    if key in params:
                        return self._response(request, start=start, code="BLOCKED_POLICY",
                                              error=f"Host-owned parameter: {key}")
                params.pop("run_id", None)
                params.pop("session_id", None)
                params["session_id"] = session_id
                if self.context.request_cancelled():
                    return self._response(request, start=start, code="CANCELLED", error="Cancelled")
            if method == "ping":
                return self._response(request, start=start, pong=True)
            if method == "shutdown":
                return self._response(request, start=start, details={"shutdown": True})
            if method == "window" and self.context.background:
                op = params.get("op") or params.get("action")
                windows = self.context.background_sessions
                if op == "list":
                    return self._response(request, start=start, windows=windows.provider().list_windows(), code="OK")
                if op == "select":
                    if self._recording_session:
                        raise CuaError("RECORDING_ACTIVE", "Stop recording before selecting another window")
                    return self._response(request, start=start, **windows.select(session_id, params.get("hwnd")))
                if op == "status":
                    session = windows.sessions.get(session_id)
                    return self._response(request, start=start, window=session.window if session else None)
                raise CuaError("INVALID_PARAMETERS", "Unsupported window operation")
            if method == "lease":
                if self.context.background and self._recording_session and params.get("op") != "status" and params.get("action") != "status":
                    raise CuaError("RECORDING_ACTIVE", "Stop recording before changing the lease")
                return self._response(request, start=start, **self._handle_lease(params))
            if method == "state":
                if self.context.background:
                    op = params.get("op") or params.get("action") or "get"
                    if any(key in params for key in ("pending_actions", "verified_steps", "recovery_point")):
                        raise CuaError("BLOCKED_POLICY", "Action journal is owned by the worker")
                    params["run_id"] = session_id
                    if op == "list":
                        state = self.context.state.load(session_id)
                        return self._response(request, start=start, state=[state] if state else [], code="OK")
                return self._response(request, start=start, **self._handle_state(params))
            if method == "ring":
                if self.context.background:
                    raise CuaError("BLOCKED_POLICY", "Desktop-wide capture is unavailable in background mode")
                return self._response(request, start=start, **self._handle_ring(params))
            if method == "route":
                return self._response(request, start=start, **self._handle_core("route", params))
            if method == "browser":
                return self._response(request, start=start, **self._handle_browser(params))
            if method == "teach":
                op = str(params.get("op") or params.get("action") or "")
                if op.startswith("teach_"):
                    return self._response(request, start=start, **self._handle_core("teach", params))
                return self._response(request, start=start, **self._handle_teach(params))
            if method == "skill":
                if self.context.background and self._recording_session and params.get("op") == "trial_run":
                    raise CuaError("RECORDING_ACTIVE", "Stop recording before running a skill")
                op = str(params.get("op") or params.get("action") or "")
                if op.startswith("skill_"):
                    return self._response(request, start=start, **self._handle_core("skill", params))
                return self._response(request, start=start, **self._handle_skill(params))
            if method == "action" or method in ALL_ACTIONS:
                action_params = dict(params)
                if method in ALL_ACTIONS and "action" not in action_params:
                    action_params["action"] = method
                if self.context.background and self._recording_session and action_params.get("action") in (
                    "click", "right_click", "double_click", "move", "drag", "scroll", "type", "key",
                    "invoke", "set_value", "batch",
                ):
                    raise CuaError("RECORDING_ACTIVE", "Stop recording before sending input")
                out = (self.context.background_sessions.execute(session_id, action_params)
                       if self.context.background else execute_action(action_params, self.context))
                return self._response(request, start=start, **out)
            return self._response(request, start=start, code="UNSUPPORTED_ACTION",
                                  error=f"unsupported method: {method}")
        except CuaError as exc:
            return self._response(request, start=start, code=exc.code,
                                  error=exc.message, status=exc.status, details=exc.details)
        except Exception as exc:
            return self._response(request, start=start, code="WORKER_ERROR",
                                  error=str(exc), status="FAILED")

    def run(self) -> int:
        self.output_stream.write(json.dumps(
            {"type": "hello", "protocol": PROTOCOL_VERSION,
             "version": RIVULET_VERSION, "capabilities": [
                 *CAPABILITIES, *(["background_windows"] if self.context.background else [])]},
            ensure_ascii=False) + "\n")
        self.output_stream.flush()
        self.context.start_heartbeat()
        if self.context.background:
            return self._run_background()
        try:
            for raw in self.input_stream:
                line = raw.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except (ValueError, TypeError):
                    self.emit(self._response(None, code="WORKER_ERROR", error="invalid json"))
                    continue
                if not isinstance(message, dict):
                    self.emit(self._response(message, code="WORKER_ERROR",
                                             error="request must be an object"))
                    continue
                if message.get("type") == "hello":
                    self.emit(self.handle_message(message))
                    continue
                if message.get("type") != "request":
                    self.emit(self._response(message, code="WORKER_ERROR",
                                             error="unknown message type"))
                    continue
                response = self.handle_request(message)
                self.emit(response)
                if message.get("method") == "shutdown":
                    self._shutdown = True
                    break
        finally:
            self.context.shutdown()
        return 0

    def _run_background(self) -> int:
        """Read cancellation frames while the native action is running."""
        requests = queue.Queue()

        def read_requests():
            try:
                for raw in self.input_stream:
                    try:
                        message = json.loads(raw)
                    except (ValueError, TypeError):
                        requests.put(None)
                        continue
                    if isinstance(message, dict) and message.get("type") == "cancel":
                        with self.context.cancel_lock:
                            self.context.cancelled.add(str(message.get("request_id") or ""))
                    else:
                        requests.put(message)
            finally:
                with self.context.cancel_lock:
                    self.context.transport_closed = True
                requests.put(None)

        threading.Thread(target=read_requests, name="rivulet-dsh-input", daemon=True).start()
        try:
            while True:
                message = requests.get()
                if message is None:
                    break
                if not isinstance(message, dict):
                    self.emit(self._response(None, code="WORKER_ERROR", error="request must be an object"))
                    continue
                if message.get("type") == "hello":
                    self.emit(self.handle_message(message))
                    continue
                if message.get("type") != "request":
                    self.emit(self._response(message, code="WORKER_ERROR", error="unknown message type"))
                    continue
                request_id = str(message.get("request_id") or "")
                self.context.current_request_id = request_id
                self.emit(self.handle_request(message))
                with self.context.cancel_lock:
                    self.context.cancelled.discard(request_id)
                if message.get("method") == "shutdown":
                    break
        finally:
            if self._recording_session:
                from rivulet.integrations import dsh_teach as teach
                teach.cancel_recording()
            self.context.shutdown()
        return 0


def run_skill_trial(skill_id, version, parameters, window_hwnd, *, cancel=None):
    """Run a trial after the local Teach UI has obtained window and trial consent.

    The caller must obtain explicit user confirmation for the selected window,
    skill and parameters before invoking this function.
    """
    context = WorkerContext(background=True, owner="teach-" + uuid.uuid4().hex,
                            consent=lambda _window, _purpose: True)
    if cancel is not None:
        context.cancel_callback = cancel.is_set if hasattr(cancel, "is_set") else cancel
    session_id = "teach-" + uuid.uuid4().hex
    worker = DshWorker(context)
    try:
        context.background_sessions.select(session_id, window_hwnd)
        return worker._handle_skill({"op": "trial_run", "_session_id": session_id,
                                     "skill_id": skill_id, "version": version,
                                     "parameters": parameters or {}})["trial"]
    finally:
        context.shutdown()


def main() -> int:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    context = WorkerContext(
        background=True,
        owner=os.environ.get("RIVULET_DSH_OWNER") or f"dsh-worker-{os.getpid()}",
        session_id=os.environ.get("RIVULET_DSH_SESSION_ID", ""),
        run_id=os.environ.get("RIVULET_DSH_RUN_ID", ""),
    )
    return DshWorker(context).run()


if __name__ == "__main__":
    raise SystemExit(main())
