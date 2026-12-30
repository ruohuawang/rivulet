"""Headless contract, metrics, fixture, oracle and runner tests for Round 01."""
from __future__ import annotations

import json
import time
import urllib.request
from pathlib import Path

import pytest

from experiments.hybrid_cua import metrics, oracle, runner
from experiments.hybrid_cua.contracts import Action, Observation, Receipt, TimingAccumulator
from experiments.hybrid_cua.fixtures import setup

REAL_INPUT = "MyPrivatePassword_42_and_TypedMemo"
API_KEY = "sk-" + "A" * 32
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"FAKEJPEGPAYLOAD" * 8


def _dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=True, sort_keys=True)


def test_contract_fields_match_frozen_contract():
    assert set(Observation.__dataclass_fields__) == {
        "run_id", "session_id", "window", "revision", "timestamp_ns", "monotonic_ns",
        "mode", "dom_candidates", "uia_candidates", "image", "image_width",
        "image_height", "phys_width", "phys_height", "crop", "uia_available",
        "uia_complete", "ambiguous", "token", "timings_ns",
    }
    assert set(Action.__dataclass_fields__) == {
        "action_id", "run_id", "session_id", "action", "target", "route",
        "args", "precondition", "postcondition", "created_ns",
    }
    assert set(Receipt.__dataclass_fields__) == {
        "action_id", "run_id", "session_id", "revision", "route", "route_reason",
        "dispatch_status", "verification", "unknown", "timings_ns", "image_bytes",
        "model_calls", "tokens", "result", "error_code",
    }


def test_to_log_dict_strictly_redacts_text_screenshots_and_credentials():
    obs = Observation(
        run_id="run-1", session_id="sess-1",
        window={"hwnd": 10, "pid": 2, "title": REAL_INPUT, "dpi": 96},
        revision=3, mode="region",
        dom_candidates=[{"id": "d1", "selector": "#note", "role": "textbox",
                         "name": REAL_INPUT, "value": REAL_INPUT, "sensitive": False}],
        uia_candidates=[{"id": "u1", "name": API_KEY, "is_password": True}],
        image=JPEG_BYTES, image_width=320, image_height=180,
        phys_width=640, phys_height=360,
        crop={"left": 0, "top": 0, "width": 320, "height": 180, "scale_x": 0.5,
              "scale_y": 0.5, "orig_width": 640, "orig_height": 360},
        token="obs1." + API_KEY, timings_ns={"capture": 10, "encode": 5},
    )
    logged = _dump(obs.to_log_dict())
    assert REAL_INPUT not in logged and API_KEY not in logged
    assert "FAKEJPEGPAYLOAD" not in logged and "base64" not in logged
    assert obs.to_log_dict()["image"] is None
    assert obs.to_log_dict()["image_bytes"] == len(JPEG_BYTES)
    assert obs.to_log_dict()["image_sha256"]

    action = Action(
        action_id="a1", run_id="run-1", session_id="sess-1", action="set_value",
        target={"kind": "dom", "selector": "#note", "name": REAL_INPUT},
        route="dom", args={"text": REAL_INPUT, "Authorization": "Bearer " + API_KEY},
        precondition={"token": "obs1." + API_KEY},
        postcondition={"value": REAL_INPUT}, created_ns=123,
    )
    logged_action = _dump(action.to_log_dict())
    assert REAL_INPUT not in logged_action and API_KEY not in logged_action
    assert action.to_log_dict()["args"]["text"]["len"] == len(REAL_INPUT)

    receipt = Receipt(
        action_id="a1", run_id="run-1", session_id="sess-1", revision=3,
        route="dom", route_reason="DOM_UNIQUE", dispatch_status="VERIFIED",
        verification={"value": REAL_INPUT, "error": "password=" + API_KEY},
        timings_ns={"total": 100}, image_bytes=0, model_calls=1,
        tokens={"prompt_tokens": 12, "completion_tokens": 3}, result="OK",
    )
    logged_receipt = _dump(receipt.to_log_dict())
    assert REAL_INPUT not in logged_receipt and API_KEY not in logged_receipt
    assert receipt.to_log_dict()["tokens"] == {"prompt_tokens": 12, "completion_tokens": 3}


def test_timing_accumulator_uses_monotonic_ns():
    acc = TimingAccumulator()
    acc.start("capture")
    t0 = time.monotonic_ns()
    acc.stop("capture")
    assert acc.timings_ns["capture"] >= 0 and acc.timings_ns["capture"] <= time.monotonic_ns() - t0 + 10_000_000
    with acc.measure("dispatch"):
        time.sleep(0.001)
    assert acc.timings_ns["dispatch"] >= 1_000_000
    assert set(acc.snapshot()) >= set(runner.TIMING_KEYS if hasattr(runner, "TIMING_KEYS") else
                                      ("total", "capture", "dispatch", "approval"))
    assert acc.stop("never_started") == 0


def test_metrics_redact_and_writers_never_leak_text(tmp_path):
    marker = metrics.redact(REAL_INPUT)
    assert REAL_INPUT not in marker and "sha256=" in marker and f"len={len(REAL_INPUT)}" in marker
    assert API_KEY not in metrics.redact("Authorization: Bearer " + API_KEY,
                                         secrets=[API_KEY])

    records = [{"task_id": "T1", "goal": REAL_INPUT, "secret": API_KEY,
                "screenshot": JPEG_BYTES, "dispatch_status": "VERIFIED"}]
    jsonl = metrics.write_jsonl(tmp_path / "actions.jsonl", records)
    manifest = metrics.write_manifest(tmp_path / "manifest.json", {"note": REAL_INPUT, "key": API_KEY})
    csv_file = metrics.write_tasks_csv(tmp_path / "tasks.csv", records + [{"task_id": "T2", "note": REAL_INPUT}])
    combined = jsonl.read_text() + manifest.read_text() + csv_file.read_text()
    assert REAL_INPUT not in combined and API_KEY not in combined
    assert "FAKEJPEGPAYLOAD" not in combined
    assert '"task_id": "T1"' in manifest.read_text() or '"task_id": "T1"' in jsonl.read_text()


def test_percentile_and_clustered_paired_bootstrap_ci():
    assert metrics.p50([1, 2, 3, 4]) == 2.5
    assert metrics.p95(list(range(1, 101))) == pytest.approx(95.05)
    assert metrics.percentile([], 50) == 0.0
    pairs = [
        {"task_id": "T1", "a": 10.0, "b": 8.0},
        {"task_id": "T1", "a": 12.0, "b": 9.0},
        {"task_id": "T2", "a": 4.0, "b": 5.0},
        {"task_id": "T3", "a": 7.0, "b": 6.0},
    ]
    first = metrics.paired_bootstrap_ci(pairs, seed=7)
    second = metrics.paired_bootstrap_ci(pairs, seed=7)
    assert first == second
    assert first["resamples"] >= 2000
    assert first["n_clusters"] == 3 and first["n_pairs"] == 4
    assert first["ci_low"] <= first["mean_diff"] <= first["ci_high"]


def test_task_metrics_aggregation_and_stratification():
    agg = metrics.TaskMetrics(name="all")
    agg.add_task({"task_id": "T1", "app": "browser", "success": True,
                  "completion_ns": 1_000_000_000, "failure_to_stop_ns": 0,
                  "model_calls": 2, "image_bytes": 100, "timed_out": False,
                  "timings_ns": {"total": 1_000_000_000, "approval": 100_000_000}})
    agg.add_task({"task_id": "T2", "app": "notepad", "success": False,
                  "completion_ns": 3_000_000_000, "failure_to_stop_ns": 500_000_000,
                  "model_calls": 1, "image_bytes": 0, "timed_out": True,
                  "failure_type": "TIMEOUT",
                  "timings_ns": {"total": 3_000_000_000, "approval": 0}})
    agg.add_receipt({"task_id": "T1", "dispatch_status": "VERIFIED", "error_code": "",
                     "timings_ns": {"total": 900_000_000, "approval": 100_000_000},
                     "tokens": {"prompt_tokens": 30, "completion_tokens": 5}})
    agg.add_receipt({"task_id": "T2", "dispatch_status": "NOT_EXECUTED",
                     "error_code": "TIMEOUT", "timings_ns": {"total": 100_000_000},
                     "tokens": {"prompt_tokens": 10, "completion_tokens": 2}})
    summary = agg.summary()
    assert summary["task_success_rate"] == 0.5
    assert summary["action_accuracy"] == 0.5
    assert summary["undispatched_ratio"] == 0.5
    assert summary["timeout_ratio"] == 0.5
    assert summary["completion_time_ns"]["p50"] == 2_000_000_000
    assert summary["failure_to_stop_ns"]["p50"] == 500_000_000
    assert summary["model_calls"]["total"] == 3
    assert summary["image_bytes"]["total"] == 100
    assert summary["tokens"]["prompt_tokens"] == 40
    assert summary["approval_wait_inclusive_ns"]["p50"] == 2_000_000_000
    assert summary["approval_wait_exclusive_ns"]["p50"] == 1_950_000_000
    assert summary["failure_type_breakdown"]["TIMEOUT"] >= 2
    assert set(summary["stratified_by_app"]) == {"browser", "notepad"}
    assert summary["stratified_by_app"]["browser"]["task_success_rate"] == 1.0
    assert summary["stratified_by_app"]["notepad"]["task_success_rate"] == 0.0


def test_fixtures_deterministic_reset_and_expected_state(tmp_path):
    tasks = setup.load_tasks()
    assert len(tasks) == 8
    assert {t["app"] for t in tasks} == {"browser", "notepad", "explorer", "cross_app"}
    for task in tasks:
        assert set(task) >= {"task_id", "app", "goal", "layout_variant", "oracle_key",
                             "required_steps", "min_postcondition", "supports_background", "needs_vision"}
        assert task["layout_variant"] in (0, 1)
    first = setup.reset_task("R05_NOTEPAD_WRITE", tmp_path)
    second = setup.reset_task("R05_NOTEPAD_WRITE", tmp_path)
    assert first["files"] == second["files"]
    assert first["site_state"] == second["site_state"]
    expected = setup.expected_state("R05_NOTEPAD_WRITE", tmp_path)
    entry = expected["files"]["notes/RIVULET_SYNTHETIC_NOTE.txt"]
    assert entry["content"] == "RIVULET_SYNTHETIC_NOTE_BODY_V1\n"
    assert len(entry["sha256"]) == 64
    assert "notes/RIVULET_SYNTHETIC_NOTE.txt" in expected["paths"]


def test_local_site_server_state_and_download(tmp_path):
    setup.reset_task("R01_BROWSER_FORM", tmp_path)
    with setup.serve_site(tmp_path, port=0) as server:
        assert server.url.startswith("http://127.0.0.1:")
        with urllib.request.urlopen(server.url + "/index.html") as response:
            html = response.read().decode("utf-8")
        assert "canvas-control" in html and "apply-button" in html and "item-list" in html
        with urllib.request.urlopen(server.url + "/download.html") as response:
            assert "download.txt" in response.read().decode("utf-8")
        with urllib.request.urlopen(server.url + "/download.txt") as response:
            assert response.headers.get("Content-Disposition")
            assert "RIVULET_SYNTHETIC_DOWNLOAD_CONTENT_V1" in response.read().decode("utf-8")
        body = json.dumps({"form_note": "RIVULET_SYNTHETIC_NOTE_BODY_V1",
                           "form_submitted": True}).encode("utf-8")
        request = urllib.request.Request(server.url + "/update", data=body,
                                         headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request) as response:
            state = json.loads(response.read().decode("utf-8"))
        assert state["form_submitted"] is True
        with urllib.request.urlopen(server.state_url) as response:
            assert json.loads(response.read().decode("utf-8"))["form_note"] == "RIVULET_SYNTHETIC_NOTE_BODY_V1"
        assert setup.expected_state("R01_BROWSER_FORM", tmp_path)["site_state"]["form_submitted"] is True


def test_independent_oracle_reads_files_and_site_state(tmp_path):
    setup.reset_task("R05_NOTEPAD_WRITE", tmp_path)
    assert oracle.check("R05_NOTEPAD_WRITE", tmp_path)["success"] is False
    expected = setup.expected_state("R05_NOTEPAD_WRITE", tmp_path)
    for rel, spec in expected["files"].items():
        path = setup.task_dir("R05_NOTEPAD_WRITE", tmp_path) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(spec["content"].encode("utf-8"))
    verdict = oracle.check("R05_NOTEPAD_WRITE", tmp_path)
    assert verdict["success"] is True and verdict["details"]["failed_checks"] == []

    setup.reset_task("R01_BROWSER_FORM", tmp_path)
    with setup.serve_site(tmp_path, port=0) as server:
        assert oracle.check("R01_BROWSER_FORM", tmp_path,
                            site_state_url=server.state_url)["success"] is False
        body = json.dumps({"form_note": "RIVULET_SYNTHETIC_NOTE_BODY_V1",
                           "form_submitted": True}).encode("utf-8")
        request = urllib.request.Request(server.url + "/update", data=body,
                                         headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(request).read()
        assert oracle.check("R01_BROWSER_FORM", tmp_path,
                            site_state_url=server.state_url)["success"] is True
    assert oracle.Oracle().check("R05_NOTEPAD_WRITE", tmp_path)["success"] is True


def test_config_and_model_client_recording(tmp_path):
    cfg = runner.load_config()
    assert cfg["baseline_commit"] == "b60984e536f97b7e635e7ef4e50a67554bb2a61f"
    assert cfg["max_model_calls"] == 40 and cfg["timeout_s"] == 180
    assert cfg["text_model"] == "qwen-plus" and cfg["vision_model"] == "qwen3-vl-plus"
    cfg_path = tmp_path / "config.json"
    cfg["api_key"] = API_KEY
    cfg["max_model_calls"] = 12
    runner.save_config(cfg, cfg_path)
    written = cfg_path.read_text()
    assert API_KEY not in written
    loaded = runner.load_config(cfg_path)
    assert loaded["frozen"] is True and loaded["max_model_calls"] == 12

    seen = {}

    def transport(url, headers, body):
        seen.update(url=url, auth=headers["Authorization"], model=body["model"])
        return {"choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 4}}

    client = runner.build_model_client(cfg, api_key=API_KEY, transport=transport)
    out = client.complete([{"role": "user", "content": "hello"}], vision=True)
    assert seen["url"] == runner.API_BASE and seen["model"] == "qwen3-vl-plus"
    assert out["usage"] == {"prompt_tokens": 11, "completion_tokens": 4}
    assert set(out["timings_ns"]) == {"model_request", "model_response"}
    assert API_KEY not in _dump(client.to_log_dict())

    def failing(_url, _headers, _body):
        raise RuntimeError("bad key " + API_KEY)

    client2 = runner.build_model_client(cfg, api_key=API_KEY, transport=failing)
    with pytest.raises(RuntimeError) as exc:
        client2.complete([])
    assert API_KEY not in str(exc.value)


def test_strategy_order_deterministic():
    first = runner.strategy_order(seed=123)
    second = runner.strategy_order(seed=123)
    assert first == second and sorted(first) == ["A", "H", "S", "V"]


class _StateApplyingBackend:
    def __init__(self, base_dir):
        self.base_dir = base_dir

    def dispatch(self, action, observation=None):
        expected = setup.expected_state("R05_NOTEPAD_WRITE", self.base_dir)
        for rel, spec in expected["files"].items():
            path = setup.task_dir("R05_NOTEPAD_WRITE", self.base_dir) / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(spec["content"].encode("utf-8"))
        return {"dispatch_status": "VERIFIED", "result": "OK", "route": "dom",
                "timings_ns": {"dispatch": 1000, "approval": 500}}


def test_run_one_success_and_budget_enforcement(tmp_path):
    backend = _StateApplyingBackend(tmp_path)
    ok = runner.run_one("R05_NOTEPAD_WRITE", "H", 0, desktop_backend=backend,
                        base_dir=tmp_path, run_id="r-unit")
    assert ok["success"] is True
    assert ok["timed_out"] is False
    assert ok["model_calls"] == 1
    assert ok["oracle_details"]["failed_checks"] == []
    assert ok["approval_wait_exclusive_ns"] <= ok["approval_wait_inclusive_ns"]
    assert REAL_INPUT not in _dump(ok)

    limited = runner.load_config()
    limited["max_model_calls"] = 0
    limited["timeout_s"] = 180
    stopped = runner.run_one("R01_BROWSER_FORM", "S", 0, config=limited,
                             base_dir=tmp_path, run_id="r-unit")
    assert stopped["success"] is False
    assert stopped["failure_type"] == "MODEL_BUDGET_EXCEEDED"
    assert stopped["model_calls"] == 0
    assert stopped["receipts"][0]["dispatch_status"] == "NOT_EXECUTED"

    timeout_cfg = runner.load_config()
    timeout_cfg["timeout_s"] = 0
    timed_out = runner.run_one("R01_BROWSER_FORM", "S", 0, config=timeout_cfg,
                               base_dir=tmp_path, run_id="r-unit")
    assert timed_out["timed_out"] is True and timed_out["failure_type"] == "TIMEOUT"


def test_runner_writes_all_artifacts_without_leaking_text(tmp_path):
    output_dir = tmp_path / "results"
    summary = runner.run_experiment(
        tasks=["R01_BROWSER_FORM", "R05_NOTEPAD_WRITE"],
        strategies=["H", "S"], repeats=1, seed=99,
        base_dir=tmp_path / "base", output_dir=output_dir, run_id="r-artifacts",
    )
    run_dir = output_dir / "r-artifacts"
    for name in ("manifest.json", "actions.jsonl", "tasks.csv", "summary.md"):
        assert (run_dir / name).is_file()
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["baseline_commit"] == "b60984e536f97b7e635e7ef4e50a67554bb2a61f"
    assert manifest["max_model_calls"] == 40 and manifest["seed"] == 99
    assert manifest["strategy_order"] == runner.strategy_order(["H", "S"], seed=99)
    assert summary["n_tasks"] == 4
    assert len((run_dir / "actions.jsonl").read_text().splitlines()) == 4
    combined = "\n".join(p.read_text(encoding="utf-8") for p in run_dir.iterdir() if p.is_file())
    assert REAL_INPUT not in combined and API_KEY not in combined
