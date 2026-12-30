# Frozen Round 01 Experiment Contract (v1)

Baseline commit: `b60984e536f97b7e635e7ef4e50a67554bb2a61f` (see `BASELINE_SHA`).
All agents MUST code against these exact interfaces; do not rename fields.
Never log real input text, credentials, screenshots, or base64 image bytes.

## Observation (`contracts.Observation`)

| field | type | meaning |
|---|---|---|
| `run_id`, `session_id` | str | experiment run and window session |
| `window` | dict | `hwnd, pid, process_started, exe, title, dpi, bounds` |
| `revision` | int | monotonically increasing per session |
| `timestamp_ns`, `monotonic_ns` | int | wall and monotonic clock in ns |
| `mode` | str | `semantic`, `region`, or `full` |
| `dom_candidates` | list[dict] | `{id, selector, role, name, value, bounds, enabled, visible, sensitive}` |
| `uia_candidates` | list[dict] | `{id, name, role, automation_id, bounds, patterns, enabled, sensitive, restricted, is_password}` |
| `image` | bytes \| None | JPEG bytes; MUST be None in `semantic` mode |
| `image_width`, `image_height` | int | size of returned image (0 when `image is None`) |
| `phys_width`, `phys_height` | int | physical client size of window |
| `crop` | dict \| None | `{left, top, width, height, scale_x, scale_y, orig_width, orig_height}` in physical pixel space |
| `uia_available`, `uia_complete` | bool | UIA status (incomplete means cannot assume absent elements) |
| `ambiguous` | bool | True when target candidates cannot be uniquely resolved from structured info |
| `token` | str | existing authorization/observation token from `BackgroundSessions` |
| `timings_ns` | dict[str,int] | monotonic_ns durations (see below) |

## Action (`contracts.Action`)

| field | type | meaning |
|---|---|---|
| `action_id`, `run_id`, `session_id` | str | unique action identity |
| `action` | str | `click`, `set_value`, `invoke`, `fill`, `navigate`, `scroll`, ... |
| `target` | dict | `{kind: dom\|uia\|region, id?, selector?, name?, automation_id?, x?, y?}` |
| `route` | str | `dom`, `uia`, `region`, `full`, `unsupported` |
| `args` | dict | sanitized args (values redacted for logs) |
| `precondition` | dict | expectation / observation revision / token |
| `postcondition` | dict | independent verification expectation |
| `created_ns` | int | monotonic_ns |

## Receipt (`contracts.Receipt`)

| field | type | meaning |
|---|---|---|
| `action_id`, `run_id`, `session_id` | str | identity |
| `revision` | int | observation revision used |
| `route`, `route_reason` | str | chosen route and local rule reason |
| `dispatch_status` | str | `VERIFIED`, `UNKNOWN`, `NOT_EXECUTED`, `FAILED` |
| `verification` | dict | structured verification evidence (no raw values) |
| `unknown` | bool | True when dispatch happened but state is unconfirmed |
| `timings_ns` | dict[str,int] | keys: `capture`, `encode`, `helper_spawn_ipc`, `uia_walk`, `dom_query`, `model_request`, `model_response`, `dispatch`, `verify`, `approval`, `recovery`, `total` |
| `image_bytes` | int | JPEG bytes (0 in semantic mode) |
| `model_calls`, `tokens` | int, dict | model invocations and `{prompt_tokens, completion_tokens}` |
| `result` | str | `OK`, `BLOCKED`, `UNSUPPORTED`, `UNKNOWN`, `FAILED`, `CANCELLED` |
| `error_code` | str | machine readable code |

## Timing rules
Use `time.monotonic_ns()` for every segment. `helper_spawn_ipc` includes subprocess start + exchange.
`uia_walk` and `capture`/`encode` are measured inside the helper as well as reported to the parent.

## Strategies (E1)
- `V`: full-window visual only (image sent to VLM; no structured candidates)
- `S`: structured only (DOM for browser, UIA for desktop; no image)
- `H`: fixed priority hybrid (DOM -> UIA -> full visual)
- `A`: adaptive ROI hybrid (DOM -> UIA -> region visual -> full visual)

## Redaction
`metrics.redact(text)` strips secrets and real input values. Logs contain only hashes/lengths of typed text.
