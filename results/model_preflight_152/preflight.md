# Read-only preflight and audit (1.5.2)

## Model budget

- status: `ARREARAGE`; http_status: `400`; error_type: `Arrearage`; error_code: `Arrearage`
- formal E1/E2 ready: `False`
- probe: one `max_tokens=1` chat completion; API key is never logged.

## Oracle leakage

- oracle sources: fixture file bytes/SHA-256, loopback /state JSON
- oracle uses model self-report: False
- oracle uses visual diff: False
- prompt includes full goal + INTENTS hints: True

| Finding | Severity | Detail |
|---|---|---|
| LEAK-01 | methodological | The model prompt includes the full task goal and task-specific INTENTS hints; the goal contains the exact synthetic strings that the oracle later checks. Oracle verdicts are never exposed to the planner, but formal E1 accuracy must be reported as goal-conditioned rather than open-ended autonomous planning. |
| LEAK-02 | operational | resolve_by_oracle can mark UNKNOWN receipts VERIFIED from external oracle evidence; it must remain restricted to experiment recovery and never be used as a production success signal. |
| LEAK-03 | informational | Loopback HTTP /state is local fixture state, not an external API; allowed by the offline guard's loopback whitelist. |

## Production / experiment boundary

Adaptive Router, CDP DOM adapter and V/S/H/A strategies are experiment-package capabilities, not production defaults. Production DSH CUA uses the shared background observation / dispatch / token / lease / approval stack.

- production imports of `experiments.hybrid_cua`: none
- experiment-only: experiments/hybrid_cua/router.py (HybridRouter, V/S/H/A), experiments/hybrid_cua/dom_adapter.py (CDP DOM adapter), experiments/hybrid_cua/live_runner.py (task drivers), experiments/hybrid_cua/oracle.py (independent fixture oracle)
- shared production components: rivulet/vision/background.py (BackgroundDesktop.dispatch), rivulet/vision/background_pool.py (PersistentHelperPool), rivulet/vision/background_helper.py (--serve MTA helper), rivulet/integrations/dsh_background.py (BackgroundSessions), rivulet/stream/executor.py (ActionExecutor)
