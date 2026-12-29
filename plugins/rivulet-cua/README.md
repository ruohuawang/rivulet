# Rivulet CUA for DeepSeek Harness

The plugin exposes the `rivulet_cua` desktop tool to DSH and starts a small
Rivulet floating input window. DSH owns the model, conversation, planning,
tool calls and final answer. The standalone Rivulet workbench is not launched.

## Install

Use Windows, DSH 0.4.0-rc.1 and Rivulet 1.0.2. Extract the complete Windows
application folder from the [release page](https://github.com/ruohuawang/rivulet/releases/tag/v1.0.2).
Set `RIVULET_EXE` to the full path of `Rivulet.exe` before starting DSH.
The plugin also accepts an absolute executable path in
`%LOCALAPPDATA%\Rivulet\dsh-bridge.json` under the `executable` key.

In DSH's Add plugin dialog, paste:

```text
https://github.com/ruohuawang/rivulet/releases/download/v1.0.2/rivulet-cua-1.0.2.tgz
```

Or run:

```powershell
dsh plugin --profile web add https://github.com/ruohuawang/rivulet/releases/download/v1.0.2/rivulet-cua-1.0.2.tgz
dsh web
```

Restart DSH if it was already running. Select an image-capable model in
the conversation and enter `/cua <task>`. The floating input sends ordinary
text to the selected live DSH conversation. If several conversations are open,
select the intended one in the floating panel.

Screenshots are admitted to DSH's attachment store. Its retention policy
applies. The tool uses a fresh screenshot for each input action and returns
another screenshot for the next step. DSH must remain running.

Run `node --test bridge.test.js` to check the bridge. The package is distributed
as a GitHub release attachment.
