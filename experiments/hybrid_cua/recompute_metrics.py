"""Reproducible recomputation of Round 01 metrics from raw experiment records.

All figures are computed from ``details.json`` / ``manifest.json`` (never from
``summary.md`` aggregates). Distinguishes:

* per-run end-to-end wall-clock latency (``completion_ns``) with p50/p95,
* paired differences and cluster bootstrap CIs,
* overlapping/nested per-stage timings (stage diagnosis only, NOT an
  end-to-end p50 and NOT additive).

Usage::

    PYTHONPATH=. C:/Python313/python.exe -m experiments.hybrid_cua.recompute_metrics
"""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from . import metrics

STAGE_KEYS = ("helper_spawn_ipc", "uia_walk", "capture", "encode")
STRATEGIES = ("V", "S", "H", "A")


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _end_to_end_s(row: dict[str, Any]) -> float:
    return float(row.get("completion_ns") or 0) / 1e9


def _latency_block(rows: list[dict[str, Any]]) -> dict[str, Any]:
    vals = [_end_to_end_s(r) for r in rows]
    return {
        "n": len(vals),
        "p50_s": round(metrics.p50(vals), 3),
        "p95_s": round(metrics.p95(vals), 3),
        "mean_s": round(sum(vals) / len(vals), 3) if vals else 0.0,
        "min_s": round(min(vals), 3) if vals else 0.0,
        "max_s": round(max(vals), 3) if vals else 0.0,
        "includes_failures": True,
    }


def _paired_strategy(rows: list[dict[str, Any]], a: str, b: str, *,
                     supported_only: bool = False) -> dict[str, Any]:
    by_key: dict[tuple[str, int, str], dict[str, Any]] = {}
    for r in rows:
        by_key[(r["task_id"], int(r.get("repeat") or 0), r["strategy"])] = r
    pairs: list[dict[str, Any]] = []
    for (task_id, repeat, strat_a), row_a in sorted(by_key.items()):
        if strat_a != a:
            continue
        if supported_only and task_id == "R06_EXPLORER_ORGANIZE":
            continue
        if supported_only and a == "S" and task_id == "R04_CANVAS_CONTROL":
            continue
        row_b = by_key.get((task_id, repeat, b))
        if row_b is None:
            continue
        pairs.append({"task_id": f"{task_id}:r{repeat}",
                      "a": _end_to_end_s(row_a), "b": _end_to_end_s(row_b)})
    if not pairs:
        return {"n_pairs": 0}
    ci = metrics.paired_bootstrap_ci(pairs, seed=20261230)
    return {
        "n_pairs": len(pairs),
        "mean_diff_s": round(ci["mean_diff"], 3),
        "ci_low_s": round(ci["ci_low"], 3),
        "ci_high_s": round(ci["ci_high"], 3),
        "ci_method": "cluster bootstrap of paired differences (2000 resamples, seed 20261230)",
        "sign": "a_slower" if ci["mean_diff"] > 0 else "a_faster",
    }


def _stage_diagnosis(rows: list[dict[str, Any]], manifest: dict[str, Any]) -> dict[str, Any]:
    """Stage timings are nested/overlapping; sum-of-p50 is diagnostic only."""
    stage_blocks: dict[str, Any] = {}
    ablation = manifest.get("helper_ablation") or {}
    for mode, stats in (ablation.get("modes") or {}).items():
        if not isinstance(stats, dict):
            continue
        stage_blocks[mode] = {
            key: {"p50_ms": stats[key]["p50_ms"], "p95_ms": stats[key]["p95_ms"],
                  "n": stats[key]["n"]}
            for key in STAGE_KEYS if key in stats
        }
        # Historical manifests (1.5.1) omit the explicit sum field; derive it
        # from the recorded stage p50s so the descriptive diagnostic is reproducible.
        stage_blocks[mode]["sum_of_stage_p50_ms"] = round(
            sum(stage_blocks[mode].get(key, {}).get("p50_ms", 0.0) for key in STAGE_KEYS), 2)
        if "per_observation_stage_sum" in stats:
            stage_blocks[mode]["per_observation_stage_sum"] = stats["per_observation_stage_sum"]
    paired = ablation.get("paired") or {}
    return {
        "label": "stage diagnosis only: nested/overlapping segments, not end-to-end wall-clock p50",
        "ablation": stage_blocks,
        "paired_bootstrap_ci": paired,
        "sum_of_stage_p50_reduction_pct": (
            round(100.0 * (1.0 - stage_blocks["persistent"]["sum_of_stage_p50_ms"]
                           / stage_blocks["oneshot"]["sum_of_stage_p50_ms"]), 1)
            if all(k in stage_blocks and "sum_of_stage_p50_ms" in stage_blocks[k]
                   for k in ("oneshot", "persistent"))
            and stage_blocks["oneshot"]["sum_of_stage_p50_ms"] else None),
    }


def recompute(results_dir: Path) -> dict[str, Any]:
    details = _load_json(results_dir / "details.json")
    manifest = _load_json(results_dir / "manifest.json")
    with (results_dir / "tasks.csv").open(encoding="utf-8", newline="") as handle:
        csv_rows = list(csv.DictReader(handle))
    assert len(csv_rows) == len(details), "tasks.csv and details.json disagree"

    by_strategy: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_task: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in details:
        by_strategy[row["strategy"]].append(row)
        by_task[row["task_id"]].append(row)

    failures = Counter(str(r.get("failure_type") or "UNSPECIFIED")
                       for r in details if not r.get("success"))
    supported = [r for r in details
                 if r["task_id"] not in ("R06_EXPLORER_ORGANIZE",)
                 and not (r["strategy"] == "S" and r["task_id"] == "R04_CANVAS_CONTROL")]

    report: dict[str, Any] = {
        "source": str(results_dir),
        "manifest_commit": manifest.get("commit"),
        "planner": manifest.get("planner"),
        "n_runs": len(details),
        "success_overall": f"{sum(1 for r in details if r['success'])}/{len(details)}",
        "end_to_end_latency": {
            "all_runs": _latency_block(details),
            "success_only": _latency_block([r for r in details if r["success"]]),
            "by_strategy": {
                s: {"all": _latency_block(by_strategy[s]),
                    "success_only": _latency_block([r for r in by_strategy[s] if r["success"]]),
                    "success": f"{sum(1 for r in by_strategy[s] if r['success'])}/{len(by_strategy[s])}",
                    "supported_success": (f"{sum(1 for r in by_strategy[s] if r['success'])}/"
                                          f"{sum(1 for r in by_strategy[s] if r['task_id'] != 'R06_EXPLORER_ORGANIZE' and not (s == 'S' and r['task_id'] == 'R04_CANVAS_CONTROL'))}"),
                    "image_bytes": sum(int(r.get("image_bytes") or 0) for r in by_strategy[s]),
                    "failure_counts_task_level": dict(Counter(
                        str(r.get("failure_type")) for r in by_strategy[s] if not r["success"])),
                    }
                for s in STRATEGIES if by_strategy[s]
            },
            "by_task": {t: _latency_block(by_task[t]) for t in sorted(by_task)},
        },
        "paired_end_to_end_differences": {
            f"{a}_vs_{b}": {"all_tasks": _paired_strategy(details, a, b),
                            "supported_only": _paired_strategy(details, a, b, supported_only=True)}
            for a, b in (("A", "H"), ("A", "S"), ("S", "H"), ("H", "V"))
        },
        "stage_diagnosis": _stage_diagnosis(details, manifest),
        "failure_counts_task_level": dict(failures),
        "model_calls_from_tasks": sum(int(r.get("model_calls") or 0) for r in details),
        "tokens_from_tasks": {
            key: sum(int((r.get("tokens") or {}).get(key) or 0) for r in details)
            for key in ("prompt_tokens", "completion_tokens")
        },
        "image_bytes_from_tasks": sum(int(r.get("image_bytes") or 0) for r in details),
        "supported_runs": len(supported),
    }
    return report


def render_markdown(report: dict[str, Any]) -> str:
    e2e = report["end_to_end_latency"]
    lines = [
        "# Round 01 metrics recomputation (v1.5.2)",
        "",
        f"Source: `{report['source']}`; planner: `{report['planner']}`; "
        f"manifest commit: `{report['manifest_commit']}`.",
        "All latencies are per-run end-to-end wall-clock `completion_ns / 1e9` from `details.json`.",
        "Failure runs are included unless a block is explicitly marked success-only.",
        "",
        "## End-to-end latency",
        "",
        f"- All runs ({e2e['all_runs']['n']}): p50 {e2e['all_runs']['p50_s']} s, "
        f"p95 {e2e['all_runs']['p95_s']} s; success = {report['success_overall']}",
        f"- Success-only ({e2e['success_only']['n']}): p50 {e2e['success_only']['p50_s']} s, "
        f"p95 {e2e['success_only']['p95_s']} s",
        "",
        "| Strategy | Success (all) | Success (supported) | p50 s | p95 s | Image bytes | Task-level failures |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for s, data in e2e["by_strategy"].items():
        fails = ", ".join(f"{k} x{v}" for k, v in data["failure_counts_task_level"].items()) or "-"
        lines.append(f"| {s} | {data['success']} | {data['supported_success']} | "
                     f"{data['all']['p50_s']} | {data['all']['p95_s']} | "
                     f"{data['image_bytes']} | {fails} |")
    lines += ["", "## Paired end-to-end differences (bootstrap 95% CI)", ""]
    for name, pair in report["paired_end_to_end_differences"].items():
        a = pair["all_tasks"]
        b = pair["supported_only"]
        s = pair["supported_only"]
        lines.append(f"- `{name}` (all tasks, n={a['n_pairs']}): mean Δ "
                     f"{a['mean_diff_s']:+.3f} s, 95% CI [{a['ci_low_s']:+.3f}, {a['ci_high_s']:+.3f}]"
                     f" | supported-only (n={s['n_pairs']}): mean Δ {s['mean_diff_s']:+.3f} s, "
                     f"95% CI [{s['ci_low_s']:+.3f}, {s['ci_high_s']:+.3f}]")
    sd = report["stage_diagnosis"]
    lines += ["", "## Stage diagnosis (NOT end-to-end latency)", "",
              sd["label"], ""]
    for mode, stats in (sd.get("ablation") or {}).items():
        parts = [f"{k}: p50 {v['p50_ms']} ms / p95 {v['p95_ms']} ms"
                 for k, v in stats.items() if isinstance(v, dict) and "p50_ms" in v]
        lines.append(f"- {mode}: " + "; ".join(parts))
    if sd.get("sum_of_stage_p50_reduction_pct") is not None:
        lines.append(f"- Descriptive sum-of-stage-p50 reduction: "
                     f"{sd['sum_of_stage_p50_reduction_pct']}% (no paired CI unless raw rows exist)")
    paired_stage = (sd.get("paired_bootstrap_ci") or {}).get("per_observation_stage_sum_ms")
    if paired_stage:
        lines.append(f"- Paired per-observation stage-sum difference (oneshot − persistent): "
                     f"mean {paired_stage['mean_diff']:.2f} ms, 95% CI "
                     f"[{paired_stage['ci_low']:.2f}, {paired_stage['ci_high']:.2f}] ms "
                     f"(n={paired_stage['n_pairs']} pairs)")
    lines += ["", "## Accounting", "",
              f"- Task-level model calls: {report['model_calls_from_tasks']}",
              f"- Task-level tokens: {report['tokens_from_tasks']}",
              f"- Task-level image bytes: {report['image_bytes_from_tasks']}",
              "- Receipt `model_calls` and `tokens` are cumulative task snapshots and are never summed.",
              ""]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Recompute Round 01 metrics from raw records")
    parser.add_argument("--results-dir", default="results/local_stack_final")
    parser.add_argument("--out", default="results/metrics_recompute_152")
    args = parser.parse_args(argv)
    report = recompute(Path(args.results_dir))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "recomputed.json").write_text(
        json.dumps(report, ensure_ascii=True, indent=2, sort_keys=True) + "\n",
        encoding="utf-8", newline="\n")
    (out / "recomputed.md").write_text(render_markdown(report), encoding="utf-8", newline="\n")
    print(json.dumps({"out": str(out), "success_overall": report["success_overall"],
                      "end_to_end_p50_s": report["end_to_end_latency"]["all_runs"]["p50_s"],
                      "end_to_end_p95_s": report["end_to_end_latency"]["all_runs"]["p95_s"]},
                     ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
