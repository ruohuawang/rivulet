# Rivulet 1.2 Round 01 Hybrid CUA Summary

- run_id: `modal_close_check`
- baseline_commit: `b60984e536f97b7e635e7ef4e50a67554bb2a61f`
- models: `qwen-plus` / `qwen3-vl-plus`
- budgets: 40 model calls, 180s per task
- seed: `20261230`
- tasks: 2, success rate: 1.000
- action accuracy: 0.500, undispatched ratio: 0.000
- timeout ratio: 0.000
- completion p50/p95 (s): 23.131 / 23.459
- model calls total: 0, image bytes total: 0

## By application

| app | tasks | success | action accuracy | undispatched |
|---|---:|---:|---:|---:|
| cross_app | 1 | 1.000 | 0.571 | 0.000 |
| notepad | 1 | 1.000 | 0.400 | 0.000 |

## Failure types

- `UNKNOWN`: 6
