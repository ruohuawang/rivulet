"""Shared Teach skill schema, registry and verified executor (Tasks 5.5–5.7).

Skills are versioned JSON documents compatible with the existing Teach v1.1
format (migrated to ``schema_version: 1``). Binding is purely declarative
(``${param}`` / ``{{param}}``); ``eval``, arbitrary scripts and concatenated
shell commands are forbidden. Every step is re-grounded through the shared
Router against a fresh observation; only VERIFIED steps advance.
"""
from __future__ import annotations

import json
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from rivulet.integrations.hybrid.authorization import (
    atomic_json_transaction, controlled_state_dir,
)
from rivulet.integrations.hybrid.contracts import (
    CoreError, HostScope, _strip_secrets, redact_structure,
)
from rivulet.integrations.cua_schema import validate_skill as validate_legacy_skill

__all__ = [
    "SCHEMA_VERSION", "SKILL_STATUSES", "migrate_skill", "validate_skill_document",
    "bind_parameters", "SkillRegistry", "SkillExecutor",
]

SCHEMA_VERSION = 1
SKILL_STATUSES = frozenset(("draft", "needs_review", "registered", "disabled"))
_SKILL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\{\{([A-Za-z_][A-Za-z0-9_]*)\}\}")
_FORBIDDEN_STEP_KEYS = frozenset(("script", "eval", "exec", "cmd", "shell", "command_line"))
_PORTABILITY_LEAK_RE = re.compile(r"(?i)(?:obs1\.|C:\\Users\\|/home/|hwnd\s*[:=])")
MAX_LOOP_ITERATIONS = 10
DEFAULT_MAX_STEPS = 50
DEFAULT_MAX_SECONDS = 300.0


def migrate_skill(raw: dict) -> dict:
    """Migrate legacy Teach skill documents to schema_version 1 without loss."""
    if not isinstance(raw, dict):
        raise CoreError("SKILL_INVALID", "Skill must be an object")
    skill = dict(raw)
    skill.setdefault("schema_version", SCHEMA_VERSION)
    skill_id = str(skill.get("skill_id") or skill.get("id") or "").strip()
    if not _SKILL_ID_RE.fullmatch(skill_id):
        raise CoreError("SKILL_INVALID", "Invalid skill_id")
    skill["id"] = skill_id
    skill["skill_id"] = skill_id
    version = int(skill.get("revision") or skill.get("version") or 1)
    skill["version"] = version
    skill["revision"] = version
    skill.setdefault("name", skill_id)
    skill.setdefault("source", "demonstration")
    skill.setdefault("status", "draft")
    skill.setdefault("parameters", {})
    skill.setdefault("preconditions", [])
    skill.setdefault("steps", [])
    skill.setdefault("postconditions", [])
    skill.setdefault("recovery", [])
    skill.setdefault("evidence", [])
    skill.setdefault("applicable", {"window_types": [], "apps": []})
    skill.setdefault("required_capabilities", ["uia"])
    skill.setdefault("step_dependencies", {})
    skill.setdefault("target_candidates", [])
    skill.setdefault("visual_anchors", [])
    skill.setdefault("timeout_s", 30.0)
    skill.setdefault("recovery_policy", {"max_attempts": 2, "max_seconds": 60.0,
                                         "on_unknown": "verify_only"})
    skill.setdefault("history", [])
    return skill


def validate_skill_document(skill: dict) -> list[str]:
    """Pure-data validation of a v1 skill; returns problems (empty = valid)."""
    problems: list[str] = []
    try:
        migrated = migrate_skill(skill)
    except CoreError as exc:
        return [exc.message]
    if int(migrated.get("schema_version") or 0) != SCHEMA_VERSION:
        problems.append(f"schema_version must be {SCHEMA_VERSION}")
    if migrated.get("status") not in SKILL_STATUSES:
        problems.append(f"status must be one of {sorted(SKILL_STATUSES)}")
    declared = migrated.get("parameters") or {}
    if not isinstance(declared, dict):
        problems.append("parameters must be an object")
        declared = {}
    for name, spec in declared.items():
        if not isinstance(spec, dict):
            problems.append(f"parameter {name} must be an object")
        elif spec.get("required") and "default" in spec:
            problems.append(f"parameter {name} cannot be required and have a default")
    steps = migrated.get("steps")
    if not isinstance(steps, list) or not steps:
        problems.append("steps must be a non-empty list")
        return problems + validate_legacy_skill(migrated)
    seen: set[str] = set()
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            problems.append(f"step {index} must be an object")
            continue
        step_id = str(step.get("id") or f"step_{index + 1}")
        if step_id in seen:
            problems.append(f"duplicate step id: {step_id}")
        seen.add(step_id)
        if any(key in step for key in _FORBIDDEN_STEP_KEYS):
            problems.append(f"step {index} contains forbidden script/command execution")
        action = step.get("action")
        if action not in {"click", "right_click", "double_click", "move", "drag",
                          "scroll", "type", "key", "invoke", "set_value", "fill",
                          "navigate", "verify", "wait_for_change", "branch", "loop"}:
            problems.append(f"step {index} has unsupported action: {action}")
        if action in {"branch", "loop"}:
            limit = step.get("max_iterations")
            if action == "loop" and (type(limit) is not int or not 1 <= limit <= MAX_LOOP_ITERATIONS):
                problems.append(f"step {index} loop needs bounded max_iterations (1..{MAX_LOOP_ITERATIONS})")
        if action not in {"branch", "loop", "verify", "wait_for_change"}:
            target = step.get("target")
            if not isinstance(target, dict) or not target:
                problems.append(f"step {index} requires a semantic target")
            elif _PORTABILITY_LEAK_RE.search(json.dumps(target, ensure_ascii=False)):
                problems.append(f"step {index} target contains non-portable window/token/path data")
        # Check parameter placeholders are declared.
        serialized = json.dumps(step, ensure_ascii=False)
        for match in _PLACEHOLDER_RE.finditer(serialized):
            name = match.group(1) or match.group(2)
            if name not in declared:
                problems.append(f"step {index} references undeclared parameter: {name}")
        # An executable step needs an explicit, verifiable postcondition.
        if action not in {"branch", "loop"}:
            expectation = step.get("expectation") or step.get("postcondition")
            if not expectation:
                problems.append(f"step {index} needs a verifiable postcondition")
    problems.extend(validate_legacy_skill(migrated))
    return problems


def bind_parameters(value: Any, parameters: dict) -> Any:
    """Declarative ${name} / {{name}} substitution; no eval or script execution."""
    if isinstance(value, str):
        def _replace(match: re.Match) -> str:
            name = match.group(1) or match.group(2)
            if name not in parameters:
                raise CoreError("SKILL_INVALID", f"Unbound or missing parameter: {name}")
            replacement = parameters[name]
            if isinstance(replacement, (dict, list)):
                raise CoreError("SKILL_INVALID", f"Parameter {name} must be a scalar")
            return str(replacement)
        return _PLACEHOLDER_RE.sub(_replace, value)
    if isinstance(value, dict):
        return {key: bind_parameters(item, parameters) for key, item in value.items()}
    if isinstance(value, list):
        return [bind_parameters(item, parameters) for item in value]
    return value


class SkillRegistry:
    """Atomic, versioned skill library shared by both hosts."""

    def __init__(self, *, base_dir: Optional[Path] = None,
                 clock: Callable[[], float] = time.time):
        self.base_dir = Path(base_dir) if base_dir is not None else controlled_state_dir()
        self.clock = clock
        self.skills_dir = self.base_dir / "skills"
        self.index_path = self.base_dir / "skills_index.json"
        self.history_path = self.base_dir / "skill_history.json"
        self.media_dir = self.base_dir / "teach_media"

    def _doc_path(self, skill_id: str, revision: int) -> Path:
        return self.skills_dir / skill_id / f"v{int(revision)}.json"

    def _read_doc(self, skill_id: str, revision: int) -> dict:
        path = self._doc_path(skill_id, revision)
        if not path.is_file():
            raise CoreError("SKILL_INVALID", f"Skill version not found: {skill_id} v{revision}")
        return migrate_skill(json.loads(path.read_text(encoding="utf-8")))

    def _write_doc(self, skill: dict, *, expected_revision: Optional[int] = None) -> dict:
        problems = validate_skill_document(skill)
        if problems:
            raise CoreError("SKILL_INVALID", "Skill failed validation", details={"problems": problems})
        doc = migrate_skill(skill)
        skill_id, revision = doc["skill_id"], int(doc["revision"])
        target = self._doc_path(skill_id, revision)
        if target.exists() and expected_revision is None:
            raise CoreError("SKILL_INVALID", "Version conflict: revise expected_revision",
                            details={"skill_id": skill_id, "revision": revision})
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + f".{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
            import os
            os.replace(tmp, target)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

        def _index(index: dict) -> dict:
            entries = index.setdefault("skills", {})
            current = entries.get(skill_id) or {"name": doc["name"], "latest": 0, "revisions": {}}
            if expected_revision is not None and current.get("latest", 0) > revision:
                raise CoreError("SKILL_INVALID", "Version conflict: newer revision exists")
            current["name"] = doc["name"]
            current["latest"] = max(int(current.get("latest") or 0), revision)
            revs = current.setdefault("revisions", {})
            revs[str(revision)] = {
                "status": doc["status"], "goal": doc.get("goal", ""),
                "updated_at": self.clock(), "path": str(target.resolve()),
                "required_capabilities": doc.get("required_capabilities", []),
            }
            entries[skill_id] = current
            return index

        with atomic_json_transaction(self.index_path, default={}, mutate=_index):
            pass
        return doc

    def save_draft(self, skill: dict, *, expected_revision: Optional[int] = None) -> dict:
        doc = migrate_skill(skill)
        if doc.get("status") == "registered":
            raise CoreError("SKILL_INVALID", "Use register() to publish a registered skill")
        return self._write_doc(doc, expected_revision=expected_revision)

    def edit(self, skill_id: str, *, revision: Optional[int] = None,
             patch: Optional[dict] = None, rename: Optional[str] = None,
             expected_revision: Optional[int] = None,
             create_new_revision: bool = True) -> dict:
        """Edit a draft/needs_review skill; registered revisions stay immutable."""
        with atomic_json_transaction(self.index_path, default={}) as box:
            entry = (box["data"] or {}).get("skills", {}).get(skill_id)
        rev = int(revision or (entry or {}).get("latest") or 0)
        if not rev:
            raise CoreError("SKILL_INVALID", f"Unknown skill: {skill_id}")
        doc = self._read_doc(skill_id, rev)
        if doc["status"] in {"registered", "disabled"} and not create_new_revision:
            raise CoreError("SKILL_INVALID", "Registered skills are immutable; create a new revision")
        updated = dict(doc)
        if patch:
            forbidden = {"id", "skill_id", "version", "revision", "schema_version"}
            updated.update({k: v for k, v in patch.items() if k not in forbidden})
        if rename:
            updated["name"] = str(rename)
        if create_new_revision and doc["status"] in {"registered", "disabled"}:
            updated["revision"] = doc["revision"] + 1
            updated["version"] = updated["revision"]
            updated["status"] = "draft"
        return self._write_doc(updated, expected_revision=expected_revision)

    def register(self, skill_id: str, *, revision: Optional[int] = None,
                 expected_revision: Optional[int] = None) -> dict:
        """Register a validated skill; incomplete drafts cannot be registered."""
        doc = self.get(skill_id, revision)
        problems = validate_skill_document(doc)
        if problems:
            raise CoreError("SKILL_INVALID", "Incomplete draft cannot be registered",
                            details={"problems": problems})
        if doc.get("status") == "needs_review":
            raise CoreError("SKILL_INVALID", "Resolve needs_review steps and confirm manually first")
        doc = dict(doc, status="registered")
        return self._write_doc(doc, expected_revision=expected_revision)

    def set_status(self, skill_id: str, status: str, *, revision: Optional[int] = None) -> dict:
        if status not in SKILL_STATUSES:
            raise CoreError("SKILL_INVALID", f"Invalid status: {status}")
        doc = self.get(skill_id, revision)
        return self._write_doc(dict(doc, status=status))

    def get(self, skill_id: str, revision: Optional[int] = None) -> dict:
        if revision is None:
            with atomic_json_transaction(self.index_path, default={}) as box:
                entry = (box["data"] or {}).get("skills", {}).get(skill_id)
            if not entry:
                raise CoreError("SKILL_INVALID", f"Unknown skill: {skill_id}")
            revision = int(entry.get("latest") or 0)
        return self._read_doc(skill_id, revision)

    def list(self, *, include_disabled: bool = True) -> list[dict]:
        with atomic_json_transaction(self.index_path, default={}) as box:
            skills = (box["data"] or {}).get("skills", {})
        out = []
        for skill_id, entry in sorted(skills.items()):
            for rev, info in sorted((entry.get("revisions") or {}).items(),
                                    key=lambda kv: int(kv[0]), reverse=True):
                if not include_disabled and info.get("status") == "disabled":
                    continue
                out.append({"skill_id": skill_id, "name": entry.get("name", skill_id),
                            "revision": int(rev), "status": info.get("status"),
                            "goal": info.get("goal", ""),
                            "required_capabilities": info.get("required_capabilities", [])})
        return out

    def resolve_candidates(self, name_or_id: str) -> list[dict]:
        """Return conflicting name candidates for explicit user selection."""
        return [item for item in self.list() if item["skill_id"] == name_or_id
                or item["name"] == name_or_id]

    def copy(self, skill_id: str, *, new_skill_id: str, revision: Optional[int] = None) -> dict:
        if not _SKILL_ID_RE.fullmatch(str(new_skill_id)):
            raise CoreError("SKILL_INVALID", "Invalid new skill_id")
        doc = dict(self.get(skill_id, revision))
        doc["skill_id"] = new_skill_id
        doc["id"] = new_skill_id
        doc["revision"] = 1
        doc["version"] = 1
        doc["status"] = "draft"
        return self._write_doc(doc)

    def disable(self, skill_id: str, *, revision: Optional[int] = None) -> dict:
        return self.set_status(skill_id, "disabled", revision=revision)

    def delete(self, skill_id: str, *, revision: Optional[int] = None,
               remove_media: bool = True) -> dict:
        """Delete a skill revision and clean associated media; keep redacted history."""
        doc = self.get(skill_id, revision)
        rev = int(doc["revision"])
        path = self._doc_path(skill_id, rev)
        if path.is_file():
            path.unlink()
        if remove_media:
            for media in self.media_dir.glob(f"{skill_id}_v{rev}_*"):
                if media.is_file():
                    media.unlink()
                elif media.is_dir():
                    shutil.rmtree(media, ignore_errors=True)

        def _index(index: dict) -> dict:
            skills = index.setdefault("skills", {})
            entry = skills.get(skill_id)
            if entry:
                (entry.get("revisions") or {}).pop(str(rev), None)
                remaining = entry.get("revisions") or {}
                if not remaining:
                    skills.pop(skill_id, None)
                else:
                    entry["latest"] = max(int(k) for k in remaining)
            return index

        with atomic_json_transaction(self.index_path, default={}, mutate=_index):
            pass
        return {"deleted": True, "skill_id": skill_id, "revision": rev}

    def export(self, skill_id: str, *, revision: Optional[int] = None,
               include_media: bool = False) -> dict:
        doc = self.get(skill_id, revision)
        payload = {"export_version": 1, "skill": doc, "media": []}
        if include_media:
            for media in sorted(self.media_dir.glob(f"{skill_id}_v{doc['revision']}_*")):
                if media.is_file() and media.stat().st_size < 16 * 1024 * 1024:
                    payload["media"].append({"name": media.name,
                                             "bytes": media.stat().st_size,
                                             "content": media.read_bytes().decode("latin-1")})
        return payload

    def import_document(self, payload: dict, *, expected_revision: Optional[int] = None) -> dict:
        if not isinstance(payload, dict) or "skill" not in payload:
            raise CoreError("SKILL_INVALID", "Import payload must contain a skill object")
        doc = migrate_skill(payload["skill"])
        doc["status"] = "draft" if doc["status"] != "disabled" else "disabled"
        if payload.get("media"):
            self.media_dir.mkdir(parents=True, exist_ok=True)
            for item in payload["media"]:
                if isinstance(item, dict) and item.get("name") and isinstance(item.get("content"), str):
                    target = self.media_dir / str(item["name"]).replace("..", "_")
                    target.write_bytes(item["content"].encode("latin-1"))
        return self._write_doc(doc, expected_revision=expected_revision)

    def append_history(self, scope: HostScope, record: dict) -> dict:
        """Append a redacted execution history record (no passwords or raw text)."""
        entry = redact_structure(dict(record or {}))
        entry["scope"] = scope.to_dict()
        entry["ts"] = self.clock()

        def _append(history: dict) -> dict:
            rows = history.setdefault("runs", [])
            rows.append(entry)
            history["runs"] = rows[-500:]
            return history

        with atomic_json_transaction(self.history_path, default={}, mutate=_append):
            pass
        return entry


class SkillExecutor:
    """Execute a parameterized skill via shared Router re-grounding."""

    def __init__(self, *, registry: SkillRegistry,
                 verifier: Callable[[dict, dict], Optional[bool]],
                 recovery: Any = None,
                 max_steps: int = DEFAULT_MAX_STEPS,
                 max_seconds: float = DEFAULT_MAX_SECONDS):
        self.registry = registry
        self.verifier = verifier
        self.recovery = recovery
        self.max_steps = max_steps
        self.max_seconds = max_seconds

    @staticmethod
    def _bind_parameters(doc: dict, parameters: dict) -> dict:
        bound = dict(parameters or {})
        declared = doc.get("parameters") or {}
        for name, spec in declared.items():
            if name in bound:
                continue
            if isinstance(spec, dict) and "default" in spec:
                bound[name] = spec["default"]
            elif isinstance(spec, dict) and spec.get("required"):
                raise CoreError("SKILL_INVALID", f"Missing required skill parameter: {name}")
        return bound

    @staticmethod
    def _route_step(router: Any, observation: Any, target: dict, action: str,
                    scope: HostScope, *, origin: str = "", url: str = "") -> Any:
        """Re-resolve a target per step; unique semantic first, local then full."""
        if hasattr(observation, "observation"):
            observation = observation.observation or {}
        capabilities = getattr(router, "capabilities", None)
        if capabilities is None:
            capabilities = {"dom": True, "uia": True, "region": True, "full": True}
        if not any(capabilities.values()):
            raise CoreError("CAPABILITY_UNAVAILABLE", "No execution capability available",
                            status="UNSUPPORTED")
        if target.get("requires_foreground"):
            raise CoreError("FOREGROUND_AUTHORIZATION_REQUIRED",
                            "Target requires foreground authorization", status="BLOCKED")
        return router.decide(observation, target=target, action={"action": action},
                             origin=origin, url=url) if hasattr(router, "decide") else None

    def run(self, skill_id: str, *, scope: HostScope, parameters: Optional[dict] = None,
            revision: Optional[int] = None, router: Any = None,
            observe: Optional[Callable[[], Any]] = None,
            resolver: Optional[Callable[[dict, dict], dict]] = None,
            executor: Callable[[str, dict, dict], dict],
            cancel: Optional[Callable[[], bool]] = None,
            pause: Optional[Callable[[], bool]] = None,
            takeover: Optional[Callable[[], bool]] = None,
            observation_token: str = "",
            start_index: int = 0) -> dict:
        """Run bound steps with fresh observation, verification and recovery.

        ``start_index`` resumes a paused run at the failed/paused step after a
        fresh observation; an already-dispatched UNKNOWN step is still only
        resolved by trusted verification and never replayed.
        """
        doc = self.registry.get(skill_id, revision)
        problems = validate_skill_document(doc)
        if problems:
            raise CoreError("SKILL_INVALID", "Skill failed validation", details={"problems": problems})
        if doc["status"] == "disabled":
            raise CoreError("SKILL_INVALID", "Disabled skills cannot be executed")
        bound = self._bind_parameters(doc, parameters)
        steps = list(doc["steps"])
        dependencies = doc.get("step_dependencies") or {}
        policy = doc.get("recovery_policy") or {}
        max_attempts = max(1, int(policy.get("max_attempts", 2)))
        started_at = time.monotonic()
        deadline = started_at + min(float(doc.get("timeout_s") or self.max_seconds),
                                    self.max_seconds)
        history: list[dict] = []
        status = "VERIFIED"
        failure: dict = {}
        step_index = max(0, min(int(start_index or 0), len(steps)))
        executed = 0

        while step_index < len(steps) and executed < self.max_steps:
            if cancel and cancel():
                status, failure = "CANCELLED", {"reason": "Cancelled", "step_index": step_index}
                break
            if pause and pause():
                status, failure = "PAUSED", {"reason": "Paused by user", "step_index": step_index}
                break
            if takeover and takeover():
                status, failure = "TAKEOVER", {"reason": "Human takeover", "step_index": step_index}
                break
            if time.monotonic() >= deadline:
                status, failure = "FAILED", {"reason": "Skill timeout", "step_index": step_index}
                break
            step = steps[step_index]
            step_id = str(step.get("id") or f"step_{step_index + 1}")
            for dep in dependencies.get(step_id, []) or []:
                prior = next((h for h in history if h.get("step_id") == dep), None)
                if prior is None or prior.get("status") != "VERIFIED":
                    status, failure = "FAILED", {
                        "reason": f"Dependency {dep} is not verified", "step_index": step_index}
                    break
            if failure:
                break
            action = str(step.get("action") or "")
            started = time.monotonic()
            # Bounded declarative conditionals / loops.
            if action == "branch":
                condition = step.get("when") or {}
                flag = bool(bound.get(str(condition.get("parameter") or ""),
                                      condition.get("equals")))
                step_index = int(step.get("then_index") if flag else step.get("else_index", step_index + 1))
                executed += 1
                continue
            if action == "loop":
                limit = min(int(step.get("max_iterations") or 1), MAX_LOOP_ITERATIONS)
                body = list(step.get("body") or [])
                if body and executed + limit * len(body) <= self.max_steps:
                    steps[step_index:step_index + 1] = body * limit
                    continue
                status, failure = "FAILED", {"reason": "Loop bound exceeded", "step_index": step_index}
                break

            try:
                bound_step = bind_parameters(step, bound)
            except CoreError as exc:
                status, failure = "FAILED", {"reason": exc.message, "step_index": step_index}
                break
            observation = observe() if observe is not None else None
            # Every step acts on a freshly observed state; carry its token so
            # the action is not rejected as STALE_OBSERVATION.
            fresh_token = observation_token
            if isinstance(observation, dict):
                fresh_token = (observation.get("observation_token")
                               or observation.get("token") or fresh_token)
            elif observation is not None:
                fresh_token = getattr(observation, "token", "") or fresh_token
            target = bound_step.get("target") or {}
            decision = self._route_step(
                router, observation, target, action, scope,
                origin=str(target.get("origin") or ""), url=str(target.get("url") or ""))
            if decision is not None and decision.unsupported:
                status, failure = "UNSUPPORTED", {
                    "reason": decision.reason, "code": decision.reason_code,
                    "step_index": step_index}
                break
            route = getattr(decision, "route", "unsupported")
            reason_code = getattr(decision, "reason_code", "OK")
            resolved = resolver(target, bound_step.get("coordinate_hint"), step=bound_step) if resolver else {"resolved": True}
            if not resolved.get("resolved", True):
                status, failure = "UNKNOWN", {
                    "reason": resolved.get("reason") or "Target could not be uniquely resolved",
                    "step_index": step_index, "route": route}
                break
            params = dict(bound_step.get("parameters") or {})
            params.update({"expectation": bound_step.get("expectation"),
                           "target": target, "route": route,
                           "observation_token": fresh_token})
            for key in ("element_id", "observation_token"):
                if resolved.get(key):
                    params[key] = resolved[key]
            for key in ("x", "y"):
                if resolved.get(key) is not None:
                    params[key] = resolved[key]
            attempt = 0
            step_status = "UNKNOWN"
            step_reason = ""
            while attempt < max_attempts:
                attempt += 1
                out = executor(action, params, step=bound_step)
                out = out if isinstance(out, dict) else {"ok": bool(out)}
                lifecycle = str(out.get("lifecycle") or (
                    "UNDISPATCHED" if out.get("status") == "NOT_EXECUTED" else
                    "VERIFIED" if out.get("status") == "VERIFIED" else "DISPATCHED_UNKNOWN"))
                if lifecycle == "UNDISPATCHED" and attempt < max_attempts:
                    # Nothing was dispatched: re-ground with a fresh observation.
                    observation = observe() if observe is not None else None
                    if isinstance(observation, dict):
                        retry_token = (observation.get("observation_token")
                                       or observation.get("token") or "")
                    elif observation is not None:
                        retry_token = getattr(observation, "token", "") or ""
                    else:
                        retry_token = ""
                    if retry_token:
                        params["observation_token"] = retry_token
                    if resolver is not None:
                        retry_resolved = resolver(target, bound_step.get("coordinate_hint"),
                                                  step=bound_step)
                        if retry_resolved.get("resolved", True):
                            for key in ("element_id", "observation_token", "x", "y"):
                                if retry_resolved.get(key) is not None:
                                    params[key] = retry_resolved[key]
                    continue
                if lifecycle == "DISPATCHED_UNKNOWN" or out.get("status") == "UNKNOWN":
                    step_status = "UNKNOWN"
                    step_reason = "Dispatched action requires trusted verification; no replay"
                    if self.recovery is not None:
                        action_id = str(out.get("action_id") or "")
                        fresh = observe() if observe is not None else None
                        if action_id and fresh is not None:
                            rec = self.recovery.recover(
                                scope, action_id, fresh_observation=fresh,
                                expectation=bound_step.get("expectation") or {},
                                verifier="internal_observation")
                            if rec.get("status") == "VERIFIED":
                                step_status = "VERIFIED"
                                step_reason = ""
                    break
                if out.get("status") == "VERIFIED" or out.get("ok") is True:
                    expectation = bound_step.get("expectation") or {}
                    check = self.verifier(expectation, out)
                    if check is True or (check is None and out.get("status") == "VERIFIED"):
                        step_status = "VERIFIED"
                    else:
                        step_status = "UNKNOWN"
                        step_reason = "Trusted postcondition did not hold"
                    break
                step_status = "FAILED"
                step_reason = str(out.get("error") or "Action failed")
                break
            elapsed_ms = round((time.monotonic() - started) * 1000.0, 3)
            record = {
                "step_id": step_id, "step_index": step_index, "action": action,
                "status": step_status, "route": route, "reason_code": reason_code,
                "elapsed_ms": elapsed_ms, "attempts": attempt,
                "error": _strip_secrets(step_reason),
            }
            history.append(record)
            if step_status != "VERIFIED":
                status, failure = step_status, {
                    "reason": step_reason, "step_index": step_index,
                    "route": route, "recovery_position": step_index}
                break
            step_index += 1
            executed += 1

        result = {"status": status, "skill_id": skill_id, "revision": int(doc["revision"]),
                  "steps": history, "failure": failure,
                  "recovery_position": (failure or {}).get("recovery_position"),
                  "next_step_index": step_index if status in {"PAUSED", "CANCELLED", "TAKEOVER"} else None,
                  "elapsed_ms": round((time.monotonic() - started_at) * 1000.0, 3)}
        self.registry.append_history(scope, result)
        return result
