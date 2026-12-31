"""Redaction, JSONL/CSV/manifest writers, statistics and TaskMetrics aggregation.

No real input text, credentials, screenshots, or base64 image bytes are ever
written to an output file. Free text is replaced by a sha256/length marker.
"""
from __future__ import annotations

import csv
import hashlib
import json
import random
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "STRUCTURAL_KEYS", "redact", "hash_marker", "write_jsonl", "write_tasks_csv",
    "write_manifest", "percentile", "p50", "p95", "paired_bootstrap_ci",
    "TaskMetrics",
]

STRUCTURAL_KEYS: frozenset[str] = frozenset((
    "run_id", "session_id", "action_id", "task_id", "app", "strategy",
    "repeat", "mode", "route", "route_reason", "dispatch_status", "result",
    "error_code", "failure_type", "status", "code", "kind", "role",
    "oracle_key", "revision", "success", "timed_out", "unknown",
    "uia_available", "uia_complete", "ambiguous", "frozen", "seed",
    "p50", "p95", "ci_low", "ci_high", "mean_diff", "metric", "name",
    "baseline_commit", "machine", "dpi", "api_base", "text_model",
    "vision_model", "prompt_template", "prompt_template_hash",
    "created_utc", "results_dir", "site_state_url", "app_versions",
    "sampling", "budgets", "config", "repeat", "total", "failed_checks",
    "experiment", "strategies", "strategy_order", "repeats", "site_host", "site_port",
    "api_key_present", "source", "resamples", "n_clusters", "n_pairs",
    "n_tasks", "n_receipts", "model_calls", "image_bytes", "tokens",
    "route_backend", "route_reason", "grounded_selector", "chosen_selector",
    "css_point", "receipt", "planner", "persistent_helper",
))

_SECRET_RE = re.compile(
    r"(?i)(?:api[_-]?key|token|secret|password|passwd|authorization|bearer)"
    r"\s*[:=]\s*\S+"
    r"|(?:sk-[A-Za-z0-9_\-]{8,})"
    r"|(?:Bearer\s+[A-Za-z0-9._\-]+)"
    r"|(?:://[^:/@\s]+:[^@/\s]+@)"
)


def hash_marker(text: str) -> str:
    """Deterministic marker containing only a sha256 digest and the text length."""
    raw = str(text)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return f"[REDACTED sha256={digest} len={len(raw)}]"


def _strip_secrets(text: str, secrets: Sequence[str] | None = None) -> str:
    out = _SECRET_RE.sub("[REDACTED]", str(text))
    for secret in secrets or ():
        if secret and str(secret) in out:
            out = out.replace(str(secret), "[REDACTED]")
    return out


def redact(value: Any, *, secrets: Sequence[str] | None = None,
           _key: str | None = None) -> Any:
    """Strip secrets and real input values recursively.

    Structural keys (ids, app, strategy, machine codes) keep their safe values
    with secrets removed; every other text value becomes a sha256/length marker.
    A bare string returns a marker string.
    """
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, bytes):
        digest = hashlib.sha256(value).hexdigest()
        return {"bytes": len(value), "sha256": digest}
    if isinstance(value, str):
        if _key in STRUCTURAL_KEYS:
            return _strip_secrets(value, secrets)
        return hash_marker(value)
    if isinstance(value, Mapping):
        return {str(k): redact(v, secrets=secrets, _key=str(k))
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(item, secrets=secrets, _key=_key) for item in value]
    return hash_marker(repr(value))


def _json_default(value: Any) -> Any:
    return redact(value)


def write_jsonl(path: str | Path, records: Iterable[Any]) -> Path:
    """Write redacted JSON lines; never emit raw text, credentials or bytes."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="\n") as handle:
        for record in records:
            if hasattr(record, "to_log_dict"):
                item = record.to_log_dict()
            else:
                item = redact(record)
            handle.write(json.dumps(item, ensure_ascii=True, sort_keys=True,
                                    default=_json_default) + "\n")
    return target


def write_tasks_csv(path: str | Path, rows: Sequence[Mapping[str, Any]]) -> Path:
    """Write a redacted tasks CSV with stable column ordering."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    safe_rows = [dict(redact(dict(row))) for row in rows]
    fieldnames: list[str] = []
    for row in safe_rows:
        for key in row:
            if key not in fieldnames:
                fieldnames.append(key)
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        for row in safe_rows:
            writer.writerow({k: "" if row.get(k) is None else row.get(k) for k in fieldnames})
    return target


def write_manifest(path: str | Path, data: Mapping[str, Any]) -> Path:
    """Write a redacted manifest JSON document."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(redact(dict(data)), handle, ensure_ascii=True, indent=2,
                  sort_keys=True, default=_json_default)
        handle.write("\n")
    return target


def percentile(values: Sequence[float], p: float) -> float:
    """Linear-interpolation percentile with ``p`` expressed in 0..100."""
    data = sorted(float(v) for v in values)
    if not data:
        return 0.0
    if not 0 <= p <= 100:
        raise ValueError("percentile p must be in 0..100")
    if len(data) == 1:
        return data[0]
    rank = (len(data) - 1) * (p / 100.0)
    low = int(rank)
    high = min(low + 1, len(data) - 1)
    return data[low] + (data[high] - data[low]) * (rank - low)


def p50(values: Sequence[float]) -> float:
    return percentile(values, 50.0)


def p95(values: Sequence[float]) -> float:
    return percentile(values, 95.0)


def _extract_pair(item: Any, index: int) -> tuple[str, float, float]:
    if isinstance(item, Mapping):
        task_id = str(item.get("task_id") or f"pair_{index}")
        for ka, kb in (("a", "b"), ("value_a", "value_b"),
                       ("strategy_a", "strategy_b"), ("baseline", "candidate")):
            if ka in item and kb in item:
                return task_id, float(item[ka]), float(item[kb])
        raise ValueError("pair mapping must include task_id and two values")
    if isinstance(item, (list, tuple)) and len(item) == 3:
        return str(item[0]), float(item[1]), float(item[2])
    raise ValueError("pairs must be mappings with task_id or (task_id, a, b) tuples")


def paired_bootstrap_ci(
    pairs: Sequence[Any],
    *,
    n_resamples: int = 2000,
    seed: int = 20261230,
    statistic: Any = None,
) -> dict[str, Any]:
    """Cluster bootstrap CI for paired differences, resampling by task_id.

    At least 2000 resamples are used; ``seed`` makes the result deterministic.
    """
    clusters: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for index, item in enumerate(pairs):
        task_id, a, b = _extract_pair(item, index)
        clusters[task_id].append((a, b))
    if not clusters:
        return {"mean_diff": 0.0, "ci_low": 0.0, "ci_high": 0.0,
                "n_clusters": 0, "n_pairs": 0,
                "resamples": max(2000, int(n_resamples)), "seed": int(seed)}
    keys = sorted(clusters)
    differences = [a - b for a, b in
                   (pair for key in keys for pair in clusters[key])]
    agg = statistic or (lambda xs: sum(xs) / len(xs))
    observed = float(agg(differences))
    resamples = max(2000, int(n_resamples))
    rng = random.Random(int(seed))
    draws: list[float] = []
    for _ in range(resamples):
        sample: list[float] = []
        for _ in range(len(keys)):
            key = keys[rng.randrange(len(keys))]
            sample.extend(a - b for a, b in clusters[key])
        draws.append(float(agg(sample)))
    draws.sort()
    return {
        "mean_diff": observed,
        "ci_low": percentile(draws, 2.5),
        "ci_high": percentile(draws, 97.5),
        "n_clusters": len(keys),
        "n_pairs": len(differences),
        "resamples": resamples,
        "seed": int(seed),
    }


def _to_log(record: Any) -> dict[str, Any]:
    if hasattr(record, "to_log_dict"):
        return dict(record.to_log_dict())
    return dict(redact(dict(record)))


def _timings(record: Mapping[str, Any]) -> dict[str, int]:
    raw = record.get("timings_ns") or {}
    return {str(k): int(v) for k, v in raw.items() if isinstance(v, (int, float))}


def _rate(numerator: int, denominator: int) -> float:
    return float(numerator) / denominator if denominator else 0.0


@dataclass
class TaskMetrics:
    """Aggregate task and receipt records into a redacted experiment summary."""

    name: str = "all"
    tasks: list[dict[str, Any]] = field(default_factory=list)
    receipts: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_records(cls, tasks: Iterable[Any], receipts: Iterable[Any] = (),
                     *, name: str = "all") -> "TaskMetrics":
        return cls(name=name, tasks=[_to_log(t) for t in tasks],
                   receipts=[_to_log(r) for r in receipts])

    def add_task(self, record: Any) -> None:
        self.tasks.append(_to_log(record))

    def add_receipt(self, receipt: Any) -> None:
        self.receipts.append(_to_log(receipt))

    def _summary(self, *, stratify: bool = True) -> dict[str, Any]:
        tasks = self.tasks
        receipts = self.receipts
        n_tasks = len(tasks)
        n_receipts = len(receipts)

        # Receipt counts may be embedded on task rows when no flat list is given.
        embedded = [r for t in tasks for r in (t.get("receipts") or [])]
        all_receipts = receipts + ([_to_log(r) for r in embedded] if not receipts else [])
        n_all = len(all_receipts)

        success = sum(1 for t in tasks if bool(t.get("success")))
        verified = sum(1 for r in all_receipts if r.get("dispatch_status") == "VERIFIED")
        not_executed = sum(1 for r in all_receipts if r.get("dispatch_status") == "NOT_EXECUTED")
        unknown = sum(1 for r in all_receipts if r.get("dispatch_status") == "UNKNOWN")

        completion: list[int] = []
        failure_to_stop: list[int] = []
        inclusive: list[int] = []
        exclusive: list[int] = []
        for task in tasks:
            own = _timings(task)
            total = int(task.get("completion_ns") or 0)
            if total <= 0:
                total = int(own.get("total") or 0)
            if total <= 0:
                total = sum(int(_timings(r).get("total") or 0) for r in all_receipts)
            completion.append(total)
            fts = int(task.get("failure_to_stop_ns") or 0)
            if fts > 0:
                failure_to_stop.append(fts)
            wait_inclusive = int(own.get("total") or total)
            approval = int(own.get("approval") or 0)
            inclusive.append(wait_inclusive)
            exclusive.append(max(0, wait_inclusive - approval))

        # Receipt `model_calls` and `tokens` are cumulative snapshots of the
        # owning task's model client at the time of that receipt. Summing them
        # across receipts double-counts; task rows are authoritative.
        model_calls = sum(int(t.get("model_calls") or 0) for t in tasks)
        if not tasks:
            model_calls = max((int(r.get("model_calls") or 0) for r in all_receipts),
                              default=0)
        image_bytes_task = sum(int(t.get("image_bytes") or 0) for t in tasks)
        image_bytes_receipt = sum(int(r.get("image_bytes") or 0) for r in all_receipts)
        image_bytes = max(image_bytes_task, image_bytes_receipt)

        tokens = Counter()
        for task in tasks:
            for key, value in (task.get("tokens") or {}).items():
                if isinstance(value, (int, float)):
                    tokens[str(key)] += int(value)
        if not tasks:
            for receipt in all_receipts:
                for key, value in (receipt.get("tokens") or {}).items():
                    if isinstance(value, (int, float)):
                        tokens[str(key)] += int(value)

        timeouts = sum(1 for t in tasks if t.get("timed_out")
                       or t.get("failure_type") == "TIMEOUT")
        failures: Counter[str] = Counter()
        for task in tasks:
            if not task.get("success"):
                ftype = task.get("failure_type") or task.get("error_code") or "UNSPECIFIED"
                failures[str(ftype)] += 1
        for receipt in all_receipts:
            if receipt.get("dispatch_status") in ("FAILED", "UNKNOWN", "NOT_EXECUTED"):
                ftype = receipt.get("error_code") or receipt.get("dispatch_status")
                failures[str(ftype)] += 1

        result: dict[str, Any] = {
            "name": self.name,
            "n_tasks": n_tasks,
            "n_receipts": n_all,
            "task_success_rate": _rate(success, n_tasks),
            "action_accuracy": _rate(verified, n_all),
            "undispatched_ratio": _rate(not_executed, n_all),
            "unknown_ratio": _rate(unknown, n_all),
            "completion_time_ns": {"p50": p50(completion), "p95": p95(completion)},
            "completion_time_s": {"p50": p50(completion) / 1e9,
                                  "p95": p95(completion) / 1e9},
            "failure_to_stop_ns": {"p50": p50(failure_to_stop),
                                   "p95": p95(failure_to_stop)},
            "model_calls": {"total": model_calls,
                            "mean_per_task": _rate(model_calls, n_tasks)},
            "image_bytes": {"total": image_bytes,
                            "mean_per_task": _rate(image_bytes, n_tasks)},
            "tokens": {"prompt_tokens": tokens.get("prompt_tokens", 0),
                       "completion_tokens": tokens.get("completion_tokens", 0)},
            "approval_wait_inclusive_ns": {"p50": p50(inclusive), "p95": p95(inclusive)},
            "approval_wait_exclusive_ns": {"p50": p50(exclusive), "p95": p95(exclusive)},
            "timeout_ratio": _rate(timeouts, n_tasks),
            "failure_type_breakdown": dict(sorted(failures.items())),
        }
        if stratify:
            by_app: dict[str, list[dict[str, Any]]] = defaultdict(list)
            id_to_app: dict[str, str] = {}
            for task in tasks:
                app = str(task.get("app") or "unknown")
                by_app[app].append(task)
                id_to_app[str(task.get("task_id"))] = app
            result["stratified_by_app"] = {
                app: TaskMetrics(name=app, tasks=rows,
                                 receipts=[r for r in receipts
                                           if id_to_app.get(str(r.get("task_id"))) == app])
                ._summary(stratify=False)
                for app, rows in sorted(by_app.items())
            }
        return redact(result)

    def summary(self) -> dict[str, Any]:
        return self._summary(stratify=True)

    def to_dict(self) -> dict[str, Any]:
        return self.summary()
