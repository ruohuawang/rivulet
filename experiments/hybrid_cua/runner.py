"""Reproducible Round 01 hybrid CUA experiment runner (headless skeleton).

Executes one ``(task_id, strategy, repeat)`` with injectable ``desktop_backend``,
``dom_backend`` and ``model_client``. No GUI actions or network calls are
performed unless the caller supplies live backends / a real API key.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import platform
import random
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from experiments.hybrid_cua import metrics, oracle
from experiments.hybrid_cua.contracts import Action, Observation, Receipt, TimingAccumulator
from experiments.hybrid_cua.fixtures import setup

__all__ = [
    "STRATEGIES", "DEFAULT_CONFIG_PATH", "DEFAULT_MAX_MODEL_CALLS",
    "DEFAULT_TIMEOUT_S", "DEFAULT_SEED", "TEXT_MODEL", "VISION_MODEL", "API_BASE",
    "DEFAULT_CONFIG", "load_config", "save_config", "freeze_config",
    "build_model_client", "ModelClient", "OfflineModelClient",
    "strategy_order", "run_one", "Runner", "run_experiment", "summary_markdown",
]

STRATEGIES: tuple[str, ...] = ("V", "S", "H", "A")
DEFAULT_MAX_MODEL_CALLS = 40
DEFAULT_TIMEOUT_S = 180
DEFAULT_SEED = 20261230
TEXT_MODEL = "qwen-plus"
VISION_MODEL = "qwen3-vl-plus"
API_BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = PACKAGE_DIR / "config.json"
BASELINE_SHA_PATH = PACKAGE_DIR / "BASELINE_SHA"
RESULTS_DIR = Path("results")

_PROMPT_TEMPLATE = "rivulet-1.2-round01-hybrid-cua:v1"


def _baseline_sha() -> str:
    try:
        return BASELINE_SHA_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _default_config() -> dict[str, Any]:
    return {
        "experiment": "rivulet-1.2-round01-hybrid-cua",
        "baseline_commit": _baseline_sha(),
        "frozen": True,
        "machine": platform.node(),
        "dpi": 96,
        "app_versions": {
            "browser": "synthetic-local",
            "notepad": "synthetic-local",
            "explorer": "synthetic-local",
            "cross_app": "synthetic-local",
        },
        "text_model": TEXT_MODEL,
        "vision_model": VISION_MODEL,
        "api_base": API_BASE,
        "sampling": {"temperature": 0.0, "top_p": 1.0, "max_tokens": 512, "seed": DEFAULT_SEED},
        "prompt_template": _PROMPT_TEMPLATE,
        "prompt_template_hash": hashlib.sha256(_PROMPT_TEMPLATE.encode("utf-8")).hexdigest(),
        "budgets": {"max_model_calls": DEFAULT_MAX_MODEL_CALLS,
                    "timeout_s": DEFAULT_TIMEOUT_S},
        "max_model_calls": DEFAULT_MAX_MODEL_CALLS,
        "timeout_s": DEFAULT_TIMEOUT_S,
        "seed": DEFAULT_SEED,
        "strategies": list(STRATEGIES),
        "repeats": 1,
        "site_host": "127.0.0.1",
        "site_port": 0,
    }


DEFAULT_CONFIG: dict[str, Any] = _default_config()


def _scrub_config(data: Mapping[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(dict(data))
    for key in ("api_key", "DASHSCOPE_API_KEY", "authorization", "Authorization"):
        result.pop(key, None)
    return dict(metrics.redact(result))


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    """Load freezable config from ``config.json`` if present, else defaults."""
    config = _default_config()
    target = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    if not target.is_file():
        if path is not None:
            raise FileNotFoundError(f"Config file not found: {target}")
        return config
    with target.open("r", encoding="utf-8") as handle:
        loaded = json.load(handle)
    if not isinstance(loaded, dict):
        raise ValueError("Config must be a JSON object")
    config.update(loaded)
    budgets = dict(loaded.get("budgets") or {})
    budgets.setdefault("max_model_calls", loaded.get("max_model_calls", DEFAULT_MAX_MODEL_CALLS))
    budgets.setdefault("timeout_s", loaded.get("timeout_s", DEFAULT_TIMEOUT_S))
    if "max_model_calls" in loaded:
        budgets["max_model_calls"] = loaded["max_model_calls"]
    if "timeout_s" in loaded:
        budgets["timeout_s"] = loaded["timeout_s"]
    budgets["max_model_calls"] = int(budgets["max_model_calls"])
    budgets["timeout_s"] = int(budgets["timeout_s"])
    config["budgets"] = budgets
    config["max_model_calls"] = budgets["max_model_calls"]
    config["timeout_s"] = budgets["timeout_s"]
    return _scrub_config(config)


def freeze_config(config: Mapping[str, Any]) -> dict[str, Any]:
    """Return a frozen, redacted copy with a recomputed prompt template hash."""
    frozen = _scrub_config(config)
    frozen["frozen"] = True
    frozen["prompt_template_hash"] = hashlib.sha256(
        str(frozen.get("prompt_template", _PROMPT_TEMPLATE)).encode("utf-8")).hexdigest()
    return frozen


def save_config(config: Mapping[str, Any], path: str | Path | None = None,
                *, freeze: bool = True) -> Path:
    """Write a frozen, redacted config (never writes raw API keys)."""
    target = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = freeze_config(config) if freeze else _scrub_config(config)
    with target.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=True, indent=2, sort_keys=True)
        handle.write("\n")
    return target


def _http_transport(url: str, headers: dict[str, str], body: dict[str, Any],
                    *, timeout_s: float = 30.0) -> dict[str, Any]:
    request = urllib.request.Request(
        url, data=json.dumps(body, ensure_ascii=True).encode("utf-8"),
        headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=timeout_s) as response:
        return json.loads(response.read().decode("utf-8"))


class ModelClient:
    """OpenAI-compatible DashScope client recording tokens and monotonic timings."""

    def __init__(self, config: Mapping[str, Any] | None = None, *,
                 api_key: str | None = None,
                 transport: Callable[[str, dict[str, str], dict[str, Any]], dict[str, Any]] | None = None):
        self.config = dict(config or load_config())
        self._api_key = str(api_key if api_key is not None else os.environ.get("DASHSCOPE_API_KEY") or "")
        self.api_base = str(self.config.get("api_base") or API_BASE)
        self.text_model = str(self.config.get("text_model") or TEXT_MODEL)
        self.vision_model = str(self.config.get("vision_model") or VISION_MODEL)
        self.sampling = dict(self.config.get("sampling") or {})
        self.transport = transport or (lambda url, headers, body:
                                       _http_transport(url, headers, body))
        self.calls = 0
        self.tokens = {"prompt_tokens": 0, "completion_tokens": 0}
        self.timings_ns = {"model_request": 0, "model_response": 0}

    def complete(self, messages: Any, *, vision: bool = False,
                 **overrides: Any) -> dict[str, Any]:
        if not self._api_key:
            raise RuntimeError("DASHSCOPE_API_KEY is not set")
        model = self.vision_model if vision else self.text_model
        body = {"model": model, "messages": messages, **self.sampling, **overrides}
        headers = {"Content-Type": "application/json",
                   "Authorization": "Bearer " + self._api_key}
        request_start = time.monotonic_ns()
        try:
            response = self.transport(self.api_base, headers, body)
        except Exception as exc:
            self.timings_ns["model_request"] += max(0, time.monotonic_ns() - request_start)
            raise RuntimeError(metrics.redact(str(exc))) from None
        response_start = time.monotonic_ns()
        usage = response.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        choices = response.get("choices") or []
        content = ""
        if choices:
            content = str((choices[0].get("message") or {}).get("content") or "")
        response_end = time.monotonic_ns()
        self.calls += 1
        self.tokens["prompt_tokens"] += prompt_tokens
        self.tokens["completion_tokens"] += completion_tokens
        self.timings_ns["model_request"] += max(0, response_start - request_start)
        self.timings_ns["model_response"] += max(0, response_end - response_start)
        return {
            "content": content,
            "model": model,
            "usage": {"prompt_tokens": prompt_tokens,
                      "completion_tokens": completion_tokens},
            "timings_ns": {"model_request": max(0, response_start - request_start),
                           "model_response": max(0, response_end - response_start)},
        }

    __call__ = complete

    def to_log_dict(self) -> dict[str, Any]:
        return {
            "text_model": self.text_model,
            "vision_model": self.vision_model,
            "api_base": self.api_base,
            "api_key_present": bool(self._api_key),
            "calls": self.calls,
            "tokens": dict(self.tokens),
            "timings_ns": dict(self.timings_ns),
        }


class OfflineModelClient:
    """Deterministic, offline placeholder used only when no model client is injected."""

    def __init__(self) -> None:
        self.calls = 0
        self.tokens = {"prompt_tokens": 0, "completion_tokens": 0}
        self.timings_ns = {"model_request": 0, "model_response": 0}

    def complete(self, messages: Any = None, *, vision: bool = False,
                 **_kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        return {
            "content": "RIVULET_SYNTHETIC_OFFLINE_PLAN",
            "model": VISION_MODEL if vision else TEXT_MODEL,
            "usage": {"prompt_tokens": 0, "completion_tokens": 0},
            "timings_ns": {"model_request": 0, "model_response": 0},
        }

    __call__ = complete

    def to_log_dict(self) -> dict[str, Any]:
        return {"text_model": TEXT_MODEL, "vision_model": VISION_MODEL,
                "api_key_present": False, "calls": self.calls,
                "tokens": dict(self.tokens), "timings_ns": dict(self.timings_ns)}


def build_model_client(config: Mapping[str, Any] | None = None, *,
                       api_key: str | None = None, transport=None) -> ModelClient:
    """Build a DashScope-compatible client reading ``DASHSCOPE_API_KEY``."""
    return ModelClient(config=config, api_key=api_key, transport=transport)


def strategy_order(strategies: Sequence[str] | None = None, *,
                   seed: int | None = None, config: Mapping[str, Any] | None = None) -> list[str]:
    """Deterministically randomize strategy order with a fixed seed."""
    pool = list(strategies or (config or {}).get("strategies") or STRATEGIES)
    unknown = set(pool) - set(STRATEGIES)
    if unknown:
        raise ValueError(f"Unknown strategies: {sorted(unknown)}")
    value = int(seed if seed is not None else (config or {}).get("seed", DEFAULT_SEED))
    return random.Random(value).sample(pool, len(pool))


def _budget(config: Mapping[str, Any]) -> tuple[int, int]:
    budgets = config.get("budgets") or {}
    raw_calls = config.get("max_model_calls", budgets.get("max_model_calls", DEFAULT_MAX_MODEL_CALLS))
    raw_timeout = config.get("timeout_s", budgets.get("timeout_s", DEFAULT_TIMEOUT_S))
    return int(raw_calls if raw_calls is not None else DEFAULT_MAX_MODEL_CALLS), \
        int(raw_timeout if raw_timeout is not None else DEFAULT_TIMEOUT_S)


def _observe(backend: Any, dom_backend: Any, task_id: str, strategy: str,
             base_dir: Path, run_id: str, acc: TimingAccumulator) -> Observation:
    mode = {"V": "full", "S": "semantic", "H": "full", "A": "region"}[strategy]
    dom_candidates: list[dict[str, Any]] = []
    if dom_backend is not None:
        if hasattr(dom_backend, "query"):
            dom_candidates = list(dom_backend.query(task_id=task_id, strategy=strategy,
                                                    base_dir=str(base_dir)) or [])
        elif callable(dom_backend):
            dom_candidates = list(dom_backend(task_id) or [])
    now_ns = time.monotonic_ns()
    obs_dict: dict[str, Any] = {
        "run_id": run_id,
        "session_id": f"{run_id}:{task_id}",
        "window": {},
        "revision": 1,
        "timestamp_ns": time.time_ns(),
        "monotonic_ns": now_ns,
        "mode": mode,
        "dom_candidates": dom_candidates,
        "uia_candidates": [],
        "image": None,
        "image_width": 0,
        "image_height": 0,
        "phys_width": 0,
        "phys_height": 0,
        "crop": {"left": 0, "top": 0, "width": 0, "height": 0,
                 "scale_x": 1.0, "scale_y": 1.0,
                 "orig_width": 0, "orig_height": 0} if strategy == "A" else None,
        "uia_available": False,
        "uia_complete": False,
        "ambiguous": strategy in ("V", "H", "A"),
        "token": "",
        "timings_ns": acc.snapshot(),
    }
    if backend is not None and hasattr(backend, "observe"):
        returned = backend.observe(task_id=task_id, strategy=strategy, mode=mode,
                                   base_dir=str(base_dir), run_id=run_id)
        if isinstance(returned, Observation):
            return returned
        if isinstance(returned, Mapping):
            obs_dict.update({k: v for k, v in returned.items() if k in Observation.__dataclass_fields__})
    return Observation(**obs_dict)


def _normalize_receipt(raw: Any, *, action: Action, run_id: str,
                       obs: Observation, acc: TimingAccumulator,
                       tokens: dict[str, int]) -> Receipt:
    if isinstance(raw, Receipt):
        return raw
    fields = dict(action_id=action.action_id, run_id=run_id,
                  session_id=action.session_id, revision=obs.revision,
                  route=action.route, route_reason="runner",
                  dispatch_status="NOT_EXECUTED", verification={}, unknown=False,
                  timings_ns=acc.snapshot(), image_bytes=len(obs.image or b""),
                  model_calls=1, tokens=dict(tokens), result="UNSUPPORTED",
                  error_code="NO_DESKTOP_BACKEND")
    if isinstance(raw, Mapping):
        allowed = set(Receipt.__dataclass_fields__)
        fields.update({k: v for k, v in raw.items() if k in allowed})
        timings = raw.get("timings_ns") or {}
        if isinstance(timings, Mapping):
            for key, value in timings.items():
                if key == "approval" and isinstance(value, (int, float)):
                    acc.add("approval", int(value))
            acc.timings_ns.update({str(k): int(v) for k, v in timings.items()
                                   if isinstance(v, (int, float))})
        fields["timings_ns"] = acc.snapshot()
    else:
        acc.stop("dispatch")
        acc.stop("verify")
        fields["timings_ns"] = acc.snapshot()
    return Receipt(**fields)


def run_one(
    task_id: str,
    strategy: str,
    repeat: int = 0,
    *,
    desktop_backend: Any = None,
    dom_backend: Any = None,
    model_client: Any = None,
    config: Mapping[str, Any] | None = None,
    base_dir: str | Path | None = None,
    run_id: str | None = None,
    site_state_url: str | None = None,
) -> dict[str, Any]:
    """Execute one ``(task_id, strategy, repeat)`` with injectable backends."""
    if strategy not in STRATEGIES:
        raise ValueError(f"Unknown strategy: {strategy}")
    task = setup.get_task(task_id)
    cfg = dict(config or load_config())
    max_calls, timeout_s = _budget(cfg)
    run_id = str(run_id or "offline")
    base = Path(base_dir) if base_dir is not None else (RESULTS_DIR / "fixtures_base")
    setup.reset_task(task_id, base)

    acc = TimingAccumulator()
    acc.start("total")
    start_ns = time.monotonic_ns()
    deadline_ns = start_ns + int(timeout_s * 1e9)
    actions: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []
    tokens = {"prompt_tokens": 0, "completion_tokens": 0}
    model_calls = 0
    image_bytes = 0
    failure_type = ""
    timed_out = False
    first_failure_ns: int | None = None

    acc.start("dom_query")
    obs = _observe(desktop_backend, dom_backend, task_id, strategy, base, run_id, acc)
    acc.stop("dom_query")
    image_bytes = len(obs.image or b"")

    action = Action(
        action_id=f"{run_id}:{task_id}:{strategy}:{repeat}:0",
        run_id=run_id,
        session_id=obs.session_id,
        action="invoke",
        target={"kind": "dom", "id": "fixture_target"},
        route=strategy.lower() if strategy != "A" else "region",
        args={"synthetic_goal": task["goal"]},
        precondition={"revision": obs.revision},
        postcondition={"oracle_key": task["oracle_key"]},
        created_ns=time.monotonic_ns(),
    )

    client = model_client if model_client is not None else OfflineModelClient()
    if time.monotonic_ns() >= deadline_ns:
        timed_out = True
        failure_type = "TIMEOUT"
    elif model_calls < max_calls:
        acc.start("model_request")
        messages = [{"role": "user", "content": "RIVULET_SYNTHETIC_TASK_PROMPT"}]
        try:
            if hasattr(client, "complete"):
                response = client.complete(messages, vision=(strategy in ("V", "H", "A")
                                                              and obs.image is not None))
            else:
                response = client(messages)
        except Exception as exc:
            failure_type = "MODEL_ERROR"
            response = {"usage": {}, "timings_ns": {}}
            metrics.redact(str(exc))
        acc.stop("model_request")
        model_calls += 1
        usage = dict((response or {}).get("usage") or {})
        tokens["prompt_tokens"] += int(usage.get("prompt_tokens") or 0)
        tokens["completion_tokens"] += int(usage.get("completion_tokens") or 0)
        r_timings = dict((response or {}).get("timings_ns") or {})
        for key in ("model_request", "model_response"):
            if key in r_timings:
                acc.add(key, int(r_timings[key]))
    else:
        failure_type = "MODEL_BUDGET_EXCEEDED"

    receipt: Receipt | None = None
    if not timed_out and not failure_type:
        acc.start("dispatch")
        try:
            raw = desktop_backend.dispatch(action, observation=obs) if desktop_backend is not None else None
        except Exception as exc:
            raw = {"dispatch_status": "FAILED", "result": "FAILED",
                   "error_code": "DISPATCH_ERROR", "unknown": True,
                   "verification": {"error": metrics.redact(str(exc))}}
        acc.stop("dispatch")
        receipt = _normalize_receipt(raw, action=action, run_id=run_id,
                                     obs=obs, acc=acc, tokens=tokens)
        image_bytes = max(image_bytes, int(receipt.image_bytes))
        acc.start("verify")
        acc.stop("verify")
        if receipt.dispatch_status != "VERIFIED":
            first_failure_ns = time.monotonic_ns()
            failure_type = receipt.error_code or receipt.dispatch_status
    else:
        receipt = Receipt(
            action_id=action.action_id, run_id=run_id, session_id=action.session_id,
            revision=obs.revision, route=action.route, route_reason="budget",
            dispatch_status="NOT_EXECUTED", unknown=False,
            timings_ns=acc.snapshot(), image_bytes=image_bytes,
            model_calls=model_calls, tokens=dict(tokens),
            result="UNSUPPORTED" if failure_type != "TIMEOUT" else "CANCELLED",
            error_code=failure_type,
        )
        first_failure_ns = time.monotonic_ns()

    actions.append(action.to_log_dict())
    receipts.append(receipt.to_log_dict())

    verdict = oracle.check(task_id, base, site_state_url=site_state_url)
    stop_ns = time.monotonic_ns()
    elapsed_ns = max(0, stop_ns - start_ns)
    if elapsed_ns >= deadline_ns:
        timed_out = True
        failure_type = "TIMEOUT"
    acc.stop("total")
    timings = acc.snapshot()
    timings["total"] = elapsed_ns

    success = bool(verdict["success"]) and not timed_out
    if success:
        failure_type = ""
    elif not failure_type:
        failure_type = "POSTCONDITION_FAILED"

    return {
        "run_id": run_id,
        "task_id": task_id,
        "strategy": strategy,
        "repeat": int(repeat),
        "app": task["app"],
        "success": success,
        "timed_out": timed_out,
        "failure_type": failure_type,
        "completion_ns": elapsed_ns,
        "failure_to_stop_ns": max(0, stop_ns - first_failure_ns) if first_failure_ns else 0,
        "model_calls": model_calls,
        "tokens": dict(tokens),
        "image_bytes": image_bytes,
        "timings_ns": timings,
        "approval_wait_inclusive_ns": elapsed_ns,
        "approval_wait_exclusive_ns": max(0, elapsed_ns - int(timings.get("approval") or 0)),
        "oracle_details": verdict["details"],
        "actions": actions,
        "receipts": receipts,
    }


def summary_markdown(summary: Mapping[str, Any], config: Mapping[str, Any]) -> str:
    """Render a redacted human-readable summary (no real input text)."""
    lines = [
        "# Rivulet 1.2 Round 01 Hybrid CUA Summary",
        "",
        f"- run_id: `{summary.get('run_id', '')}`",
        f"- baseline_commit: `{config.get('baseline_commit', '')}`",
        f"- models: `{config.get('text_model')}` / `{config.get('vision_model')}`",
        f"- budgets: {config.get('max_model_calls')} model calls, {config.get('timeout_s')}s per task",
        f"- seed: `{config.get('seed')}`",
        f"- tasks: {summary.get('n_tasks', 0)}, success rate: {summary.get('task_success_rate', 0.0):.3f}",
        f"- action accuracy: {summary.get('action_accuracy', 0.0):.3f}, "
        f"undispatched ratio: {summary.get('undispatched_ratio', 0.0):.3f}",
        f"- timeout ratio: {summary.get('timeout_ratio', 0.0):.3f}",
        f"- completion p50/p95 (s): "
        f"{summary.get('completion_time_s', {}).get('p50', 0.0):.3f} / "
        f"{summary.get('completion_time_s', {}).get('p95', 0.0):.3f}",
        f"- model calls total: {summary.get('model_calls', {}).get('total', 0)}, "
        f"image bytes total: {summary.get('image_bytes', {}).get('total', 0)}",
        "",
        "## By application",
        "",
        "| app | tasks | success | action accuracy | undispatched |",
        "|---|---:|---:|---:|---:|",
    ]
    for app, item in sorted((summary.get("stratified_by_app") or {}).items()):
        lines.append(
            f"| {app} | {item.get('n_tasks', 0)} | "
            f"{item.get('task_success_rate', 0.0):.3f} | "
            f"{item.get('action_accuracy', 0.0):.3f} | "
            f"{item.get('undispatched_ratio', 0.0):.3f} |"
        )
    lines.extend(["", "## Failure types", ""])
    for ftype, count in sorted((summary.get("failure_type_breakdown") or {}).items()):
        lines.append(f"- `{ftype}`: {count}")
    lines.append("")
    return "\n".join(lines)


class Runner:
    """Orchestrates a reproducible batch and writes results/<run_id>/ artifacts."""

    def __init__(self, *, config: Mapping[str, Any] | None = None,
                 base_dir: str | Path | None = None,
                 output_dir: str | Path | None = None,
                 run_id: str | None = None,
                 desktop_backend: Any = None,
                 dom_backend: Any = None,
                 model_client: Any = None,
                 site_state_url: str | None = None,
                 seed: int | None = None):
        self.config = dict(config or load_config())
        self.run_id = str(run_id or ("r01_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                                     + "_" + uuid.uuid4().hex[:8]))
        self.results_dir = (Path(output_dir) if output_dir is not None else RESULTS_DIR) / self.run_id
        self.base_dir = Path(base_dir) if base_dir is not None else (self.results_dir / "base")
        self.desktop_backend = desktop_backend
        self.dom_backend = dom_backend
        self.model_client = model_client
        self.site_state_url = site_state_url
        self.seed = int(seed if seed is not None else self.config.get("seed", DEFAULT_SEED))
        self.actions: list[dict[str, Any]] = []
        self.task_rows: list[dict[str, Any]] = []
        self.metrics = metrics.TaskMetrics(name="all")

    def run(self, *, tasks: Iterable[str] | None = None,
            strategies: Sequence[str] | None = None,
            repeats: int | None = None,
            seed: int | None = None) -> dict[str, Any]:
        task_ids = list(tasks) if tasks is not None else [t["task_id"] for t in setup.load_tasks()]
        if seed is not None:
            self.seed = int(seed)
        ordered = strategy_order(strategies, seed=self.seed, config=self.config)
        n_repeats = int(repeats if repeats is not None else self.config.get("repeats", 1))
        self.results_dir.mkdir(parents=True, exist_ok=True)
        self.actions.clear()
        self.task_rows.clear()
        self.metrics = metrics.TaskMetrics(name="all")

        for repeat in range(n_repeats):
            for strategy in ordered:
                for task_id in task_ids:
                    result = run_one(
                        task_id, strategy, repeat,
                        desktop_backend=self.desktop_backend,
                        dom_backend=self.dom_backend,
                        model_client=self.model_client,
                        config=self.config,
                        base_dir=self.base_dir,
                        run_id=self.run_id,
                        site_state_url=self.site_state_url,
                    )
                    for action in result["actions"]:
                        self.actions.append({**action, "task_id": task_id,
                                             "strategy": strategy, "repeat": repeat})
                    for receipt in result["receipts"]:
                        self.metrics.add_receipt({**receipt, "task_id": task_id,
                                                  "strategy": strategy, "repeat": repeat})
                    self.metrics.add_task(result)
                    self.task_rows.append({
                        "run_id": self.run_id,
                        "task_id": task_id,
                        "app": result["app"],
                        "strategy": strategy,
                        "repeat": repeat,
                        "success": result["success"],
                        "timed_out": result["timed_out"],
                        "failure_type": result["failure_type"],
                        "completion_ns": result["completion_ns"],
                        "failure_to_stop_ns": result["failure_to_stop_ns"],
                        "model_calls": result["model_calls"],
                        "image_bytes": result["image_bytes"],
                        "approval_wait_inclusive_ns": result["approval_wait_inclusive_ns"],
                        "approval_wait_exclusive_ns": result["approval_wait_exclusive_ns"],
                    })

        aggregate = self.metrics.summary()
        summary = {
            "run_id": self.run_id,
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "config": self.config,
            "n_tasks": len(self.task_rows),
            "strategy_order": ordered,
            **aggregate,
        }
        manifest = {
            "run_id": self.run_id,
            "created_utc": summary["created_utc"],
            "baseline_commit": self.config.get("baseline_commit", ""),
            "machine": self.config.get("machine", ""),
            "dpi": self.config.get("dpi", 96),
            "app_versions": self.config.get("app_versions", {}),
            "text_model": self.config.get("text_model", TEXT_MODEL),
            "vision_model": self.config.get("vision_model", VISION_MODEL),
            "sampling": self.config.get("sampling", {}),
            "prompt_template": self.config.get("prompt_template", _PROMPT_TEMPLATE),
            "prompt_template_hash": self.config.get("prompt_template_hash", ""),
            "budgets": self.config.get("budgets", {}),
            "max_model_calls": self.config.get("max_model_calls", DEFAULT_MAX_MODEL_CALLS),
            "timeout_s": self.config.get("timeout_s", DEFAULT_TIMEOUT_S),
            "seed": self.seed,
            "strategy_order": ordered,
            "repeats": n_repeats,
            "results_dir": str(self.results_dir),
            "site_state_url": self.site_state_url or "",
        }
        metrics.write_manifest(self.results_dir / "manifest.json", manifest)
        metrics.write_jsonl(self.results_dir / "actions.jsonl", self.actions)
        metrics.write_tasks_csv(self.results_dir / "tasks.csv", self.task_rows)
        (self.results_dir / "summary.md").write_text(
            summary_markdown(summary, self.config), encoding="utf-8", newline="\n")
        return summary


def run_experiment(**kwargs: Any) -> dict[str, Any]:
    """Convenience wrapper around ``Runner(...).run(...)``."""
    run_kwargs = {k: kwargs.pop(k) for k in ("tasks", "strategies", "repeats", "seed")
                  if k in kwargs}
    return Runner(**kwargs).run(**run_kwargs)
