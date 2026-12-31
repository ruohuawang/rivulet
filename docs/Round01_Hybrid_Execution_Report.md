# Rivulet 1.2.0 Round 01 — Hybrid Execution Report

Date: 2026-12-30 | Baseline commit: `b60984e536f97b7e635e7ef4e50a67554bb2a61f`
Guide: `Rivulet_1.2_Round01_Audit_Experiment_Guide.md` | Experiment package: `experiments/hybrid_cua/`

Status legend: `implemented` / `tested` / `measured` (real Windows) / `blocked`.
All results below are real-machine unless explicitly labeled `simulated`/`headless`.
No model self-report or visual diff is used as a success label; every task verdict comes
from the independent oracle (`oracle.py`: fixture file bytes/hash + loopback `/state` JSON).

---

## 1. Commit, Environment, and Frozen Configuration

- Repository: `https://github.com/ruohuawang/rivulet.git`, baseline `b60984e...` (frozen in `experiments/hybrid_cua/BASELINE_SHA`).
- Machine: `SY-202412132035`, Windows 10 `10.0.19045-SP0`, 3840×2560, DPI 240, Python 3.13.3.
- Browser: Chrome with isolated CDP profile; loopback-only fixture site (`127.0.0.1`).
- Desktop apps: classic Notepad, Windows Explorer, Chrome. Only synthetic strings `RIVULET_SYNTHETIC_*`.
- Frozen config (`experiments/hybrid_cua/config.json`): `qwen-plus` / `qwen3-vl-plus`,
  `temperature=0`, `top_p=1`, `max_tokens=512`, `seed=20261230`, 40 model calls / 180 s per task,
  strategies `V/S/H/A`.
- Redaction (`metrics.redact`): typed values, credentials, screenshots, base64 are never logged;
  only structural route/receipt identifiers, length and SHA-256 markers (verified by tests).

## 2. Audit Remediation (`implemented` / `tested` / `measured`)

| Audit | Remediation | Status | Evidence |
|---|---|---|---|
| A1 helper cold-start | Split `monotonic_ns` into `helper_spawn_ipc`, `uia_walk`, `capture`, `encode`, `dom_query`, `dispatch`, `verify`, `approval`, `recovery`; T4 persistent MTA helper pool with request IDs, identity check per call, timeout/cancel kill-and-rebuild, no auto-replay; old one-shot path preserved for ablation | implemented / tested / measured | `rivulet/vision/background.py`, `background_pool.py`, `tests/test_hybrid_helper_pool.py`, `results/local_stack_final/manifest.json` |
| A2 screenshot cost in semantic mode | Explicit `semantic`/`region`/`full` modes; semantic returns `frame=None` and performs no PrintWindow/JPEG; region uses real crop + crop-aware coordinate transform (round-trip ≤1 physical pixel); full path preserved | implemented / tested / measured | `rivulet/vision/background.py`, `background_helper.py`, `tests/test_hybrid_observation.py` |
| A3 masking | `sensitive` + `restricted` masked; refuses image emission when UIA tree incomplete/unavailable unless `allow_unmasked=True` on authorized synthetic windows | implemented / tested | `tests/test_hybrid_observation.py` |
| A4 batching | Kept 5-step `execute_batch` with UNKNOWN stop and partial receipts; no verification removed; E2 batching model calls remain blocked with model API | implemented / tested / blocked (model) | `rivulet/integrations/dsh_background.py`, `tests/test_dsh_background.py` |
| A5 PostMessage/foreground | Preserved `target_busy`, token/lease/UNKNOWN blocking, no focus theft; added independent focus/cursor probes in `e3_e4_runner.py` | implemented / tested | `e3_e4_runner.py`, `protocols/E3_E4.md` |
| A6 unified routing | Local-rule router `V/S/H/A` + CDP DOM adapter with origin/task/grant binding and cross-app re-authorization; model proposes intents only | implemented / tested / measured | `router.py`, `dom_adapter.py`, `tests/test_hybrid_router.py`, `live_runner.py` |
| A7 fake-test credibility | 8 synthetic tasks with independent oracle, 92 targeted pytest assertions + 16 Node bridge assertions passed; real Windows end-to-end tasks executed | tested / measured | `tests/test_hybrid_*.py`, `node --test plugins/rivulet-cua/bridge.test.js` |

Additional real-stack fixes made during live experiments (all `implemented` / `tested` / `measured`):
- Propagated source-tree `PYTHONPATH` to spawned helper (`BackgroundDesktop._helper_env`).
- Semantic `frame=None` handled in `BackgroundSessions.publish()` and `execute()`; `SEMANTIC_ACTIONS` extended with `expand`, `toggle`, `select`.
- `result["code"]` default normalized from `"OK"` to `""` so UNKNOWN receipts never masquerade as an error code `"OK"` in failure statistics.
- UNKNOWN recovery: fresh observation + exact-window-identity verification (`verify` with `previous_action_id`) or `resolve_by_oracle()` backed by the independent oracle; no blind replay.
- Strict UIA name+role target matching, crop-aware CSS↔frame transforms, per-run isolated state store and lease release between synthetic tasks.

## 3. Experiment Methods

- 8 tasks × 4 strategies, randomized strategy order by seed 20261230, serial desktop execution,
  independent reset per task (`fixtures/setup.py`), 1 repeat for stack validation.
- Strategies: `V` full-window visual only (no DOM/UIA candidates exposed); `S` structured DOM/UIA only;
  `H` fixed priority DOM → UIA → visual; `A` adaptive ROI + local rules (T3).
- `LocalPlanner` (`--planner local`) is a deterministic grounded planner used **only** to validate the
  real observation / router / authorization / dispatch / recovery / oracle stack. It is **not** a
  language or vision model and its numbers are **not** model-driven E1 accuracy scores.

## 4. Results

### 4.1 Engineering acceptance (`tested`)
- `pytest` targeted 10 files: **92 passed** (includes new semantic, ROI, masking, router isolation,
  cancel/UNKNOWN, T4 pool, oracle-resolution tests).
- `node --test plugins/rivulet-cua/bridge.test.js`: **16 passed**.

### 4.2 T4 helper ablation — stage diagnosis (`measured`, `results/local_stack_final/manifest.json`)
8 iterations × 2 modes × (semantic + full) = 16 timed observations per mode on the real Chrome window.
**The 1.5.1 manifest retained only per-stage p50/p95, not raw paired samples.** Stage segments are
nested/overlapping, so the table below is a **stage-cost diagnostic**, not an end-to-end latency
distribution, and the −56.6% is the reduction of the *sum of stage p50s* (no paired CI):

| Segment (ms) | one-shot p50 | one-shot p95 | persistent p50 | persistent p95 | Δ p50 |
|---|---:|---:|---:|---:|---:|
| `helper_spawn_ipc` | 647.13 | 787.52 | 236.06 | 511.60 | −63.5% |
| `uia_walk` | 202.85 | 233.84 | 115.90 | 193.61 | −42.8% |
| `capture` | 30.21 | 81.87 | 31.69 | 74.38 | +4.9% |
| `encode` | 8.76 | 21.68 | 2.07 | 18.22 | −76.4% |
| **sum of stage p50 (diagnostic only)** | **888.95** | — | **385.72** | — | **−56.6% (descriptive)** |

Trigger condition (T4, stage diagnostic): `helper_spawn_ipc + uia_walk` = **95.6%** of the
one-shot local-observe stage-p50 sum (>30% threshold), so the recyclable persistent helper
condition was met and implemented. From 1.5.2 onward `benchmark_helper_modes()` persists raw
per-observation rows and paired bootstrap CIs in `manifest.json`.

### 4.3 LocalPlanner stack validation by strategy (`measured`, `results/local_stack_final/`)
**This is LocalPlanner stack validation only, not model-driven E1 accuracy.** 32 runs
(8 tasks × 4 strategies × 1 repeat), overall oracle success **21/32 = 0.656**,
per-run end-to-end wall-clock p50 **2.002 s**, p95 **23.129 s** (all runs, including
failures; success-only p50 2.167 s / p95 23.132 s), 0 timeouts, 0 undispatched
`LEASE_HELD`, 0 `POSTCONDITION_FAILED`. Reproducible recomputation:
`PYTHONPATH=. C:/Python313/python.exe -m experiments.hybrid_cua.recompute_metrics`
→ `results/metrics_recompute_152/recomputed.md`.

| Strategy | Success (all) | Success (supported) | p50 time | p95 time | Image bytes | Task-level failure types |
|---|---:|---:|---:|---:|---:|---|
| V (local planner, no vision model) | 1/8 | 1/7 | 0.725 s | 10.607 s | 851,972 | `VISUAL_GROUNDING_MISS` ×5 (DOM/UIA deliberately withheld in V), `WRONG_VISUAL_TARGET` ×1 (R05), `UNSUPPORTED_BACKGROUND` ×1 (R06) |
| S | 6/8 | 6/6 | 1.120 s | 22.434 s | 0 | `UNSUPPORTED_ROUTE` ×1 (R04 canvas needs vision), `UNSUPPORTED_BACKGROUND` ×1 (R06) |
| H | 7/8 | 7/7 | 2.786 s | 24.202 s | 945,058 | `UNSUPPORTED_BACKGROUND` ×1 (R06) |
| A | 7/8 | 7/7 | 2.715 s | 22.422 s | 533,021 | `UNSUPPORTED_BACKGROUND` ×1 (R06) |

Exclusion rule: R06 (Explorer folder creation) is unsupported for all strategies; R04 (canvas)
is additionally unsupported for S. Denominator for A is 8 − 1 = 7, so **S 6/6, H 7/7, A 7/7**
of supported tasks passed the independent oracle (corrected from the earlier 6/6 typo for A).
A reduced task-level image input vs H by **43.6%** (533,021 vs 945,058 bytes) with equal
supported-task success (100%). Paired end-to-end differences (cluster bootstrap, 2000
resamples, seed 20261230): A − H mean −0.462 s, 95% CI [−1.012, −0.039] over all 8 tasks
(supported-only −0.517 s, 95% CI [−1.118, −0.035]); S − H mean −1.563 s, 95% CI
[−1.956, −1.059]. See `results/metrics_recompute_152/recomputed.md` for all pairs.

| Task | V | S | H | A |
|---|---|---|---|---|
| R01_BROWSER_FORM | VISUAL_GROUNDING_MISS (0.72s) | OK (1.29s) | OK (3.41s) | OK (3.32s) |
| R02_DUPLICATE_BUTTONS | VISUAL_GROUNDING_MISS (0.73s) | OK (0.69s) | OK (2.17s) | OK (2.10s) |
| R03_REARRANGED_LIST | VISUAL_GROUNDING_MISS (0.72s) | OK (1.32s) | OK (3.41s) | OK (3.47s) |
| R04_CANVAS_CONTROL | **OK (1.98s)** | UNSUPPORTED_ROUTE (0.01s) | OK (2.03s) | OK (1.83s) |
| R05_NOTEPAD_WRITE | WRONG_VISUAL_TARGET (15.25s) | OK (21.14s) | OK (22.40s) | OK (21.11s) |
| R06_EXPLORER_ORGANIZE | UNSUPPORTED_BACKGROUND | UNSUPPORTED_BACKGROUND | UNSUPPORTED_BACKGROUND | UNSUPPORTED_BACKGROUND |
| R07_BROWSER_DOWNLOAD | VISUAL_GROUNDING_MISS (0.68s) | OK (0.69s) | OK (2.11s) | OK (2.11s) |
| R08_CROSS_APP_COPY | VISUAL_GROUNDING_MISS (0.71s) | OK (23.13s) | OK (25.17s) | OK (23.13s) |

Measured end-to-end desktop tasks (`measured`): R05 Notepad text + Save As + real file bytes,
and R08 Chrome summary publish + Notepad cross-app Save As + real file bytes, all verified
by file SHA-256 and `/state` JSON.

### 4.4 Model-driven pilots (`measured`, separate from stack validation)
- `pilot_s_r01i` (`measured`, 1 repeat): R01/S OK, 4.322 s, **2** real `qwen-plus` calls
  (from `manifest.json:model_usage.calls` and task-level `details.json`; corrected from 3).
- `pilot_s_all2` (`measured`, exploratory, 1 repeat, S only): 3/8 success, **16** task-level
  model calls (corrected from 45, which double-counted cumulative per-receipt snapshots),
  p50 1.986 s / p95 17.482 s, failure types recorded in `results/pilot_s_all2/summary.md`.

### 4.4b Formal model benchmark E1/E2 (`blocked`)
- Formal E1 (8×4×3 = 96 runs) and E2 (batching vs single-step, 4×3) are **blocked**:
  DashScope `qwen-plus` / `qwen3-vl-plus` returned HTTP 400 `Arrearage` (account billing),
  reconfirmed on 2026-12-31 by read-only preflight. No 3-repeat model-driven scores are
  claimed; LocalPlanner numbers in 4.3 must not be read as model accuracy. E5 Teach is
  **not started** per guide priority.

### 4.5 E3/E4 (`implemented` / `tested`; formal live matrix `blocked`)
- `e3_e4_runner --self-test`: `ok=true`, 48 E3 and 54 E4 scenarios, async vs new-dispatch
  classification and redaction verified (`simulated`).
- Default-config runs produce honest blocked artifacts: `results/e3_blocked_default/` (48 blocked),
  `results/e4_blocked_default/` (54 blocked), `blocked_reason` recorded per scenario.
- Formal live E3/E4 requires an explicit `e3_e4_config.json` with `allow_live_execution: true`,
  window matchers and task drivers; no fabricated compatibility/takeover numbers are reported.

## 5. Failure Cases and Mechanism Explanations

1. **V with deterministic LocalPlanner**: `V` observation intentionally withholds DOM/UIA candidates
   (contract requirement for pure visual evaluation). Without a vision model, the local planner cannot
   emit valid pixel coordinates → `VISUAL_GROUNDING_MISS` (browser tasks) and `WRONG_VISUAL_TARGET`
   (R05). R04 passes because the blue canvas rectangle is detected directly from JPEG pixels.
   This is a **planner limitation**, not a router/observation failure; formal V scores require the
   vision model (blocked by Arrearage).
2. **R06 Explorer folder creation (`UNSUPPORTED_BACKGROUND`)**: UIA exposes file `ListItem`s but no
   usable background create-folder/context-menu primitive. Reported honestly as unsupported; no
   foreground fallback or focus theft.
3. **R04 canvas under S (`UNSUPPORTED_ROUTE`)**: no DOM/UIA canvas target exists; router explicitly
   refuses instead of silently claiming success. H/A route to CDP visual click and pass.
4. **UNKNOWN on Notepad Save Button**: `invoke` on "保存(S)" closes the modal Save As dialog before
   `dispatch(return_observation=True)` takes its post-action observation, yielding
   `status=UNKNOWN, dispatched=True, code=STALE_OBSERVATION`. Recovery takes a fresh observation and
   uses the independent file oracle; only then is the pending action resolved via
   `resolve_by_oracle`, without replay. This is a real backend limitation of post-action
   observation on self-closing dialogs.
5. **Background Chrome `PostMessage` clicks**: did not reliably reach web content for canvas/submit;
   visual canvas targeting therefore uses CDP mouse input and is reported as a backend difference,
   not a universal background capability.
6. **Lease/state isolation**: reused window handles and previous task leases initially caused
   `LEASE_HELD` in multi-task runs. Fixed with per-run isolated state directories, lease release
   between synthetic tasks, and oracle resolution of UNKNOWN actions; final run had zero `LEASE_HELD`.

## 6. Next-Round Decisions

- **DO** keep T4 persistent helper as the default once a funded DashScope key is available; it
  cuts the descriptive *sum of stage p50s* by 56.6% (stage diagnosis, not end-to-end p50)
  without removing any verification.
- **DO** run formal E1 (96 runs) and E2 with real `qwen-plus`/`qwen3-vl-plus` after restoring API
  balance, using `experiments/hybrid_cua/config.json` unchanged (single freeze).
- **DO** complete E3/E4 live matrix with an explicit `e3_e4_config.json`, then E5 Teach.
- **DO** fix the post-action observation on self-closing dialogs in production `dispatch()` so a
  successful save returns `VERIFIED` instead of `UNKNOWN` when the window disappears after input.
- **DO NOT** use model confidence as calibrated probability or claim universal background support
  for Chrome/Explorer; keep the explicit `unsupported`/re-auth paths.
- **DO NOT** count `LocalPlanner` stack-validation numbers as model-driven E1 accuracy.

## 7. Exact Reproduce Commands

```bash
# Engineering acceptance
C:/Python313/python.exe -m pytest tests/test_dsh_worker.py tests/test_dsh_background.py \
  tests/test_background_window.py tests/test_dsh_teach.py tests/test_teach_native.py \
  tests/test_hybrid_contracts.py tests/test_hybrid_observation.py \
  tests/test_hybrid_router.py tests/test_hybrid_helper_pool.py -q
node --test plugins/rivulet-cua/bridge.test.js

# Real-stack validation + T4 paired ablation (produced results/local_stack_final)
PYTHONPATH=. C:/Python313/python.exe -m experiments.hybrid_cua.live_runner \
  --planner local --strategies V S H A --repeats 1 --helper-ablation \
  --run-id local_stack_final

# Formal E1/E2 once DashScope balance is restored
set DASHSCOPE_API_KEY=...
PYTHONPATH=. C:/Python313/python.exe -m experiments.hybrid_cua.live_runner \
  --run-id formal_e1_e2 --repeats 3 --helper-ablation

# E3/E4 logic checks and honest blocked artifacts
PYTHONPATH=. C:/Python313/python.exe -m experiments.hybrid_cua.e3_e4_runner --self-test
PYTHONPATH=. C:/Python313/python.exe -m experiments.hybrid_cua.e3_e4_runner \
  --experiment E3 --out results/e3_blocked_default
PYTHONPATH=. C:/Python313/python.exe -m experiments.hybrid_cua.e3_e4_runner \
  --experiment E4 --out results/e4_blocked_default
```

## 8. Rivulet 1.5.1 follow-up (historical)

- **implemented / tested** — DSH-owned background providers now use the recyclable
  persistent helper and close it on shutdown. Injected providers retain their
  original ownership. The one-shot path remains available for ablation.
- **tested** — Follow-up targeted acceptance passed 98 Python tests and 16 Node
  tests. The E3/E4 self-test passed its simulated 48/54-scenario classification.
- **implemented / tested** — An explicit `{"window_dismissed": true}` action
  expectation can verify that a dispatched action's native window was destroyed
  or hidden without being minimized. Cancellation, other expectations, visible
  windows and uncertain dispatches remain conservative. A dismissed dialog alone
  does not establish that a file was saved.
- **measured, pre-follow-up** — `results/modal_close_check/` records a real Windows
  local-planner smoke run of R05 and R08, both passing the independent file oracle.
  The run preceded the final dismissal verification and default-helper changes.
  It observed `UNKNOWN` on the Save As dialog. It provides no model accuracy or
  post-fix performance measurement. The final change has automated test coverage.
- **blocked** — Formal model-driven E1/E2 and live E3/E4 remain outstanding for
  the reasons in sections 4.4 and 4.5. No additional desktop interaction was run
  for the follow-up after the smoke test.

## 9. Rivulet 1.5.2 audit remediation

Audit baseline: `1.5.1 @ 9b5243c68680c777a629c41691b6d2db16ca8b83`.
All figures below are measured on real Windows or derived from raw records;
no model accuracy is claimed.

### 9.1 T1 — post-fix real Windows regression (`measured`)

Driver: `experiments/hybrid_cua/t1_regression.py`. Evidence:
`results/t1_regression_152/evidence.md` (and `evidence_interference_run.json`).

- R05 and R08 each passed **3/3** independent file-SHA-256 oracle checks on the
  final `window_dismissed` + persistent-helper build.
- Every successful Save As produced 1 `VERIFIED` receipt with
  `evidence: {"window_dismissed": true}`; the remaining 2 UNKNOWN receipts per
  run were resolved by fresh observation and the independent file oracle.
  Dialog closure, file write and UNKNOWN recovery are recorded separately; no
  dispatched action was replayed.
- Persistent helper pool created **1** helper process (pid 40624) reused across
  30 dispatches; no residual helper after close; no unrelated focus theft.
- Cancel during in-flight exchange and timeout both discard the helper and
  rebuild on the next command; window identity change returns
  `STALE_OBSERVATION` with `dispatched=False` (no dispatch to a stale window).
- DSH-owned provider is created with `persistent_helper=True` and closed on
  `close()`; injected providers are never closed.
- A later run on the same shared desktop suffered concurrent external
  focus/input interference; it is preserved as an interference record and not
  used for acceptance. The driver waits out global-input bursts and retries a
  clean fixture reset without replaying dispatched input.

### 9.2 T2 — statistics corrections and reproducible recomputation (`measured`)

- Corrected strategy A supported-task success from `6/6` to **7/7** (overall
  **7/8**, denominator 8−1 for unsupported R06); excluded R04 for S, so
  S 6/6, H 7/7, A 7/7. Fixed V task-level failure counts (`VISUAL_GROUNDING_MISS`
  ×5, `WRONG_VISUAL_TARGET` ×1, `UNSUPPORTED_BACKGROUND` ×1).
- Fixed model-call accounting: `experiments/hybrid_cua/metrics.py` no longer
  sums cumulative per-receipt `model_calls`/`tokens` snapshots; pilot calls are
  **2** (`pilot_s_r01i`) and **16** (`pilot_s_all2`).
- `sum of stage p50` −56.6% is labeled **stage diagnosis only**, not end-to-end
  p50; `benchmark_helper_modes()` now persists raw per-observation rows and
  paired bootstrap CIs in `manifest.json`.
- Added `experiments/hybrid_cua/recompute_metrics.py` and
  `results/metrics_recompute_152/recomputed.md`: per-run end-to-end p50/p95
  (overall 2.002 / 23.129 s; success-only 2.167 / 23.132 s), by-strategy p95,
  paired differences with 95% cluster bootstrap CIs (A−H mean −0.462 s,
  95% CI [−1.012, −0.039] over all 8 tasks).
- LocalPlanner stack validation, model-driven pilots and formal model benchmark
  are now reported in separate sections (4.3, 4.4, 4.4b).

### 9.3 P0 / T3 — budget preflight, boundary and Oracle leakage (`implemented` / `tested`)

- `experiments/hybrid_cua/preflight.py` performs a redacted 1-token DashScope
  preflight and static audits; `results/model_preflight_152/preflight.md`
  records the 2026-12-31 `Arrearage` (`error_type=Arrearage`,
  `formal_e1_e2_ready=false`). Formal E1/E2 remains **blocked**; no model-driven
  accuracy is claimed.
- Production/experiment boundary is audited and explicit: `rivulet/` contains
  **zero** imports of `experiments.hybrid_cua`. Adaptive Router, CDP DOM adapter
  and V/S/H/A strategies remain experiment-package capabilities, not production
  defaults. Production DSH CUA uses the shared background observation / dispatch
  / token / lease / approval stack.
- Oracle leakage audit records LEAK-01 (full task goal and INTENTS hints contain
  the expected synthetic strings, so formal E1 accuracy is goal-conditioned;
  Oracle verdicts themselves are never exposed), LEAK-02 (`resolve_by_oracle`
  is experiment-recovery only), LEAK-03 (loopback `/state` is local fixture
  state). No external API call is made by the preflight beyond the 1-token probe.

### 9.4 T4 — E3/E4 executable driver (`implemented`; scoped live matrix `blocked`)

- Added `e3_e4_live.py`, `e3_e4_config.template.json`, `e3_e4_live_matrix.py`
  to inject independent real-state oracles (fresh UIA observation / file
  SHA-256), pause/window-mutator hooks and explicit live authorization into
  `e3_e4_runner.run_experiment`. Physical user takeover, DPI changes and
  Explorer/Chrome/non-standard full 48/54 matrix remain blocked pending
  operator-authorized fixtures; no compatibility or takeover numbers are
  fabricated.

### 9.5 T5 — Teach (`deferred`)

Per audit recommendation, Teach skill generalization experiments are deferred
until E1–E4 complete.
