# Rivulet CUA for DeepSeek Harness

Windows integration for DeepSeek Harness 0.4.0-rc.1 and Rivulet 0.4.22.

Install the complete Rivulet Windows application folder. By default the plugin
looks for %LOCALAPPDATA%\Rivulet\app\Rivulet.exe. Set RIVULET_EXE to another
absolute executable path before starting DSH if necessary.

Install the bundle with:
    dsh plugin --profile web add C:\path\to\rivulet-cua-0.4.22.tgz

The bundle is listed and enabled in the web profile's Plugins page. Start
    dsh web
and select a vision-capable model in a conversation. Use /cua <task> in that
conversation or enter a task in Desktop Assistant. The most recent /cua
conversation's model is used for subsequent desktop tasks. Before the first
/cua invocation the bridge uses the last listed DSH agent's model, if available.

The bridge uses an authenticated loopback endpoint. Screenshots are admitted
through DSH's attachment store and may be retained under its storage policy.
DSH and its selected model provider must remain available. The plugin reuses the
normal Rivulet workspace and restarts an idle daemon to connect the bridge.
It refuses to replace a daemon with an active task. Stop or finish the task
before enabling the bundle. Disable the bundle before using a different local
model. A busy daemon is not forcibly stopped during plugin cleanup.
