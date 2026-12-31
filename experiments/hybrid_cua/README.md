# Rivulet 1.2 Round 01 — Hybrid CUA Experiment Package

Baseline commit: `b60984e536f97b7e635e7ef4e50a67554bb2a61f` (`BASELINE_SHA`).
Frozen contract: `CONTRACT.md` (do not rename fields). Frozen configuration: `config.json`.
All experiments use synthetic strings (`RIVULET_SYNTHETIC_*`), a loopback HTTP fixture
site (`127.0.0.1`) and a sandbox directory. No real accounts, payments, credentials,
screenshots or base64 image bytes are written to logs.

## Status legend
`implemented` = code present; `tested` = unit/integration test passed;
`measured` = real Windows execution recorded; `blocked` = explicit external/backend blocker.

| Item | Status | Evidence |
|---|---|---|
| T1 unified `Observation`/`Action`/`Receipt`, `monotonic_ns`, redaction, independent oracle, fixtures, runner | implemented / tested / measured | `contracts.py`, `metrics.py`, `oracle.py`, `fixtures/`, `runner.py`, `live_runner.py`; `tests/test_hybrid_contracts.py` |
| T2 `semantic`/`region`/`full`, real crop + coordinate transform, conservative masking, token/identity/UNKNOWN kept | implemented / tested / measured | `rivulet/vision/background.py`, `background_helper.py`; `tests/test_hybrid_observation.py` |
| T3 local-rule hybrid router + CDP DOM adapter, origin/task/grant binding, cross-app re-auth | implemented / tested / measured | `router.py`, `dom_adapter.py`; `tests/test_hybrid_router.py` |
| T4 persistent MTA helper pool (30% trigger confirmed by live measurement), one-shot ablation kept | implemented / tested / measured | `rivulet/vision/background_pool.py`; `tests/test_hybrid_helper_pool.py`; `--helper-ablation` |
| E1/E2 formal model-driven (8 tasks × 4 strategies × 3 repeats) | blocked | DashScope `qwen-plus` / `qwen3-vl-plus` returned HTTP 400 `Arrearage` after initial S pilots; never fabricate model scores |
| E1/E2 real-stack validation (`--planner local`) | measured | `results/local_stack_final/` (deterministic grounded planner, explicitly **not** model-driven E1 accuracy); `results/metrics_recompute_152/recomputed.md` |
| E3/E4 protocol, redaction, async vs new-dispatch classification, blocked honesty | implemented / tested | `protocols/E3_E4.md`, `e3_e4_runner.py` (`--self-test`, `results/e3_blocked_default/`, `results/e4_blocked_default/`) |
| E3/E4 live driver + independent oracle injection (1.5.2) | implemented | `e3_e4_live.py`, `e3_e4_config.template.json`, `e3_e4_live_matrix.py`; full 48/54 matrix blocked pending operator-authorized fixtures |
| 1.5.1 post-fix real Windows regression (1.5.2) | measured | `results/t1_regression_152/evidence.md`, `t1_regression.py` (R05/R08 3/3, `window_dismissed`, helper lifecycle) |
| Read-only model preflight, Oracle leakage & boundary audits (1.5.2) | implemented / tested | `preflight.py`, `results/model_preflight_152/preflight.md` |
| E5 Teach skill extraction | deferred | Deferred per 1.5.1 audit recommendation (E1–E4 first) |

## Layout
- `CONTRACT.md`, `contracts.py` — frozen interfaces and monotonic timing accumulator.
- `metrics.py` — redaction, JSONL/CSV/manifest writers, clustered paired bootstrap CI.
- `oracle.py`, `fixtures/` — independent postcondition oracle (reads fixture files and `/state` JSON) and 8 synthetic tasks.
- `router.py`, `dom_adapter.py` — local-rule `V/S/H/A` router and Playwright/CDP DOM adapter.
- `runner.py` — headless, injectable runner for unit tests and offline protocol checks.
- `live_runner.py` — real Windows + real DashScope model runner; `--planner local` validates the real observation/router/authorization/dispatch/oracle stack without model calls.
- `e3_e4_runner.py`, `protocols/E3_E4.md` — background compatibility and human takeover protocols.
- `e3_e4_live.py`, `e3_e4_config.template.json`, `e3_e4_live_matrix.py` — live E3/E4 oracle and injection driver.
- `t1_regression.py`, `recompute_metrics.py`, `preflight.py` — 1.5.2 regression, metrics recomputation and read-only audits.
- `rivulet/vision/background_pool.py` — T4 persistent helper pool (`--serve`, dedicated MTA thread, request IDs, timeout/cancel kill-and-rebuild, no auto-replay).

## Environment (frozen in `config.json`)
Windows 10 `10.0.19045-SP0`, 3840×2560, system/window DPI 240, Python 3.13.3.
Browser: Chrome with an isolated CDP profile and loopback-only origin allowlist.
Models: `qwen-plus` (text) / `qwen3-vl-plus` (vision); sampling `temperature=0.0,
top_p=1.0, max_tokens=512, seed=20261230`; budget 40 model calls / 180 s per task.
Set `DASHSCOPE_API_KEY` in the environment (never in config or logs).

## Reproduce
All commands run from the repository root (`C:/agents/rivulet-1.2-work`), with
`PYTHONPATH=.` and `C:/Python313/python.exe`. Desktop experiments are **serial**.

```bash
# 1) Targeted engineering acceptance
C:/Python313/python.exe -m pytest tests/test_dsh_worker.py tests/test_dsh_background.py \
  tests/test_background_window.py tests/test_dsh_teach.py tests/test_teach_native.py \
  tests/test_hybrid_contracts.py tests/test_hybrid_observation.py \
  tests/test_hybrid_router.py tests/test_hybrid_helper_pool.py -q
node --test plugins/rivulet-cua/bridge.test.js

# 2) Real-stack validation without external model (does NOT score E1 model accuracy)
PYTHONPATH=. C:/Python313/python.exe -m experiments.hybrid_cua.live_runner \
  --planner local --strategies V S H A --repeats 1 --helper-ablation \
  --run-id local_stack_all

# 3) T4 paired one-shot vs persistent helper ablation only
PYTHONPATH=. C:/Python313/python.exe -m experiments.hybrid_cua.live_runner \
  --planner local --tasks R01_BROWSER_FORM --strategies S --repeats 1 \
  --helper-ablation --run-id helper_ablation

# 4) Formal E1/E2 with real model (requires funded DashScope key)
set DASHSCOPE_API_KEY=...
PYTHONPATH=. C:/Python313/python.exe -m experiments.hybrid_cua.live_runner \
  --run-id formal_e1_e2 --repeats 3 --helper-ablation

# 5) E3/E4 logic tests and explicit blocked artifacts
PYTHONPATH=. C:/Python313/python.exe -m experiments.hybrid_cua.e3_e4_runner --self-test
PYTHONPATH=. C:/Python313/python.exe -m experiments.hybrid_cua.e3_e4_runner \
  --experiment E3 --out results/e3_blocked_default
PYTHONPATH=. C:/Python313/python.exe -m experiments.hybrid_cua.e3_e4_runner \
  --experiment E4 --out results/e4_blocked_default

# 6) Formal E3/E4 after providing a live config with allow_live_execution=true
PYTHONPATH=. C:/Python313/python.exe -m experiments.hybrid_cua.e3_e4_runner \
  --experiment E3 --out results/e3_live --config experiments/hybrid_cua/e3_e4_config.json
PYTHONPATH=. C:/Python313/python.exe -m experiments.hybrid_cua.e3_e4_runner \
  --experiment E4 --out results/e4_live --config experiments/hybrid_cua/e3_e4_config.json
```

## Artifacts per `results/<run_id>/`
`manifest.json` (commit, env, frozen config, model usage), `actions.jsonl`,
`receipts.jsonl`, `tasks.csv`, `summary.md`, `details.json` (oracle checks and
redacted step traces). All string values other than structural route/receipt
identifiers are hashed by `metrics.redact()`; typed text never appears in logs.

## Known backend limits (measured, not silently downgraded)
- Chrome background `PostMessage` clicks do not reliably reach web content for
  canvas/submit; visual canvas targeting uses CDP mouse input and is labeled as a
  backend difference, not a generic background claim.
- Explorer background folder creation has no usable background primitive/context
  menu in UIA; R06 is reported `UNSUPPORTED_BACKGROUND`.
- A UIA `invoke` on the Notepad Save button can close the modal Save As dialog
  before `dispatch(return_observation=True)` captures the post-action observation,
  yielding `UNKNOWN` with `dispatched=True`; the independent file oracle is used
  to confirm the result, and no blind replay is allowed.
