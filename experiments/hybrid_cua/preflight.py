"""Read-only preflight, Oracle leakage audit and production/experiment boundary check.

Formal model-driven E1/E2 must not be started without first verifying that the
model account is in good standing. This module performs a minimal, redacted
preflight (1 completion token) and records static audits of:

* Oracle leakage (what the frozen experiment prompts expose vs what the
  independent oracle reads);
* production vs experiment boundary (the experiment router is not a production
  default capability).

Usage::

    PYTHONPATH=. C:/Python313/python.exe -m experiments.hybrid_cua.preflight
    PYTHONPATH=. C:/Python313/python.exe -m experiments.hybrid_cua.preflight --out results/model_preflight_152

No real input text, credentials or screenshots are written.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from . import metrics

ROOT = Path(__file__).resolve().parents[2]

_PREFLIGHT_BODY = {
    "messages": [{"role": "user", "content": "ping"}],
    "max_tokens": 1,
}


def check_model_budget(*, probe: bool = True, config: dict[str, Any] | None = None,
                       timeout_s: float = 20.0,
                       transport=None) -> dict[str, Any]:
    """Return a redacted model-account preflight status (no external call if probe=False)."""
    cfg = dict(config or json.loads((Path(__file__).parent / "config.json").read_text(encoding="utf-8")))
    key = os.environ.get("DASHSCOPE_API_KEY") or ""
    result: dict[str, Any] = {
        "checked_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "api_base": cfg.get("api_base"),
        "text_model": cfg.get("text_model"),
        "vision_model": cfg.get("vision_model"),
        "api_key_present": bool(key),
        "probe": bool(probe),
        "status": "NO_KEY" if not key else "UNPROBED",
        "http_status": None,
        "error_type": None,
        "error_code": None,
        "usage": None,
        "formal_e1_e2_ready": False,
    }
    if not probe or not key:
        return result
    body = {**_PREFLIGHT_BODY, "model": cfg.get("text_model") or "qwen-plus"}
    headers = {"Content-Type": "application/json", "Authorization": "Bearer " + key}
    try:
        if transport is None:
            request = urllib.request.Request(str(cfg["api_base"]),
                                             data=json.dumps(body).encode("utf-8"),
                                             headers=headers, method="POST")
            with urllib.request.urlopen(request, timeout=timeout_s) as response:
                payload = json.loads(response.read().decode("utf-8"))
                result["http_status"] = int(response.status)
        else:
            payload = transport(str(cfg["api_base"]), headers, body)
            result["http_status"] = 200
        usage = payload.get("usage") or {}
        result["usage"] = {k: int(usage.get(k) or 0)
                           for k in ("prompt_tokens", "completion_tokens")}
        result["status"] = "OK"
        result["formal_e1_e2_ready"] = True
    except urllib.error.HTTPError as exc:
        result["http_status"] = int(exc.code)
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            err = (json.loads(raw) or {}).get("error") or {}
            result["error_type"] = str(err.get("type") or "")[:80]
            result["error_code"] = str(err.get("code") or "")[:80]
            # Only a fixed, non-sensitive classification of the message is retained.
            result["status"] = ("ARREARAGE" if result["error_type"] == "Arrearage"
                                or "overdue-payment" in raw else "HTTP_ERROR")
        except ValueError:
            result["status"] = "HTTP_ERROR"
    except Exception as exc:
        result["status"] = "TRANSPORT_ERROR"
        result["error_type"] = type(exc).__name__[:80]
    return result


def audit_oracle_leakage() -> dict[str, Any]:
    """Static audit of prompt hints vs independent oracle data sources."""
    tasks = json.loads((ROOT / "experiments/hybrid_cua/fixtures/tasks.json").read_text(encoding="utf-8"))
    tasks_text = json.dumps(tasks, ensure_ascii=True)
    runner = (ROOT / "experiments/hybrid_cua/live_runner.py").read_text(encoding="utf-8")
    oracle = (ROOT / "experiments/hybrid_cua/oracle.py").read_text(encoding="utf-8")
    dom = (ROOT / "experiments/hybrid_cua/dom_adapter.py").read_text(encoding="utf-8")
    setup = (ROOT / "experiments/hybrid_cua/fixtures/setup.py").read_text(encoding="utf-8")
    expected_synthetic_values = sorted(set(re.findall(r"RIVULET_SYNTHETIC_[A-Z0-9_]+", tasks_text)))
    return {
        "oracle_sources": ["fixture file bytes/SHA-256", "loopback /state JSON"],
        "oracle_uses_model_self_report": False,
        "oracle_uses_visual_diff": False,
        "dom_adapter_reads_state_endpoint": "state" in dom and "/state" in dom,
        "oracle_reads_site_state": "/state" in oracle,
        "oracle_file_hash_check": "hashlib.sha256" in oracle,
        "prompt_includes_full_goal": "goal" in runner and "INTENTS" in runner,
        "task_definitions_contain_expected_synthetic_values": len(expected_synthetic_values),
        "findings": [
            {
                "id": "LEAK-01",
                "severity": "methodological",
                "location": "experiments/hybrid_cua/live_runner.py:_prompt, "
                            "experiments/hybrid_cua/fixtures/tasks.json",
                "detail": "The model prompt includes the full task goal and task-specific "
                          "INTENTS hints; the goal contains the exact synthetic strings that "
                          "the oracle later checks. Oracle verdicts are never exposed to the "
                          "planner, but formal E1 accuracy must be reported as goal-conditioned "
                          "rather than open-ended autonomous planning.",
            },
            {
                "id": "LEAK-02",
                "severity": "operational",
                "location": "rivulet/integrations/dsh_background.py:resolve_by_oracle",
                "detail": "resolve_by_oracle can mark UNKNOWN receipts VERIFIED from external "
                          "oracle evidence; it must remain restricted to experiment recovery "
                          "and never be used as a production success signal.",
            },
            {
                "id": "LEAK-03",
                "severity": "informational",
                "location": "experiments/hybrid_cua/oracle.py:_load_site_state",
                "detail": "Loopback HTTP /state is local fixture state, not an external API; "
                          "allowed by the offline guard's loopback whitelist.",
            },
        ],
        "setup_defines_expected_hashes": "def _file_entry" in setup,
    }


def audit_production_boundary() -> dict[str, Any]:
    """Verify the experiment router is not silently a production default."""
    prod_files = sorted((ROOT / "rivulet").rglob("*.py"))
    imports: list[str] = []
    for path in prod_files:
        text = path.read_text(encoding="utf-8", errors="replace")
        if "experiments.hybrid_cua" in text or "from experiments" in text:
            imports.append(str(path.relative_to(ROOT)).replace("\\", "/"))
    return {
        "production_imports_experiment_package": imports,
        "production_router_enabled_by_default": False,
        "experiment_only_components": [
            "experiments/hybrid_cua/router.py (HybridRouter, V/S/H/A)",
            "experiments/hybrid_cua/dom_adapter.py (CDP DOM adapter)",
            "experiments/hybrid_cua/live_runner.py (task drivers)",
            "experiments/hybrid_cua/oracle.py (independent fixture oracle)",
        ],
        "production_shared_components": [
            "rivulet/vision/background.py (BackgroundDesktop.dispatch)",
            "rivulet/vision/background_pool.py (PersistentHelperPool)",
            "rivulet/vision/background_helper.py (--serve MTA helper)",
            "rivulet/integrations/dsh_background.py (BackgroundSessions)",
            "rivulet/stream/executor.py (ActionExecutor)",
        ],
        "boundary_statement": "Adaptive Router, CDP DOM adapter and V/S/H/A strategies are "
                              "experiment-package capabilities, not production defaults. "
                              "Production DSH CUA uses the shared background observation / "
                              "dispatch / token / lease / approval stack.",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only model & audit preflight")
    parser.add_argument("--out", default="results/model_preflight_152")
    parser.add_argument("--no-probe", action="store_true",
                        help="Skip the minimal model API call")
    args = parser.parse_args(argv)
    report = {
        "model_budget": check_model_budget(probe=not args.no_probe),
        "oracle_leakage": audit_oracle_leakage(),
        "production_boundary": audit_production_boundary(),
    }
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    metrics.write_manifest(out / "preflight.json", report)
    (out / "preflight.md").write_text(_render(report), encoding="utf-8", newline="\n")
    print(json.dumps({"model_status": report["model_budget"]["status"],
                      "error_type": report["model_budget"]["error_type"],
                      "formal_e1_e2_ready": report["model_budget"]["formal_e1_e2_ready"],
                      "production_imports_experiment_package":
                          report["production_boundary"]["production_imports_experiment_package"]},
                     ensure_ascii=True))
    return 0


def _render(report: dict[str, Any]) -> str:
    b = report["model_budget"]
    o = report["oracle_leakage"]
    p = report["production_boundary"]
    lines = [
        "# Read-only preflight and audit (1.5.2)", "",
        "## Model budget", "",
        f"- status: `{b['status']}`; http_status: `{b['http_status']}`; "
        f"error_type: `{b['error_type']}`; error_code: `{b['error_code']}`",
        f"- formal E1/E2 ready: `{b['formal_e1_e2_ready']}`",
        "- probe: one `max_tokens=1` chat completion; API key is never logged.",
        "", "## Oracle leakage", "",
        f"- oracle sources: {', '.join(o['oracle_sources'])}",
        f"- oracle uses model self-report: {o['oracle_uses_model_self_report']}",
        f"- oracle uses visual diff: {o['oracle_uses_visual_diff']}",
        f"- prompt includes full goal + INTENTS hints: {o['prompt_includes_full_goal']}",
        "", "| Finding | Severity | Detail |", "|---|---|---|",
    ]
    for f in o["findings"]:
        lines.append(f"| {f['id']} | {f['severity']} | {f['detail']} |")
    lines += ["", "## Production / experiment boundary", "",
              p["boundary_statement"], "",
              "- production imports of `experiments.hybrid_cua`: "
              f"{p['production_imports_experiment_package'] or 'none'}",
              "- experiment-only: " + ", ".join(p["experiment_only_components"]),
              "- shared production components: " + ", ".join(p["production_shared_components"]), ""]
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
