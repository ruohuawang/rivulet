# Rivulet CUA for DeepSeek Harness

Rivulet 1.5.3 provides a Windows window-scoped computer-use bridge and Teach workflows for DeepSeek Harness (DSH). The DSH conversation plans and verifies actions. Rivulet handles window capture, background dispatch, and local authorization.

## Install from this checkout

Use a complete Rivulet 1.5.3 Windows application folder or a Python development environment that can run the worker. The plugin requires a Rivulet executable with the `background_windows` capability. A 1.1.1 executable cannot run the background worker.

Set the executable path before starting DSH:

```powershell
$env:RIVULET_EXE = 'C:\path\to\Rivulet\Rivulet.exe'
dsh plugin --profile web add C:\path\to\rivulet\plugins\rivulet-cua
dsh web
```

Alternatively set an absolute `executable` path in `%LOCALAPPDATA%\Rivulet\dsh-bridge.json`. The environment variable takes precedence. Restart DSH after changing the configuration. The 1.5.3 source can also be packed with `npm pack` from this directory and the resulting local tarball installed with `dsh plugin --profile web add <tarball>`.

The plugin targets DSH 0.4.0-rc.1 and Node 24.22.3 or newer. The floating input sends text to the selected live DSH conversation. Choose the intended conversation if several are open.

## Operate a window

Enter `/cua <task>` in DSH. The assistant lists windows with `rivulet_cua_window`, selects the intended handle, and requests local Windows permission. The user can decline. Selection is scoped to the current conversation. The background route sends window messages or uses UI Automation where supported. Some applications and elevated or protected windows cannot be controlled this way. Unsupported actions fail without moving the system cursor or falling back to foreground input.

Use `rivulet_cua` with `observe` for compact window and UI Automation information (semantic by default; no JPEG is encoded when there is no frame), `find_element` to locate a control, and `screenshot` or `include_image: true` when visual evidence is needed. Each observation returns a short-lived token and every receipt reports `route`, `reason`, `reason_code`, `mode`, `capability`, `lifecycle` and redacted `metrics`. Capability selection prefers unique structured targets, then local vision for ambiguity, then full vision; missing capabilities return an explicit `unsupported` reason code instead of silently switching routes. Use the newest token and element ID for one action. Prefer `set_value`, `invoke`, or semantic `scroll` with an explicit expectation. An action without a checkable postcondition can remain `UNKNOWN`.

For example, after observing a writable element, use its actual ID and token:

```json
{
  "action": "set_value",
  "observation_token": "obs1.<token returned by observe>",
  "element_id": "<current element ID>",
  "value": "Example",
  "expectation": { "value_matches": "Example" }
}
```

`batch` runs up to five semantic steps. Each step needs a unique live `semantic_target` and an `expectation`. Execution stops on the first unverified result. For example:

```json
{
  "action": "batch",
  "observation_token": "obs1.<current token>",
  "steps": [
    {
      "action": "invoke",
      "semantic_target": { "automation_id": "saveButton" },
      "expectation": { "target": { "name": "Saved" }, "exists": true }
    }
  ]
}
```

The IDs and names above are illustrative. Inspect the target application first. If an action is `UNKNOWN`, inspect the resulting state and use `verify` with `previous_action_id` and a concrete expectation. The worker blocks further input while an action remains uncertain. Never blindly repeat a consequential action. `wait_for_change` can compare a selected window with a baseline token, but a visual change alone does not verify a specific outcome.

Coordinate actions use the latest frame's pixel coordinates by default. Set `coord_space` to `norm1000` to use values from 0 to 1000 across the window frame. The bridge converts these values to frame pixels before dispatch. Semantic element IDs remain preferable when available.

## Teach and reuse

`rivulet_teach` can start a native recording for the selected `window_hwnd` after local approval. Use `pause`, `resume`, `stop`, or `cancel` as needed. Recording captures window-scoped evidence and native interaction metadata. Typed characters are not recorded. A demonstration containing text needs parameter values and explicit verification before replay.

After stopping, use `trajectory`, then `extract_skill` with a `skill_id` and `goal`. `rivulet_skill` can save a draft, run a supervised `trial_run` with parameters, and register a successfully validated skill with local approval. Review the draft's targets and postconditions before trial. A trial stops when a target is ambiguous or a result cannot be verified.

For video, `import_video` requires local approval and FFmpeg on PATH or configured for Rivulet. Use `trajectory` and `ordered_image_batch` with `offset` and `limit` from 1 to 3 to inspect timestamped frames. Plain video cannot establish native input coordinates or text. Supply reviewed `annotations` when extracting a draft from video, then add any missing expectations and perform a supervised trial. Video inferences remain subject to review.

## Worker and tests

The bridge uses one persistent `Rivulet.exe --dsh-worker` process per plugin instance. It negotiates protocol 1 and requires the `background_windows` capability. Requests carry the host conversation ID, and selection, observations, and task state are scoped to it. Cancellation is forwarded to the worker. A transport failure never automatically replays an action.

`rivulet_cua_lease` and `rivulet_cua_state` expose scoped task controls and recovery information. `rivulet_cua_route` reports the active capability/route decision without dispatching input; `rivulet_cua_browser` requires explicit instance/tab/origin authorization and never opens a global debug port or reuses origin authorization. `rivulet_teach` now also exposes `teach_start`, `teach_pause`, `teach_resume`, `teach_stop`, `teach_cancel`, `teach_import_video`, `teach_get_frames`, `teach_annotate`, `teach_extract`, `teach_edit`, `teach_register`, `teach_history` and `teach_open_panel`; `rivulet_skill` exposes `skill_list`, `skill_get`, `skill_update`, `skill_disable`, `skill_delete`, `skill_export`, `skill_import`, `skill_run`, `skill_pause`, `skill_resume`, `skill_cancel` and `skill_resolve_candidates`. All long operations report progress and cancel through the worker request protocol. Experiment oracle resolution is never exposed as a model tool. Local approval and the emergency stop remain authoritative. `RIVULET_CUA_LEGACY_TOOL=1` explicitly selects the older one-shot foreground compatibility path. It does not provide the 1.2 background or Teach management workflow.

Run `node --test bridge.test.js` in this directory to test the bridge. Run the Python worker and background tests from the repository root with `python -m pytest tests/test_dsh_worker.py tests/test_dsh_background.py tests/test_background_window.py`.
