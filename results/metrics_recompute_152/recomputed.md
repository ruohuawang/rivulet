# Round 01 metrics recomputation (v1.5.2)

Source: `results\local_stack_final`; planner: `local`; manifest commit: `[REDACTED sha256=daee3b7744463429864df5638f36912d30f181adacb846d539f21741b001e2c6 len=40]`.
All latencies are per-run end-to-end wall-clock `completion_ns / 1e9` from `details.json`.
Failure runs are included unless a block is explicitly marked success-only.

## End-to-end latency

- All runs (32): p50 2.002 s, p95 23.129 s; success = 21/32
- Success-only (21): p50 2.167 s, p95 23.132 s

| Strategy | Success (all) | Success (supported) | p50 s | p95 s | Image bytes | Task-level failures |
|---|---:|---:|---:|---:|---:|---|
| V | 1/8 | 1/7 | 0.725 | 10.607 | 851972 | VISUAL_GROUNDING_MISS x5, WRONG_VISUAL_TARGET x1, UNSUPPORTED_BACKGROUND x1 |
| S | 6/8 | 6/6 | 1.12 | 22.434 | 0 | UNSUPPORTED_ROUTE x1, UNSUPPORTED_BACKGROUND x1 |
| H | 7/8 | 7/7 | 2.786 | 24.202 | 945058 | UNSUPPORTED_BACKGROUND x1 |
| A | 7/8 | 7/7 | 2.715 | 22.422 | 533021 | UNSUPPORTED_BACKGROUND x1 |

## Paired end-to-end differences (bootstrap 95% CI)

- `A_vs_H` (all tasks, n=8): mean Δ -0.462 s, 95% CI [-1.012, -0.039] | supported-only (n=7): mean Δ -0.517 s, 95% CI [-1.118, -0.035]
- `A_vs_S` (all tasks, n=8): mean Δ +1.101 s, 95% CI [+0.437, +1.713] | supported-only (n=7): mean Δ +1.257 s, 95% CI [+0.599, +1.841]
- `S_vs_H` (all tasks, n=8): mean Δ -1.563 s, 95% CI [-1.956, -1.059] | supported-only (n=6): mean Δ -1.734 s, 95% CI [-1.985, -1.464]
- `H_vs_V` (all tasks, n=8): mean Δ +4.985 s, 95% CI [+1.064, +10.972] | supported-only (n=7): mean Δ +5.702 s, 95% CI [+1.399, +12.298]

## Stage diagnosis (NOT end-to-end latency)

stage diagnosis only: nested/overlapping segments, not end-to-end wall-clock p50

- oneshot: helper_spawn_ipc: p50 647.13 ms / p95 787.52 ms; uia_walk: p50 202.85 ms / p95 233.84 ms; capture: p50 30.21 ms / p95 81.87 ms; encode: p50 8.76 ms / p95 21.68 ms
- persistent: helper_spawn_ipc: p50 236.06 ms / p95 511.6 ms; uia_walk: p50 115.9 ms / p95 193.61 ms; capture: p50 31.69 ms / p95 74.38 ms; encode: p50 2.07 ms / p95 18.22 ms
- Descriptive sum-of-stage-p50 reduction: 56.6% (no paired CI unless raw rows exist)

## Accounting

- Task-level model calls: 0
- Task-level tokens: {'prompt_tokens': 0, 'completion_tokens': 0}
- Task-level image bytes: 2330051
- Receipt `model_calls` and `tokens` are cumulative task snapshots and are never summed.
