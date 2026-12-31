"""Rivulet 1.5.2 audit follow-up tests: metrics accounting, preflight, recomputation."""
from __future__ import annotations

import io
import json
from pathlib import Path

from experiments.hybrid_cua import metrics, preflight, recompute_metrics

ROOT = Path(__file__).resolve().parents[1]


def test_task_metrics_does_not_double_count_cumulative_receipt_snapshots():
    tasks = [{"task_id": "R01", "success": True, "model_calls": 2,
              "image_bytes": 100, "tokens": {"prompt_tokens": 30, "completion_tokens": 4}},
             {"task_id": "R02", "success": True, "model_calls": 3,
              "image_bytes": 200, "tokens": {"prompt_tokens": 50, "completion_tokens": 6}}]
    receipts = [
        {"task_id": "R01", "dispatch_status": "VERIFIED", "model_calls": 1,
         "image_bytes": 50, "tokens": {"prompt_tokens": 10, "completion_tokens": 1}},
        {"task_id": "R01", "dispatch_status": "VERIFIED", "model_calls": 2,
         "image_bytes": 50, "tokens": {"prompt_tokens": 30, "completion_tokens": 4}},
        {"task_id": "R02", "dispatch_status": "VERIFIED", "model_calls": 3,
         "image_bytes": 200, "tokens": {"prompt_tokens": 50, "completion_tokens": 6}},
    ]
    summary = metrics.TaskMetrics.from_records(tasks, receipts).summary()
    assert summary["model_calls"]["total"] == 5
    assert summary["tokens"] == {"prompt_tokens": 80, "completion_tokens": 10}
    assert summary["image_bytes"]["total"] == 300


def test_recompute_final_raw_samples_reports_correct_denominators_and_ci():
    report = recompute_metrics.recompute(ROOT / "results/local_stack_final")
    assert report["success_overall"] == "21/32"
    by_strategy = report["end_to_end_latency"]["by_strategy"]
    assert by_strategy["A"]["success"] == "7/8"
    assert by_strategy["A"]["supported_success"] == "7/7"
    assert by_strategy["S"]["supported_success"] == "6/6"
    assert by_strategy["H"]["supported_success"] == "7/7"
    fail_counts = by_strategy["V"]["failure_counts_task_level"]
    assert fail_counts["VISUAL_GROUNDING_MISS"] == 5
    assert fail_counts["WRONG_VISUAL_TARGET"] == 1
    assert fail_counts["UNSUPPORTED_BACKGROUND"] == 1
    paired = report["paired_end_to_end_differences"]["A_vs_H"]["all_tasks"]
    assert paired["n_pairs"] == 8
    assert paired["ci_low_s"] < paired["mean_diff_s"] < paired["ci_high_s"]
    stage = report["stage_diagnosis"]
    assert "not end-to-end" in stage["label"]
    assert stage["sum_of_stage_p50_reduction_pct"] == 56.6


def test_preflight_redacts_arrearage_and_classifies_status(monkeypatch):
    import urllib.error

    def failing_transport(url, headers, body):
        raise urllib.error.HTTPError(
            url, 400, "Bad Request", {},
            io.BytesIO(json.dumps({"error": {"type": "Arrearage", "code": "Arrearage",
                                             "message": "overdue-payment"}}).encode()))

    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-TESTKEY-SHOULD-NEVER-APPEAR")
    result = preflight.check_model_budget(probe=True, transport=failing_transport)
    assert result["status"] == "ARREARAGE"
    assert result["error_type"] == "Arrearage"
    assert result["formal_e1_e2_ready"] is False
    assert "TESTKEY" not in json.dumps(result)

    ok = preflight.check_model_budget(probe=True,
                                      transport=lambda url, headers, body:
                                      {"usage": {"prompt_tokens": 3, "completion_tokens": 1}})
    assert ok["status"] == "OK" and ok["formal_e1_e2_ready"] is True
    assert ok["usage"]["completion_tokens"] == 1


def test_preflight_audits_oracle_leakage_and_production_boundary():
    leakage = preflight.audit_oracle_leakage()
    assert leakage["oracle_uses_model_self_report"] is False
    assert leakage["oracle_uses_visual_diff"] is False
    assert any(f["id"] == "LEAK-01" for f in leakage["findings"])
    boundary = preflight.audit_production_boundary()
    assert boundary["production_imports_experiment_package"] == []
    assert boundary["production_router_enabled_by_default"] is False
