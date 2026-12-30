# Rivulet 1.2 Round 01 Hybrid CUA Summary

- run_id: `pilot_s_all2`
- baseline_commit: `b60984e536f97b7e635e7ef4e50a67554bb2a61f`
- models: `qwen-plus` / `qwen3-vl-plus`
- budgets: 40 model calls, 180s per task
- seed: `20261230`
- tasks: 8, success rate: 0.375
- action accuracy: 0.562, undispatched ratio: 0.250
- timeout ratio: 0.000
- completion p50/p95 (s): 1.986 / 17.482
- model calls total: 45, image bytes total: 0

## By application

| app | tasks | success | action accuracy | undispatched |
|---|---:|---:|---:|---:|
| browser | 5 | 0.600 | 0.692 | 0.077 |
| cross_app | 1 | 0.000 | 0.000 | 1.000 |
| explorer | 1 | 0.000 | 0.000 | 1.000 |
| notepad | 1 | 0.000 | 0.000 | 1.000 |

## Failure types

- `POSTCONDITION_FAILED`: 1
- `UNKNOWN`: 3
- `UNSUPPORTED_BACKGROUND`: 2
- `UNSUPPORTED_ROUTE`: 2
- `WORKER_ERROR`: 4
