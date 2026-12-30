# Rivulet 1.2 Round 01 Hybrid CUA Summary

- run_id: `local_stack_final`
- baseline_commit: `b60984e536f97b7e635e7ef4e50a67554bb2a61f`
- models: `qwen-plus` / `qwen3-vl-plus`
- budgets: 40 model calls, 180s per task
- seed: `20261230`
- tasks: 32, success rate: 0.656
- action accuracy: 0.521, undispatched ratio: 0.155
- timeout ratio: 0.000
- completion p50/p95 (s): 2.002 / 23.129
- model calls total: 0, image bytes total: 3466288

## By application

| app | tasks | success | action accuracy | undispatched |
|---|---:|---:|---:|---:|
| browser | 20 | 0.750 | 0.692 | 0.192 |
| cross_app | 4 | 0.750 | 0.545 | 0.045 |
| explorer | 4 | 0.000 | 0.000 | 1.000 |
| notepad | 4 | 0.750 | 0.368 | 0.053 |

## Failure types

- `UNKNOWN`: 23
- `UNSUPPORTED_BACKGROUND`: 8
- `UNSUPPORTED_ROUTE`: 2
- `VISUAL_GROUNDING_MISS`: 10
- `WRONG_VISUAL_TARGET`: 2
