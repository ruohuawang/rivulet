# T1 post-fix real Windows regression (1.5.2)

Driver: `experiments/hybrid_cua/t1_regression.py` (real Windows UIA/Win32 stack,
`--planner local`, `persistent_helper=True`, R05/R08 × 3, strategy S).

## Clean acceptance run (2026-12-31, run_id `t1_r05_r08_3x_verified`)

| Check | Result |
|---|---|
| R05_NOTEPAD_WRITE Oracle 3/3 | PASS (3/3) |
| R08_CROSS_APP_COPY Oracle 3/3 | PASS (3/3) |
| File SHA-256 vs independent oracle | PASS (`notes/RIVULET_SYNTHETIC_NOTE.txt` = `21d9dc90430fadbae0b1cc2184b56ca2e9d1b10637ec3e0ff18cf4b712152292`; `out/RIVULET_SYNTHETIC_SUMMARY.txt` = `55a29e8af5acdc9183f9fb6df7132ce68d17f996c9ee18dcc08414a409434ada`) |
| `window_dismissed` receipt on every successful Save As | PASS (1 per run, 6/6) |
| Strict state distinction (dialog closed / file written / UNKNOWN recovery) | PASS (VERIFIED `window_dismissed` + 2 UNKNOWN per run resolved by independent file oracle; no blind replay) |
| Persistent helper single process | PASS (`spawn_count=1`, `discard_count=0`, pid 40624 reused across 30 dispatches) |
| No residual helper after close | PASS (`helper_pid_after_close=null`, `residual_helper_processes=[]`) |
| DSH owned vs injected Provider ownership | PASS (see below) |
| Helper cancel/timeout/window-identity lifecycle | PASS (see below) |

## Helper cancellation / timeout / identity lifecycle

```json
{
  "helper_pid_reused": true,
  "cancel_discards_without_replay": true,
  "rebuild_after_cancel": true,
  "timeout_discards_helper": true,
  "timeout_error": "TIMEOUT",
  "rebuild_after_timeout": true,
  "window_identity_change_rejected": true,
  "window_identity_detail": "STALE_OBSERVATION",
  "pass": true
}
```

## Provider ownership

```json
{
  "owned_provider_persistent_helper": true,
  "owned_provider_closed_pool": true,
  "injected_provider_not_closed": true,
  "pass": true
}
```

## Subsequent interference-affected run

A later run on the same shared desktop had concurrent external focus/input
activity (Firefox/WorkBuddy input bursts), producing `BLOCKED_POLICY`,
`STALE_OBSERVATION` and `WORKER_ERROR` on UIA menu expansion. Its full record is
preserved in `evidence_interference_run.json`; it is **not** used as an
acceptance result. The driver now waits out transient global-input bursts
without stealing focus and retries a full clean fixture reset up to 3 times
(no dispatch replay). No blind replay was observed in either run.

## State semantics

`window_dismissed` VERIFIED proves only that the native dialog window was
destroyed or hidden without being minimized. File-write success is established
only by the independent SHA-256/content oracle. UNKNOWN receipts trigger a
fresh observation and oracle resolution; dispatched input is never replayed.
