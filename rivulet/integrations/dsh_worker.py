"""Persistent JSONL stdio worker for DSH CUA v1.1.1.

The worker owns no Agent Loop: the DSH conversation plans, and this process
captures observations, validates grounding tokens, dispatches one desktop input
at a time and records verification evidence. All dependencies are injectable so
unit tests run headlessly on any OS.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from rivulet.integrations.cua_schema import (
    ALL_ACTIONS,
    DEFAULT_HEARTBEAT_S,
    INPUT_ACTIONS,
    PROTOCOL_VERSION,
    SCHEMA_VERSION,
    CuaError,
    validate_action_params,
)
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
    ):
        self.clock = clock
        self.sleep = sleep
        self.owner = str(owner or "dsh-worker")
        self.session_id = str(session_id or "")
        self.run_id = str(run_id or "")
        self.blocked_combos = blocked_combos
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
            return self._response(message, code="OK",
                                  protocol=PROTOCOL_VERSION, version=SCHEMA_VERSION)
        return self._response(message, code="WORKER_ERROR", error="unknown message type")

    def _handle_lease(self, params: dict) -> dict:
        op = str(params.get("op") or params.get("method") or params.get("action") or "status")
        lease = self.context.lease
        owner = str(params.get("owner") or self.context.owner)
        op_map = {
            "acquire": lambda: lease.acquire(
                owner, str(params.get("session_id") or self.context.session_id),
                str(params.get("run_id") or self.context.run_id),
                ttl_s=float(params.get("ttl_s", 30.0)),
                wait_s=float(params.get("wait_s", 0.0))),
            "renew": lambda: lease.renew(owner, ttl_s=float(params.get("ttl_s", 30.0))),
            "pause": lambda: lease.pause(owner, str(params.get("reason") or "USER_INPUT")),
            "resume": lambda: lease.resume(owner),
            "release": lambda: lease.release(owner),
            "status": lambda: {"code": "OK"},
        }
        if op not in op_map:
            raise CuaError("INVALID_PARAMETERS", f"unsupported lease operation: {op}")
        outcome = op_map[op]()
        if op == "acquire" and outcome.get("acquired"):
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
            capture = getattr(self.context, "capture", None)

            def capture_keyframe(**_kwargs):
                return capture() if capture is not None else None

            return {"recording": teach.start_recording(
                str(params.get("session_id") or self.context.session_id or "dsh"),
                str(params.get("goal") or ""),
                sensitive_redaction=bool(params.get("sensitive_redaction", True)),
                capture=capture_keyframe, base_dir=base_dir,
                provider=self.context.perception.provider), "code": "OK"}
        if op == "record_input":
            return {"event": teach.record_input(
                str(params.get("input_action") or params.get("action") or ""),
                params.get("params") or {},
                **{k: v for k, v in params.items()
                   if k not in {"op", "method", "action", "input_action", "params"}}), "code": "OK"}
        if op == "record_event":
            return {"event": teach.record_event(params.get("event") or {}), "code": "OK"}
        if op == "stop":
            return {"recording": teach.stop_recording(), "code": "OK"}
        if op == "import_video":
            result = teach.import_video(
                str(params.get("video_path") or ""),
                ffmpeg=params.get("ffmpeg"), output_dir=params.get("output_dir"),
                native_events=params.get("native_events"),
                inferred_events=params.get("inferred_events"),
                scene_threshold=float(params.get("scene_threshold", 0.15)),
                fallback_fps=float(params.get("fallback_fps", 1.0)))
            return {"import": result, "code": "OK"}
        if op == "trajectory":
            source = params.get("data") or {}
            if params.get("source") == "video" or "observed_events" in source:
                return {"trajectory": teach.build_video_trajectory(source), "code": "OK"}
            return {"trajectory": teach.build_trajectory(source), "code": "OK"}
        if op == "ordered_image_batch":
            return {"batch": teach.ordered_image_batch(params.get("trajectory") or {}), "code": "OK"}
        if op == "extract_skill":
            trajectory = params.get("trajectory")
            if isinstance(trajectory, dict) and trajectory.get("source") == "video":
                trajectory = teach.build_video_trajectory(trajectory)
            return {"skill": teach.extract_skill(
                trajectory or {}, skill_id=str(params.get("skill_id") or ""),
                goal=str(params.get("goal") or ""),
                parameters=params.get("parameters"),
                version=int(params.get("version") or 1)), "code": "OK"}
        if op == "status":
            return {"active": bool(getattr(teach._recorder(), "_active", None)), "code": "OK"}
        raise CuaError("INVALID_PARAMETERS", f"unsupported teach operation: {op}")

    def _live_skill_resolver(self):
        """Resolve step semantic targets against the live UIA/window context."""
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

    def _live_skill_executor(self):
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
            return {"skill": teach.save_skill(params.get("skill") or {}, base_dir=base_dir), "code": "OK"}
        if op == "load":
            return {"skill": teach.load_skill(skill_id, int(version) if version else None,
                                              base_dir=base_dir), "code": "OK"}
        if op == "list":
            return {"skills": teach.list_skills(base_dir=base_dir), "code": "OK"}
        if op == "set_status":
            return {"skill": teach.set_status(skill_id, int(version or 0),
                                              str(params.get("status") or ""),
                                              base_dir=base_dir), "code": "OK"}
        if op == "next_version":
            return {"version": teach.next_version(skill_id, base_dir=base_dir), "code": "OK"}
        if op == "trial_run":
            return {"trial": teach.trial_run(
                skill_id, int(version or 0), executor=self._live_skill_executor(),
                resolver=self._live_skill_resolver(), base_dir=base_dir,
                parameters=params.get("parameters")), "code": "OK"}
        if op == "register":
            return {"registration": teach.register_validated_skill(
                skill_id, int(version or 0), base_dir=base_dir,
                skills_root=params.get("skills_root")), "code": "OK"}
        raise CuaError("INVALID_PARAMETERS", f"unsupported skill operation: {op}")

    def handle_request(self, request: dict) -> dict:
        start = float(self.context.clock())
        method = str(request.get("method") or "")
        params = request.get("params") or {}
        if not isinstance(params, dict):
            return self._response(request, start=start, code="INVALID_PARAMETERS",
                                  error="params must be an object")
        try:
            if method == "ping":
                return self._response(request, start=start, pong=True)
            if method == "shutdown":
                return self._response(request, start=start, details={"shutdown": True})
            if method == "lease":
                return self._response(request, start=start, **self._handle_lease(params))
            if method == "state":
                return self._response(request, start=start, **self._handle_state(params))
            if method == "ring":
                return self._response(request, start=start, **self._handle_ring(params))
            if method == "teach":
                return self._response(request, start=start, **self._handle_teach(params))
            if method == "skill":
                return self._response(request, start=start, **self._handle_skill(params))
            if method == "action" or method in ALL_ACTIONS:
                action_params = dict(params)
                if method in ALL_ACTIONS and "action" not in action_params:
                    action_params["action"] = method
                out = execute_action(action_params, self.context)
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
             "version": SCHEMA_VERSION, "capabilities": list(CAPABILITIES)},
            ensure_ascii=False) + "\n")
        self.output_stream.flush()
        self.context.start_heartbeat()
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


def main() -> int:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    context = WorkerContext(
        owner=os.environ.get("RIVULET_DSH_OWNER") or f"dsh-worker-{os.getpid()}",
        session_id=os.environ.get("RIVULET_DSH_SESSION_ID", ""),
        run_id=os.environ.get("RIVULET_DSH_RUN_ID", ""),
    )
    return DshWorker(context).run()


if __name__ == "__main__":
    raise SystemExit(main())
