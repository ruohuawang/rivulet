# Rivulet 1.2 Round 01 Hybrid CUA Summary

- run_id: `pilot_s_r01i`
- baseline_commit: `b60984e536f97b7e635e7ef4e50a67554bb2a61f`
- models: `qwen-plus` / `qwen3-vl-plus`
- budgets: 40 model calls, 180s per task
- seed: `20261230`
- tasks: 1, success rate: 1.000
- action accuracy: 0.500, undispatched ratio: 0.000
- timeout ratio: 0.000
- completion p50/p95 (s): 4.322 / 4.322
- model calls total: 3, image bytes total: 0

## By application

| app | tasks | success | action accuracy | undispatched |
|---|---:|---:|---:|---:|
| browser | 1 | 1.000 | 0.500 | 0.000 |

## Failure types

- `UNKNOWN`: 1
