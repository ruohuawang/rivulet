# Rivulet CUA for DeepSeek Harness

The plugin exposes the `rivulet_cua` desktop tool to DSH and starts a small
Rivulet floating input window. DSH owns the model, conversation, planning,
tool calls and final answer. The standalone Rivulet workbench is not launched.

## Install

Use Windows, DSH 0.4.0-rc.1 and Rivulet 1.1.1. Extract the complete Windows
application folder from the [release page](https://github.com/ruohuawang/rivulet/releases/tag/v1.0.3).
Set `RIVULET_EXE` to the full path of `Rivulet.exe` before starting DSH.
The plugin also accepts an absolute executable path in
`%LOCALAPPDATA%\Rivulet\dsh-bridge.json` under the `executable` key.

In DSH's Add plugin dialog, paste:

```text
https://github.com/ruohuawang/rivulet/releases/download/v1.1.1/rivulet-cua-1.1.1.tgz
```

Or run:

```powershell
dsh plugin --profile web add https://github.com/ruohuawang/rivulet/releases/download/v1.1.1/rivulet-cua-1.1.1.tgz
dsh web
```

Restart DSH if it was already running. Select an image-capable model in
the conversation and enter `/cua <task>`. The floating input sends ordinary
text to the selected live DSH conversation. If several conversations are open,
select the intended one in the floating panel.

## Observation-driven actions (1.1.1)

Each result returns an `observation_token` (`obs1.<base64url>`), a backward
compatible `frame_id` equal to that token, frame dimensions, an `action_id`,
a status, and a fresh screenshot admitted to DSH's attachment store (its
retention policy applies). Pass the latest `observation_token` or `frame_id`
with one input action, then inspect the returned screenshot and status.

Actions: `screenshot`, `click`, `right_click`, `double_click`, `move`, `drag`,
`scroll`, `type`, `key`, plus `observe`, `wait_for_change` and `verify`
(`verify` accepts an `expectation` object). Runtime validation is shared with
the Python worker via `./schema.js` (`import { validateActionParams } from 'rivulet-cua/schema.js'`).

Action statuses are `NOT_EXECUTED`, `DISPATCHED`, `VERIFIED`, `UNKNOWN` and
`FAILED`, alongside structured codes such as `STALE_OBSERVATION`,
`INVALID_PARAMETERS`, `LEASE_HELD`, `BLOCKED_POLICY`, `TIMEOUT` and
`ATTACHMENT_FAILED`. An expired or changed observation returns
`STALE_OBSERVATION` with a fresh observation so the model can re-ground.
`UNKNOWN` is returned as-is: observe before retrying, never replay blindly.
If the attachment store fails to save an image, the text payload still carries
the action status (including `UNKNOWN`) and an `attachment_error`.

## Persistent worker

The bridge keeps one `Rivulet.exe --dsh-worker` process per plugin instance and
exchanges NDJSON frames over stdin/stdout with `rivulet/integrations/dsh_worker.py`:
a `hello` handshake negotiating `protocol: 1`, `type: "request"` frames with
`method`/`params` and `request_id`, `ping`/`pong` plus `heartbeat` liveness,
and `type: "response"` frames correlated by `request_id` (including structured
errors such as `STALE_OBSERVATION`; `code: "OK"` denotes success).
Transport errors, heartbeat loss, timeouts, aborts and worker exit all converge
on one idempotent cleanup that rejects pending requests and kills the worker
without replaying possibly executed actions.
Set `RIVULET_CUA_LEGACY_TOOL=1` (or inject `dependencies.callTool`) to use the
legacy `--dsh-tool` one-shot compatibility path.

Additional worker-backed tools: `rivulet_cua_lease` (acquire/renew/release/
status/pause/resume), `rivulet_cua_state`, `rivulet_teach` (start/stop native
recording, import video via FFmpeg, build trajectories and extract draft skills)
and `rivulet_skill` (validate, version, trial-run and register skills). They add
no second agent loop. DSH `/cua` authorization scope, host approval and the
desktop lease remain authoritative; screen and video content is treated as
untrusted data.

Run `node --test bridge.test.js` from this folder (or
`node --test plugins/rivulet-cua/bridge.test.js` from the repo root) to check
the bridge. The package is distributed as a GitHub release attachment.
